# Trace · 系统级时间线

> **这一阶段真正解决的问题**：IPC / EventBus / LLM 三层数据流可追踪、可回放。
> 一句话——**给整条链路装一个"黑匣子"**：客户端发了什么命令、守护进程发了什么事件、LLM 真实收发了什么，全都能按层过滤、按时序回放。

---

## 1. 从 S2 接过来什么

S2 让 `EventBus.publish` 成为全运行时的统一出口。Trace 的思路非常克制：**再挂一个订阅者**，把流经总线的事件、IPC 的收发、LLM 的调用，统一记成 `TraceRecord` 写进 `traces/daemon.jsonl`。

三条数据流、三个 layer：

| layer | 含义 | 记录的是什么 |
|-------|------|--------------|
| `ipc` | 客户端 ↔ 守护进程 | JSON-RPC 命令 / 响应 / 事件推送 |
| `event` | EventBus 内部 | 每次 `publish` 的事件对象 |
| `llm` | 守护进程 ↔ 大模型 | API 请求与响应（含延迟） |

---

## 2. 数据模型：`TraceRecord`

`core/trace/record.py` 用一个朴素的 dataclass 描述一条追踪记录：

```python
# src/workagent/core/trace/record.py（结构示意）
@dataclass
class TraceRecord:
    ts: str
    direction: str      # "CLIENT→CORE" | "CORE→CLIENT" | "CORE" | "CORE→LLM" | "LLM→CORE"
    layer: str          # "ipc" | "event" | "llm"
    kind: str           # "command" | "response" | "error" | "push" | "event" | "api_call" | "api_response"
    run_id: str | None = None
    client_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
```

它不走 Pydantic（Trace 是旁路观测，不进协议契约），而是直接以 NDJSON 落盘，便于 `workagent trace` 用 `--raw` 流式读。

---

## 3. 三层埋点都在哪

### 3.1 IPC 层（socket_server）

S0 的 `socket_server.py` 早已预留埋点位置——每个请求进来、每个响应/推送出去时，都调一次 `self._trace.emit(...)`：

```python
# src/workagent/core/transport/socket_server.py
if self._trace is not None:
    self._trace.emit(TraceRecord(
        ts=_now(), direction="CLIENT→CORE", layer="ipc", kind="command",
        client_id=client_id, data={"method": req.method, "id": req.id, "params": req.params},
    ))
```

### 3.2 Event 层（EventBus 订阅者）

在 `CoreApp.run()` 里，Trace 作为 `EventBus` 的订阅者接入——**和 S2 的 `IpcEventBroadcaster` 完全平级**：

```python
# src/workagent/core/app.py
if self._config.trace.enabled:
    self._trace = TraceWriter(trace_path)
    await self._trace.start()
    self._bus.subscribe(self._trace_event_handler)   # ← Trace 订阅事件总线

async def _trace_event_handler(self, event: BaseModel) -> None:
    self._trace.emit(TraceRecord(
        ts=_now(), direction="CORE", layer="event", kind="event",
        run_id=event.model_dump().get("run_id"), data=event.model_dump(),
    ))
```

### 3.3 LLM 层（TracingProvider 装饰器）

LLM 调用被一层 `TracingProvider` 包裹，在真实调用前后各 emit 一条记录，并测延迟：

```python
# src/workagent/core/trace/provider.py
async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
    self._trace.emit(TraceRecord(
        ts=_now(), direction="CORE→LLM", layer="llm", kind="api_call",
        run_id=run_id, step=step,
        data={"messages": messages, "tool_schemas": tool_schemas, "system": system}
        if self._include_payload else {"message_count": len(messages)},
    ))
    t0 = time.monotonic()
    result = await self._inner.chat(messages, tool_schemas, bus, run_id, step=step, system=system)
    latency_ms = int((time.monotonic() - t0) * 1000)
    self._trace.emit(TraceRecord(
        ts=_now(), direction="LLM→CORE", layer="llm", kind="api_response",
        run_id=run_id, step=step,
        data={"stop_reason": result.stop_reason, "usage": ..., "latency_ms": latency_ms},
    ))
    return result
```

`include_payload` 来自配置 `trace.include_llm_payload`：为 false 时只留摘要（消息数、工具数），避免把完整 prompt 写进日志。

> `AgentRunner` 里就有这段装配：`provider = TracingProvider(provider, self._trace, include_payload=...)`。仍是"装饰器式"接入，零改动旧链路。

---

## 4. 落盘：`TraceWriter`

`core/trace/writer.py` 用 `asyncio` 把记录顺序写进 `traces/daemon.jsonl`。守护进程启动时 `await self._trace.start()`，退出时 `await self._trace.stop()`。

---

## 5. 回放：`workagent trace`

`cli/commands/trace.py` 让你可以按层、方向、run 过滤，并支持 `--follow` 实时跟踪、`--raw` 输出原始 NDJSON：

```bash
# 只看 LLM 层
uv run workagent trace --layer llm

# 看某次 run 的全链路
uv run workagent trace <run_id>

# 实时跟踪 IPC 层
uv run workagent trace --layer ipc --follow

# 原始 NDJSON（便于管道分析）
uv run workagent trace --raw
```

---

## 6. 三层时间线怎么对齐

因为所有 `TraceRecord` 都带 `ts`（UTC ISO 8601）和可选的 `run_id`，你可以把同一次 run 的三层记录拼成一张时间线：

```
12:00:00.001  [ipc ] CLIENT→CORE  command: agent.run
12:00:00.002  [evt ] run.started
12:00:00.003  [llm ] CORE→LLM     api_call   (messages=5, tools=8)
12:00:00.420  [llm ] LLM→CORE     api_response (stop=tool_use, 38ms)
12:00:00.421  [evt ] tool.call_started  read_file
12:00:00.424  [evt ] tool.call_finished read_file ✓ 3ms
12:00:00.425  [ipc ] CORE→CLIENT  push: tool.call_finished
...
12:00:01.900  [evt ] run.finished  success
```

> **Trace 是"观测性"的集大成**：它不新增任何业务功能，却让 S0–S3 所有阶段的内部行为都变得可读、可审计、可回放。这也是为什么它作为一条"贯穿主线"夹在 S3 与 S4 之间——它服务于整条链路，而非某个单一阶段。

---

## 7. Trace 留下的地基

| 后续章节 | Trace 已能覆盖 |
|----------|----------------|
| S4 | `session.*` 事件天然进 Trace，`workagent trace` 能回放多轮会话的来龙去脉 |
| S5 | 权限审批的 `permission.requested/granted/denied` 全在事件层，审批过程可审计回放 |
| S6 | `context.compacted` 事件进 Trace，压缩前后的 token 变化一目了然 |
| S7 | MCP/Subagent 的工具调用同样走 `invoke_tool` → 发事件 → 进 Trace，外部工具行为可追踪 |

> **下一章 → [S4 会话与记忆](./S4-会话与记忆.md)**：单次 run 已经很稳，但真正的助手要"记得你"。S4 让多轮 run 进入同一个 session，用 thread 和 notes 接住跨轮上下文。
