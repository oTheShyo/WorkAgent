# S1 · Agent 最小闭环

> **这一阶段真正解决的问题**：一次 `kama run` 从 goal 到 LLM、工具、事件文件完整跑通。
> 一句话——**让守护进程不再是"能回 pong 的空壳"，而是能规划、能调工具、能落盘的 Agent。**

---

## 1. 从 S0 接过来什么

S0 已经把进程边界、协议契约、handler 注册机制钉死。S1 要做的事，本质上只是在守护进程里加一个 `agent.run` handler，这个 handler 内部驱动一个**思考—行动—观察**的循环。

本阶段新增的命令（在 `bus/commands.py` 的 `Command` 联合里加两个模型即可，骨架零改动）：

```python
# src/workagent/core/bus/commands.py
class AgentRunCommand(BaseModel):
    type: Literal["agent.run"] = "agent.run"
    goal: str

class AgentRunResult(BaseModel):
    run_id: str
```

然后 `CoreApp` 里注册它：

```python
# src/workagent/core/app.py
server.register("agent.run", self._agent_run_handler)

async def _agent_run_handler(self, params: dict[str, Any]) -> AgentRunResult:
    cmd = AgentRunCommand.model_validate(params)
    session = await self._sessions.create(mode="one_shot", title=cmd.goal[:40])
    run_id = new_run_id()
    run_task = asyncio.create_task(
        self._sessions.send_message(session.id, cmd.goal, run_id=run_id)
    )
    self._running_runs.add(run_task)
    run_task.add_done_callback(self._running_runs.discard)
    return AgentRunResult(run_id=run_id)
```

> 注意：`_agent_run_handler` 立刻返回 `run_id`，**真正的 run 在后台 task 里跑**。这是从 S0 的"每命令一 task"设计自然长出来的——客户端不必干等 LLM 推理，可以转去订阅事件流（S2）。

---

## 2. 四件套：Runner · Loop · Context · Provider

S1 真正的核心逻辑在四个类协作完成一次 run：

```
AgentRunner  → 组装依赖，准备一次 run 的执行环境
   └─ AgentLoop  → 驱动 plan→act→observe 闭环
        ├─ LLMProvider  → 调大模型，返回 text / tool_calls / usage
        ├─ ToolRegistry  → 按名查工具并执行
        └─ ExecutionContext  → 持有本次 run 的 messages、step、状态
```

### 2.1 ExecutionContext：本次 run 的"工作台"

`core/context.py` 的 `ExecutionContext` 是一个 dataclass，装下本次 run 的全部可变状态。`__post_init__` 决定初始消息：有历史就用历史，否则把 goal 作为第一条 user 消息。

```python
# src/workagent/core/context.py
@dataclass
class ExecutionContext:
    run_id: str
    goal: str
    max_steps: int
    messages: list[dict[str, Any]] = field(default_factory=list)
    step: int = 0
    status: str = "running"   # "running" | "success" | "failed"
    result: str = ""

    def __post_init__(self) -> None:
        if not self.messages:
            self.messages.append({"role": "user", "content": self.goal})
```

工具结果怎么塞回对话？Anthropic 要求多个 `tool_result` 合并到**同一条 user 消息**，`add_tool_result` 就是干这个的：

```python
# src/workagent/core/context.py
def add_tool_result(self, tool_use_id: str, content: str, is_error: bool = False) -> None:
    block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    if is_error:
        block["is_error"] = True
    last = self.messages[-1] if self.messages else None
    if last and last["role"] == "user" and _is_all_tool_results(last["content"]):
        last["content"].append(block)        # 合并到同一条 user 消息
    else:
        self.messages.append({"role": "user", "content": [block]})
```

### 2.2 AgentLoop：心跳般的三步循环

`core/loop.py` 是运行时心脏，实现了经典 ReAct 风格闭环。每一轮：

