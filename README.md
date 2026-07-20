# WorkAgent

一个**本地运行的 AI Agent 运行时（runtime）**。

它不是一个"调一次大模型就结束"的脚本，而是一套完整的本地 Agent 运行链路：用户在客户端输入目标，常驻守护进程 `workagent-core` 负责驱动 Agent Loop、调用工具、做权限审批、管理会话记忆与上下文压缩，并把每一步执行过程以事件流的形式实时外化到 TUI 与磁盘文件。详细的教学文档在docs文件夹中，该文档说明了如何从零到一构建WorkAgent,其中的代码都是项目源代码。

- 进程模型：**双进程架构**。`workagent-core` 是常驻守护进程；`workagent`（CLI）与 `workagent-tui`（终端界面）是它的客户端。
- 通信协议：客户端与守护进程之间使用 **JSON-RPC 2.0 over NDJSON**（TCP 回环地址）通信，所有消息都是带 `type` 判别字段的 Pydantic 类型化模型。
- 语言：**Python ≥ 3.12, < 3.13**（使用 `uv` 管理依赖与虚拟环境）。

```text
用户目标
  → CLI / TUI
  → JSON-RPC over NDJSON（127.0.0.1:7437）
  → workagent-core 守护进程
  → SessionManager → AgentRunner → AgentLoop
  → LLMProvider ↔ ToolRegistry（内置 / MCP / 子 Agent）
  → PermissionManager
  → EventBus → TUI 实时渲染 / events.jsonl 持久化 / trace 回放
```

---

## 目录

