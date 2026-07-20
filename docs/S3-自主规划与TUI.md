# S3 · 自主规划与 TUI

> **这一阶段真正解决的问题**：Agent 能用任务工具拆解复杂目标，TUI 展示完整执行过程。
> 一句话——**让 Agent 从"一步到位"进化成"先列计划、再逐步执行"，并有一个真正的图形前端把这一切演给你看。**

---

## 1. 从 S2 接过来什么

S2 把事件流外化，事件可以实时推到任意客户端。S3 做两件事：

1. **让 Agent 能自我规划**——内置 `task_create` / `task_update` / `task_list` / `task_get` 工具，Agent 可以把一个大目标拆成一串可勾选的小任务；
2. **把"主前端"从 CLI 换成 TUI**（`workagent-tui`，基于 [Textual](https://textual.textualize.io/)）——它消费同一份事件流，把流式 token、工具调用（可折叠）、权限卡片、上下文水位全部渲染出来。

两者都建立在 S2 的事件总线上，几乎不碰旧代码。

---

## 2. 任务工具：让 Agent 拆自己的活

`core/task/` 实现了一个 `TaskManager`（落盘到 run 目录下的 `.tasks/`），它同时被四个工具共享——这是关键设计：**四个 task 工具共享同一个 `TaskManager` 实例**，Agent 创建的任务、勾掉的状态，在同一 run 内全局可见。

注册发生在 `AgentRunner._build_registry`（S1 时就预留了 task 工具的插槽）：

```python
# src/workagent/core/runner.py
task_manager = TaskManager(run_path / ".tasks")
registry = ToolRegistry()
for t in [ReadFileTool(), BashTool(), WriteFileTool(), ListDirTool()]:
    registry.register(t)
for t in [TaskCreateTool(task_manager), TaskUpdateTool(task_manager),
          TaskListTool(task_manager), TaskGetTool(task_manager)]:
    registry.register(t)
```

工具本身遵循 S1 定下的 `BaseTool` 契约。以 `TaskCreateTool` 为例，它的 schema 直接告诉 LLM"你可以建任务"：

```python
# src/workagent/core/tools/builtin/task_create.py（示意）
class TaskCreateTool(BaseTool):
    name = "task_create"
    description = "Create a new task to track a step of the plan. Returns a task_id."
    input_schema = {
        "type": "object",
        "properties": {
            "subject": {"type": "string", "description": "Short actionable title"},
            "description": {"type": "string", "description": "Detail of what to do"},
            "activeForm": {"type": "string", "description": "Present participle for UI, e.g. 'Creating X'"},
        },
        "required": ["subject", "description", "activeForm"],
    }
```

> **为什么"任务"也是一个工具，而不是框架内置逻辑？** 因为 Agent 的"规划能力"本质就是"模型自己决定要不要先列计划"。把它暴露成工具，模型在复杂任务时会主动调 `task_create` 拆步，简单任务时则直接干——**能力由模型按需取用，框架不替模型做决定**。这正是 S1"工具是 registry 里的插槽"这一设计的复利。

事件侧，每次任务变更都会发 `task.*` 事件（在 `WIRE_PROTOCOL.md` 的 `Event` 联合里），TUI 据此渲染任务列表。

---

## 3. TUI：主前端，消费同一份事件流

`workagent-tui` 是项目**唯一被当作产品打磨的前端**（AGENT.md 强调："CLI 仅用于脚本化测试，不替代 TUI"）。它的本质是：**一个高级 IPC 订阅者**。

TUI 启动后：

1. `SocketClient.connect()` 连上守护进程；
2. `client.send_command("event.subscribe", {"topics": ["run.*","step.*","tool.*","llm.token","llm.usage","task.*","permission.*"], "scope": "global"})`；
3. `on_event` 回调把事件喂给 Textual 的 widget 树，实时更新。

```python
# src/workagent/tui/app.py（结构示意）
class WorkAgentTUI(App):
    async def on_mount(self) -> None:
        self.client = SocketClient(config.host, config.port)
        await self.client.connect()
        self.client.on_event(self._on_event)
        await self.client.send_command("event.subscribe", {"topics": [...]})
        self.run_worker(self.client.run_event_loop())
```

### 3.1 TUI 能展示什么

因为事件流是结构化、分类型的，TUI 不是"打印文本"，而是**分而治之地渲染**：

| 事件 | TUI 呈现 |
|------|----------|
| `llm.token` | Markdown 流式渲染，实时补全回答 |
| `tool.call_started` / `call_finished` | 可折叠工具块：折叠显示 `bash: echo hello`，展开显示完整参数与输出 |
| `task.*` | 侧栏任务清单，可勾选完成状态 |
| `permission.requested` | 弹窗审批卡片，可选 本次允许 / 始终允许 / 拒绝 / 始终拒绝 |
| `llm.usage.context_pct` | 上下文水位条，接近上限时提示压缩 |

> **关键认知**：TUI 看到的每一个 UI 元素，背后都是 S2 定义的某个事件类型。UI 与逻辑彻底解耦——改 UI 不影响 daemon，换前端也不影响协议。双进程架构在这里兑现了它的全部价值。

---

## 4. 一次"规划型"run 长什么样

给一个复杂目标，比如"重构 utils 模块并补测试"，Agent 在 S3 可能的行为序列（全部外化为事件）：

```
run.started
  step.started
    llm.token …（"我先列个计划"）
    tool.call_started  task_create  {subject: "阅读 utils 现状"}
    tool.call_finished task_create  ✓
    tool.call_started  task_create  {subject: "提取重复逻辑"}
    tool.call_finished task_create  ✓
  step.finished
  step.started
    tool.call_started  read_file  {path: "utils.py"}
    tool.call_finished read_file  ✓
    tool.call_started  task_update {task_id: ..., status: "completed"}
    tool.call_finished task_update ✓
  step.finished
  ...
run.finished  success
```

TUI 里你会看到：左边任务清单逐项变绿，右边终端流式输出，中间工具调用块可点开看细节。**这就是"自主规划"的可观测形态。**

---

## 5. S3 留下的地基

| 后续章节 | S3 已经铺好的路 |
|----------|----------------|
| S4 | 任务工具用的 `TaskManager` 与 session 的 `thread` 是同一套"持久化"思路；TUI 的 session 视图直接复用事件流 |
| S5 | `permission.requested` 事件 → TUI 审批卡片，S5 只需把"评估 + 挂起"逻辑接进 `invoke_tool` |
| S6 | TUI 的 `context_pct` 水位来自 `llm.usage` 事件，压缩触发后发 `context.compacted` 事件刷新 UI |
| S7 | 任务/工具都是 `BaseTool` 插槽，MCP、Subagent 工具进 TUI 时无需改渲染框架 |

> **下一站 → [Trace 系统级时间线](./Trace-系统级时间线.md)**：Agent 会规划、前端能看了，但"系统内部三层数据流怎么对齐、怎么回放"还需要一条贯穿 IPC / Event / LLM 的追踪主线。