1. **plan**：把 `messages` + 工具 schema 发给 LLM，拿回 `text` / `tool_calls` / `usage`；
2. **act**：若 `stop_reason == tool_use`，逐个执行工具调用（经权限管理器，S5 才真正介入），结果回填为 `tool_result`；
3. **observe**：把助手内容与工具结果追加进上下文，判断终止（成功 / 超步数失败 / 输出截断时合成错误结果保持平衡）。

```python
# src/workagent/core/loop.py
async def run(self, context: ExecutionContext) -> None:
    while not context.is_done():
        context.step += 1
        await self._bus.publish(StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now()))
        try:
            response = await self._provider.chat(
                messages=context.messages,
                tool_schemas=self._registry.tool_schemas(),
                bus=self._bus, run_id=context.run_id, step=context.step,
                system=context.system_prompt(_DEFAULT_SYSTEM),
            )
        except Exception:
            context.mark_failed("llm_error")
            break

        # observe：把 assistant 的 thinking/text/tool_use 块原样追加
        blocks = list(response.thinking_blocks)
        if response.text:
            blocks.append({"type": "text", "text": response.text})
        for tc in response.tool_calls:
            blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input})
        context.add_assistant_message(blocks)

        # act：执行工具，错误变成 tool_result 让循环继续
        if response.stop_reason == "tool_use":
            for tc in response.tool_calls:
                result = await invoke_tool(self._registry, tc, self._bus, context.run_id)
                context.add_tool_result(tc.id, result.content, is_error=result.is_error)

        if response.stop_reason == "end_turn":
            context.result = response.text or ""
            context.mark_success()
        elif context.step >= context.max_steps:
            context.mark_failed("exceeded_max_steps")
```

> **设计点**：LLM 调用失败 → `mark_failed("llm_error")` 并 `break`；工具执行失败 → **不 break**，而是把错误作为 `tool_result` 回填，让模型自己纠正。这是 Agent 鲁棒性的第一道关。

### 2.3 LLMProvider：把"调模型"抽象成统一接口

`core/llm/base.py` 定义抽象接口，Anthropic / OpenAI 各自实现。`AnthropicProvider.chat` 的关键职责：

- 发布 `LlmModelSelectedEvent`（选了哪个模型）；
- 流式逐 token 发布 `LlmTokenEvent`（供 TUI 实时渲染）；
- 网络抖动自动重试（指数退避）；
- 把 SDK 响应归一化成统一的 `LlmResponse`：

```python
# src/workagent/core/llm/types.py
@dataclass
class LlmResponse:
    stop_reason: str  # "end_turn" | "tool_use"
    tool_calls: list[ToolCallBlock] = field(default_factory=list)
    text: str = ""
    usage: UsageStats | None = None
    thinking_blocks: list[dict[str, object]] = field(default_factory=list)
```

流式调用里，system 与最后一个 tool 都挂了 `cache_control` 以命中 Anthropic 的 prompt caching：

```python
# src/workagent/core/llm/provider.py
system_blocks = [{"type": "text", "text": system or _SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]
tools = tool_schemas
if tools:
    last = dict(tools[-1]); last["cache_control"] = {"type": "ephemeral"}
    tools = tools[:-1] + [last]
```

### 2.4 AgentRunner：把上面全部组装起来

`core/runner.py` 的 `run_and_capture` 是单次 run 的总装车间：

```python
# src/workagent/core/runner.py
async def run_and_capture(self, goal: str, *, run_id=None, ...) -> RunOutcome:
    run_id = run_id or new_run_id()
    run_path = self._runs_dir / run_id
    run_path.mkdir(parents=True, exist_ok=True)

    context = ExecutionContext(run_id=run_id, goal=goal, max_steps=self._config.agent.max_steps)
    async with EventWriter(run_path / "events.jsonl") as writer:
        writer.subscribe(bus)
        await bus.publish(RunStartedEvent(run_id=run_id, goal=goal, ts=_now()))
        registry = self._build_registry(task_manager, ...)
        loop = AgentLoop(provider, registry, bus, ...)
        await loop.run(context)
        await bus.publish(RunFinishedEvent(run_id=run_id, status=context.status, steps=context.step, ts=_now()))
    return RunOutcome(status=context.status, result=context.result, reason=context.reason)
```