- [快速开始](#快速开始)
- [如何使用](#如何使用)
  - [命令行 CLI](#命令行-cli)
  - [终端界面 TUI](#终端界面-tui)
  - [会话 Session](#会话-session)
  - [技能 Skill](#技能-skill)
  - [子 Agent Subagent](#子-agent-subagent)
  - [外部工具 MCP](#外部工具-mcp)
- [核心概念与架构](#核心概念与架构)
- [配置参考](#配置参考)
- [项目结构](#项目结构)
- [开发与测试](#开发与测试)
- [常见问题](#常见问题)

---

## 快速开始

### 环境要求

| 项 | 要求 |
|----|------|
| Python | `>=3.12, <3.13` |
| 包管理 | [`uv`](https://github.com/astral-sh/uv) |
| 操作系统 | 支持类 Unix / Windows（守护进程监听 TCP 回环地址，不依赖 Unix Domain Socket） |
| LLM | 一个 Anthropic 或 OpenAI 兼容的 API Key（或本地 vLLM 等兼容端点） |

### 1. 安装依赖

```bash
uv sync
```

这会按照 `pyproject.toml` 创建虚拟环境并安装运行时与开发依赖，同时生成三个可执行入口：`workagent`、`workagent-core`、`workagent-tui`。

### 2. 配置 LLM

复制环境模板并按需修改：

```bash
cp .env.example .env
```

二选一配置大模型后端：

- **Anthropic（默认）**：在 `.env` 中填写 `ANTHROPIC_API_KEY`，模型默认 `claude-sonnet-4-6`。
- **OpenAI 兼容（含国产模型）**：设置 `WORKAGENT_LLM_PROVIDER=openai`，并填写 `WORKAGENT_OPENAI_API_KEY` 与可选的 `WORKAGENT_OPENAI_BASE_URL` 接入 DeepSeek / Kimi / Qwen / GLM 或本地 vLLM。例如：

```bash
WORKAGENT_LLM_PROVIDER=openai
WORKAGENT_OPENAI_API_KEY=sk-...
WORKAGENT_OPENAI_BASE_URL=https://api.deepseek.com/v1
WORKAGENT_LLM_DEFAULT_MODEL=deepseek-chat
```

### 3. 启动守护进程

```bash
# 前台运行（Ctrl+C 优雅退出）
uv run workagent-core

# 或以后台方式启动（由 CLI 托管守护进程）
uv run workagent core start
```

默认监听 `127.0.0.1:7437`。启动后用 `ping` 验证连通性：

```bash
uv run workagent ping
# → pong server=0.0.1 uptime=12ms latency=2ms
```

### 4. 发起一次任务

```bash
# 一次性任务（one-shot）：直接给目标，返回后自动结束
uv run workagent run --goal "读取 README.md，总结它的主要章节"

# 多轮对话（需要先启动守护进程）
uv run workagent chat

# 或使用终端界面（主前端，推荐）
uv run workagent-tui
```

---

## 如何使用

### 命令行 CLI

`workagent` 提供用于脚本化测试与快速调试的子命令（不是主要交互界面，主要交互在 TUI）。

| 命令 | 说明 |
|------|------|
| `workagent ping` | 探测守护进程，返回版本与延迟 |
| `workagent run --goal "..."` | 发起一次性 Agent 任务 |
| `workagent chat` | 进入多轮对话会话 |
| `workagent core start` | 后台启动守护进程 |
| `workagent core stop` | 停止守护进程 |
| `workagent core status` | 查看守护进程状态 |
| `workagent trace [run_id]` | 查看系统 trace（按层 / 方向过滤，支持 `--follow`） |
| `workagent --version` | 打印版本 |

示例：

```bash
uv run workagent run --goal "用 bash 执行 echo hello，把结果告诉我"
uv run workagent trace --layer llm --follow
```

### 终端界面 TUI

`workagent-tui` 是**主前端**（基于 [Textual](https://textual.textualize.io/)）。进入后你可以：

- 实时看到 LLM 流式 token 输出（Markdown 渲染）；
- 看到每一个工具调用以**可折叠块**呈现（折叠时显示摘要，展开后显示完整参数与输出）；
- 遇到需要审批的工具调用时，弹出**权限审批卡片**，可选择本次允许 / 始终允许 / 拒绝 / 始终拒绝；
- 观察上下文水位（context 占用百分比），在接近上限时触发压缩提示。

TUI 与守护进程断连不影响正在执行的任务——这正是双进程架构的价值之一。

### 会话 Session

一个 **Session** 把多轮 run 串到同一份上下文里，是多轮交互的基本单位。

- `mode`：`chat`（多轮，等待用户输入）或 `one_shot`（一次性，结束即关闭）。
- 每个 Session 在磁盘上有独立目录，包含 `meta.json`、`thread.jsonl`（对话历史）、`.tasks/`、`notes`（见下）、`summary_*.md`（压缩摘要）、`runs/<run_id>/`（每次 run 的事件与 trace）。
- 内置 `note_save` 工具可在 run 中写入 **notes**，作为跨 run 的持久记忆。

在 TUI 中创建会话并连续对话即可；底层协议命令为 `session.create` / `session.send_message` / `session.get_history` / `session.close`（详见 `WIRE_PROTOCOL.md`）。

### 技能 Skill

Skill 是一个带 frontmatter 的 Markdown 文件，定义一段 system prompt 模板、描述与可选的工具白名单。消息以 `/` 开头时触发技能解析：

```
/commit -m "Fix bug"
```

解析逻辑（`src/workagent/core/skills/loader.py`）：

1. 去掉 `/`，第一个词为技能名，其余为 `$ARGUMENTS` 参数；
2. 按优先级查找文件：**项目本地** `.workagent/skills` → **用户全局** `~/.workagent/skills` → **内建**；
3. 命中后，将正文作为 system prompt 覆盖、`$ARGUMENTS` 替换进模板，并按 `allowed_tools` 设置工具白名单。

技能文件支持扁平（`name.md`）与目录式（`name/SKILL.md`）两种布局。

### 子 Agent Subagent

当主 Agent 遇到自包含的子任务时，可通过 `spawn_agent` 工具派生一个**隔离冷启动**的子 Agent：

- 子 Agent 只拿到给定的 `prompt`，**不继承**当前对话历史；
- 支持 `run_in_background=true` 并行运行，之后用 `agent_result` 取回结果；
- 子 Agent 的 profile 同样按 项目本地 → 全局 → 内建 的优先级从 `agents/` 目录加载。

### 外部工具 MCP

通过标准 [MCP](https://modelcontextprotocol.io) 接入外部工具服务器：

- 在配置文件 `[mcp.servers]` 中声明服务器，`transport` 支持 `stdio` 或 `tcp`；
- 守护进程启动时会连接每个服务器并**自动发现工具**，注册到工具注册表供 Agent 调用；
- 单个服务器连接失败会被记录日志并跳过，不影响其他能力。

详见下方[配置参考](#配置参考)。

---

## 核心概念与架构

### 总体架构

```text
┌───────────────────┐   JSON-RPC 2.0 / NDJSON (TCP 127.0.0.1:7437)   ┌──────────────────────────────┐
│  workagent  (CLI) │ ─────────────── 命令 (client → server) ───────▶ │                              │
│ workagent-tui     │ ◀────────────── 事件 (server → client) ──────── │       workagent-core        │
└───────────────────┘                                                │          (daemon)            │
                                                                      │                              │
                                                                      │   CoreApp / SocketServer    │
                                                                      │          │                  │
                                                                      │          ▼                  │
                                                                      │   SessionManager            │
                                                                      │          │                  │
                                                                      │          ▼                  │
                                                                      │   AgentRunner               │
                                                                      │          │                  │
                                                                      │          ▼                  │
                                                                      │   AgentLoop ──▶ LLMProvider │
                                                                      │          │                  │
                                                                      │          ▼                  │
                                                                      │   ToolRegistry              │
                                                                      │   (builtin / MCP / subagent)│
                                                                      │          │                  │
                                                                      │          ▼                  │
                                                                      │   PermissionManager         │
                                                                      │                              │
                                                                      │   EventBus ─▶ events.jsonl  │
                                                                      │            ─▶ trace.jsonl   │
                                                                      │            ─▶ TUI 订阅       │
                                                                      └──────────────────────────────┘
```

> 本仓库同时提供一张分层架构图：`docs/images/20260610114820_WorkAgent架构图-分层版.png`。

### Agent Loop（思考—行动—观察）

`AgentLoop`（`src/workagent/core/loop.py`）是运行时的心脏，实现 ReAct 风格的闭环：

1. **plan**：把当前 messages + 工具 schema 发给 LLM，拿到 `text`、`tool_calls`、`usage`、停止原因；
2. **act**：若 `stop_reason == tool_use`，逐个执行工具调用（经权限管理器），结果回填为 `tool_result`；
3. **observe**：把助手内容与工具结果追加进上下文，判断是否终止（`end_turn` 成功 / 超过 `max_steps` 失败 / `max_tokens` 时合成错误结果保持平衡）；
4. 循环直到结束；每步都会发布 `step.started` / `step.finished` 事件。

### 事件总线与可观测性

`EventBus` 是所有执行过程的外化通道。一次 run 的生命周期内会发布：

- `run.started` / `run.finished`
- `step.started` / `step.finished`
- `tool.call_started` / `tool.call_finished` / `tool.call_failed`
- `llm.model_selected` / `llm.token` / `llm.usage`
- `permission.requested`
- `session.*`、`log.line`、`context.compacted` 等

事件有两路出口：

- **持久化**：`EventWriter` 把每次 run 的事件写入 `runs/<run_id>/events.jsonl`；
- **实时推送**：通过 IPC 推送给已 `event.subscribe` 的客户端（TUI / trace 工具）。

### 工具与权限模型

工具都实现 `BaseTool`（`name` / `description` / `input_schema` / `invoke`），统一在 `ToolRegistry` 中注册。内置工具：

| 工具 | 作用 |
|------|------|
| `read_file` / `write_file` | 读写文件 |
| `bash` | 执行 shell 命令（默认需审批） |
| `list_dir` | 列目录 |
| `task_create` / `task_update` / `task_list` / `task_get` | 任务管理（共享同一 `TaskManager`） |
| `note_save` | 写入 session notes（持久记忆） |

外加 MCP 工具与子 Agent 工具。

`PermissionManager` 的评估分两层：

- **静态评估（不挂起）**：`deny_patterns`（bash 黑名单，最高优先、不可缓存绕过）→ `OUTSIDE_CWD` 启发式（跳出工作目录强制 ASK）→ session 级 always 缓存 → 持久化 always 缓存 → `allow_patterns` → 工具默认策略；
- **ASK 路径**：需要用户决策时，向客户端推送 `permission.requested` 事件，阻塞等待响应。决策包括 `allow_once` / `always_allow` / `deny_once` / `always_deny`。`always_*` 会写入 `policy.toml` 持久化（跨 session 生效），客户端断连时会自动拒绝该会话的待审请求以防止 Future 永久挂起。

### 会话与记忆

WorkAgent 的记忆分多层：

- **thread**：Session 的对话历史（`thread.jsonl`），多轮 run 在此累积；
- **notes**：通过 `note_save` 写入的要点记忆，跨 run 保留；
- **context files**：全局 `~/.workagent/context.md` 与项目本地 `.workagent/context.md`，在每次 run 开始时注入系统上下文；
- **compact 摘要**：长会话压缩后写回 thread，见下。

### 上下文治理（压缩）

长会话会面临上下文窗口压力，WorkAgent 提供两种压缩：

- **自动压缩**：当 `llm.usage.context_pct` 达到阈值（`compaction.auto_threshold`，默认 0 即关闭，推荐配合手动），对当前上下文做摘要替换；
- **手动压缩**：Session 级 `/compact`（或等价命令），将历史摘要写回 thread 并落盘 `summary_*.md`；
- **tool_result 截断**：超过 `compaction.tool_result_limit` 字符的工具结果会被截断到 `tool_result_keep` 字符，避免单次大输出撑爆上下文。

压缩由 `Compactor` 调用 LLM 生成包含「原目标 / 已完成 / 约束与发现 / 文件状态 / 待办 / 关键数据」六段式交接摘要。

### 链路追踪（Trace）

`TracingProvider` 包裹 LLM provider，把 IPC / Event / LLM 三层数据流记录到 `traces/daemon.jsonl`，可通过 `workagent trace` 按层（`--layer ipc|event|llm`）、方向（`--direction CORE→LLM`）、run（`run_id`）过滤，并支持 `--follow` 实时跟踪、`--raw` 输出原始 NDJSON。可配置 `trace.include_llm_payload` 决定是否记录完整负载。

### 协议（Wire Protocol）

客户端与守护进程之间的契约是**类型化的 JSON-RPC 2.0**。所有命令与事件都是 `src/workagent/core/bus/` 下的 Pydantic 模型，`Command` / `Event` 是带 `type` 判别字段的联合类型——新增一个命令或事件，意味着在 `commands.py` / `events.py` 中新增一个模型类并扩展对应联合类型。

协议文档 `WIRE_PROTOCOL.md` 由 `scripts/gen_protocol_doc.py` **自动生成**，改动 bus 模型后需重新生成并提交（CI 等价检查 `gen_protocol_doc.py --check`）。

---

## 配置参考

### 优先级

低 → 高：**内建默认值 → `~/.workagent/config.toml` → `.workagent/config.toml`（项目本地）→ `.env` → 系统环境变量**。

> 注意：若设置了 `WORKAGENT_CONFIG`，则只读该文件，不再叠加默认两个 TOML。未知配置键会触发进程退出（`SystemExit`），以此尽早暴露配置错误。

### `~/.workagent/config.toml` 示例

```toml
[core]
host = "127.0.0.1"
port = 7437

[logging]
level  = "INFO"          # DEBUG / INFO / WARNING / ERROR
file   = "~/.workagent/logs/core.log"   # 留空仅输出 stderr
format = "text"          # text | json

[agent]
max_steps = 20           # 单次 run 最大步数

[llm]
default_model  = "claude-sonnet-4-6"
router         = "static"        # static | rule_based | cost_budget
provider_type  = "anthropic"     # anthropic | openai

[openai]
api_key  = ""            # 留空则读 WORKAGENT_OPENAI_API_KEY / OPENAI_API_KEY
base_url = ""            # 留空用 OpenAI 官方端点；否则填自定义兼容端点

[trace]
enabled              = true
file                 = "~/.workagent/traces/daemon.jsonl"
include_llm_payload  = true      # false 时 LLM 记录只保留摘要

[permission]
timeout_s = 60.0       # 审批超时秒数，0 表示不超时

[compaction]
auto_threshold   = 0.0  # context_pct 触发自动压缩（0 禁用）
tool_result_limit = 8000
tool_result_keep  = 4000

[[mcp.servers]]
name      = "my-server"
transport = "stdio"     # stdio | tcp
command   = "npx"
args      = ["-y", "my-mcp-server"]
# tcp 传输用 host / port 代替 command / args
```

### 环境变量（最高优先级，覆盖 TOML）

| 变量 | 作用 |
|------|------|
| `WORKAGENT_HOST` / `WORKAGENT_PORT` | 守护进程监听地址 / 端口 |
| `WORKAGENT_CONFIG` | 指定唯一配置文件路径 |
| `WORKAGENT_LOG_LEVEL` / `WORKAGENT_LOG_FILE` / `WORKAGENT_LOG_FORMAT` | 日志 |
| `WORKAGENT_MAX_STEPS` | 单次 run 最大步数 |
| `WORKAGENT_LLM_PROVIDER` / `WORKAGENT_LLM_DEFAULT_MODEL` | 模型后端与默认模型 |
| `WORKAGENT_OPENAI_API_KEY` / `WORKAGENT_OPENAI_BASE_URL` | OpenAI 兼容后端 |
| `ANTHROPIC_API_KEY` | Anthropic 后端 |
| `WORKAGENT_TRACE_ENABLED` / `WORKAGENT_TRACE_FILE` / `WORKAGENT_TRACE_INCLUDE_LLM_PAYLOAD` | Trace |
| `WORKAGENT_PERMISSION_TIMEOUT_S` | 审批超时 |
| `WORKAGENT_COMPACT_THRESHOLD` / `WORKAGENT_COMPACT_TOOL_LIMIT` / `WORKAGENT_COMPACT_TOOL_KEEP` | 压缩参数 |

---

## 项目结构

```text
src/workagent/
├── cli/            # workagent 命令行入口与各子命令
├── core/
│   ├── app.py      # 守护进程主入口（CoreApp.run）
│   ├── runner.py   # AgentRunner：组装依赖、驱动一次完整 run
│   ├── loop.py     # AgentLoop：plan→act→observe 闭环
│   ├── context.py  # ExecutionContext：单次 run 的消息与状态
│   ├── bus/        # 类型化协议模型（envelope / commands / events）
│   ├── transport/  # SocketServer / SocketClient / IPC broadcaster
│   ├── events/     # EventBus 与 EventWriter（events.jsonl 持久化）
│   ├── llm/        # LLMProvider 抽象与 anthropic / openai 实现
│   ├── tools/      # 工具基类、注册表、内置工具（bash/read/write/list/task/note）
│   ├── permissions/# 权限策略评估、审批挂起、持久化 policy.toml
│   ├── session/    # SessionManager / SessionStore（磁盘持久化）
│   ├── compact/    # 上下文压缩器（LLM 生成交接摘要）
│   ├── trace/      # 三层链路追踪（IPC / event / LLM）
│   ├── mcp/        # MCP 客户端与服务器管理（工具发现 / 注册）
│   ├── skills/     # Skill 加载器（frontmatter 解析）
│   ├── subagent/   # 子 Agent 派生与后台任务注册表
│   ├── agents/     # 子 Agent profile 加载
│   ├── memory/     # context.md 加载
│   └── config.py   # 四级配置合并
├── tui/            # workagent-tui 终端界面（主前端）
└── __init__.py
```

---

## 开发与测试

```bash
# 安装 / 同步依赖
uv sync

# 代码风格与类型
uv run ruff check src tests scripts
uv run mypy src                       # 严格模式 (mypy --strict)

# 测试
uv run pytest tests/unit -v          # 仅单元测试（无需 daemon）
uv run pytest tests/integration -v   # 集成测试（fixture 自动拉起真实 daemon）
uv run pytest tests/ -v              # 全量

# 协议文档与整体校验
uv run python scripts/gen_protocol_doc.py     # 重新生成 WIRE_PROTOCOL.md
uv run python scripts/gen_protocol_doc.py --check   # 校验协议文档与源码同源（CI 等价）
make verify-s0                                # lint + 类型 + 测试 + 协议同源检查
```

代码约定：所有函数上方需有一行中文注释说明用途；测试函数上方需有两行中文注释（`# 功能：…` / `# 设计：…`）。详见 `AGENT.md` / `CLAUDE.md`。

---

## 常见问题

**Q：守护进程起不来，提示 `core already running at 127.0.0.1:7437`？**
已有实例在运行。`kill $(pgrep -f workagent-core)` 后重试；端口冲突可用 `WORKAGENT_PORT=8000 uv run workagent-core` 换端口。

**Q：可以不用 Anthropic，用国产 / 本地模型吗？**
可以。设置 `WORKAGENT_LLM_PROVIDER=openai` 并填 `WORKAGENT_OPENAI_API_KEY` 与 `WORKAGENT_OPENAI_BASE_URL` 即可接入任意 OpenAI 兼容端点（DeepSeek / Kimi / Qwen / GLM / 本地 vLLM 等）。

**Q：工具执行前为什么要审批？**
`bash` 等工具默认策略为 ASK，确保本地执行具有显式授权。你可在审批卡片选择 `always_allow` 写入 `policy.toml` 持久化，后续无需重复确认；`deny_patterns` 与跳出工作目录的启发式规则始终强制拦截。

**Q：长会话上下文爆了怎么办？**
使用 `/compact` 手动压缩，或开启 `compaction.auto_threshold` 自动压缩；工具结果也会按 `tool_result_limit` 自动截断。

**Q：事件 / trace 文件在哪里？**
每次 run 的事件在 `runs/<run_id>/events.jsonl`，系统级 trace 在 `traces/daemon.jsonl`（路径可配）。均可用 `workagent trace` 回放查看。

---

> 协议契约、事件字段与错误码以 [`WIRE_PROTOCOL.md`](./WIRE_PROTOCOL.md) 为准（自动生成，请勿手改）。
> 守护进程运维命令与常见错误见 [`RUNBOOK.md`](./RUNBOOK.md)。