> S1 的 `_build_registry` 里已经注册了 `read_file` / `bash` / `write_file` / `list_dir` 四个内置工具 + 四个 task 工具骨架（`TaskManager` 在 S3 才真正被大量使用）。**工具是"插进 registry"的，不是写死在 loop 里的**——这为 S7 的 MCP / Subagent 工具留好了同样的插槽。

---

## 3. 工具：统一接口 + 注册表

`core/tools/base.py` 定义最小契约：

```python
# src/workagent/core/tools/base.py
class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]

    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
```

`ToolRegistry` 只是个名字→工具的字典，并负责生成给 LLM 看的 schema：

```python
# src/workagent/core/tools/registry.py
def tool_schemas(self) -> list[dict[str, object]]:
    return [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in self._tools.values()]
```

工具执行的统一入口 `invoke_tool`（S5 会在这里插入权限挂起）此时已存在，S1 只是把它当作"直接执行"。

---

## 4. 事件文件：run 的"黑匣子"

S1 已经让每次 run 把事件落盘 `events.jsonl`。S2 会把这个文件变成"可回放的时间线"，但现在它至少确保了**一次 run 的完整过程被持久化**：

```json
{"type":"run.started","run_id":"20260516-100000-abc","goal":"读取 README.md","ts":"..."}
{"type":"step.started","run_id":"...","step":1,"ts":"..."}
{"type":"llm.token","run_id":"...","token":"你","ts":"..."}
{"type":"tool.call_started","run_id":"...","tool_name":"read_file","params":{"path":"README.md"},"ts":"..."}
{"type":"tool.call_finished","run_id":"...","tool_name":"read_file","elapsed_ms":3,"ts":"..."}
{"type":"run.finished","run_id":"...","status":"success","steps":2,"ts":"..."}
```

> 此时事件**只写文件，不实时推**。这正是 S2 要补的缺口。

---

## 5. CLI：`workagent run --goal "..."`

`cli/commands/run.py` 展示了"客户端如何驱动一次 run"：

```python
# src/workagent/cli/commands/run.py
async def _run_async(goal, config) -> int:
    client = SocketClient(config.host, config.port)
    await client.connect()
    client.on_event(printer.handle)            # S2 时才真正有事件流可渲染
    await client.send_command("event.subscribe", {"topics": ["run.*", "step.*", "tool.*", "llm.token"]})
    await client.send_command("agent.run", {"goal": goal})
    await finished.wait()
```

> S1 阶段 `StdoutPrinter` 已经能消费 `run.started` / `step.*` / `llm.token` / `tool.*` 等事件并打印进度条。**事件 schema 先定义、消费端先写好，哪怕服务端还没真正推送**——又是一次"契约先行"。

---

## 6. 跑通它

```bash
uv run workagent-core &          # 后台起守护进程
uv run workagent run --goal "读取 README.md，总结它的主要章节"
```

你会看到：run 启动 → 模型流式输出 → 调用 `read_file` → 输出最终总结。结束后在 `runs/<run_id>/events.jsonl` 能看到完整过程。

---

## 7. S1 留下了什么地基

| 后续章节 | S1 已经铺好的路 |
|----------|----------------|
| S2 | `EventWriter` + `EventBus` 已就位，只需让守护进程把 bus 事件也推给 IPC 订阅者 |
| S3 | `TaskManager` 已在 registry 里，loop 已能执行任意工具——任务规划只是"又一个工具" |
| S5 | `invoke_tool` 是唯一工具执行口，权限校验只插这一处 |
| S6 | `context.messages` 是单一真相源，压缩只需"替换这条列表" |
| S7 | 工具是"插进 registry"的，MCP / Subagent 工具走同一个 `BaseTool` 插槽 |

> **下一章 → [S2 事件流外化](./S2-事件流外化.md)**：S1 把事件写进了文件；S2 让 CLI/TUI 通过 IPC **实时**订阅同一份事件流，并把进程断连、历史回放一并解决。
