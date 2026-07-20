# WorkAgent 从零到一：构建教程

> 一份带你从空仓库走到完整本地 Agent 运行时的分层教程。
> 每一章都是一个**可以独立运转、且为下一章打好地基**的真实阶段，而不是"先写一个脚本、后面再慢慢重构"。

---

## 这份教程在讲什么

WorkAgent 不是"调一次大模型就结束"的脚本，而是一套本地运行的 **Agent 运行时（runtime）**：

- **双进程架构**：`workagent-core` 是常驻守护进程（daemon）；`workagent`（CLI）与 `workagent-tui`（终端界面）是它的客户端。
- **真实 IPC 契约**：客户端与守护进程之间用 **JSON-RPC 2.0 over NDJSON**（TCP 回环地址）通信，所有消息都是带 `type` 判别字段的 Pydantic 类型化模型。
- **事件外化**：守护进程把每一步执行（规划、工具调用、LLM token、权限审批……）以事件流的形式实时推给客户端，并落盘到 `events.jsonl`，可回放。

本教程分 9 章，对应项目真实的演进路线。你读完这 9 章，就能完整理解：**一个生产级本地 Agent，是怎么从"一行能 ping 通的 socket"一步步长成"会规划、会记忆、会审批、能接外部工具"的系统的。**

---

## 路线图：8 个阶段 + 1 条贯穿主线

| 阶段 | 主题 | 这一阶段真正解决的问题 |
|------|------|------------------------|
| **S0** | 骨架与协议契约 | CLI 和 daemon 通过真实 IPC 完成一次 ping/pong |
| **S1** | Agent 最小闭环 | 一次 `run` 从 goal 到 LLM、工具、事件文件完整跑通 |
| **S2** | 事件流外化 | AgentRunner 搬进 daemon，CLI/TUI 通过 IPC 订阅同一份事件流 |
| **S3** | 自主规划与 TUI | Agent 能用任务工具拆解复杂目标，TUI 展示完整执行过程 |
| **Trace** | 系统级时间线 | IPC / EventBus / LLM 三层数据流可追踪、可回放 |
| **S4** | 会话与记忆 | 多轮 run 进入同一个 session，thread 和 notes 接住上下文 |
| **S5** | 工具安全 | 工具调用前有参数校验、权限审批、失败分类和重试 |
| **S6** | 上下文治理 | 长会话下有 context 水位、tool_result 截断和 compact |
| **S7** | 扩展边界 | Skills、Subagents、MCP 让 Agent 可组织、可派生、可接外部工具 |

> **为什么从第一章起就不是"脚本 + 重构"？**
> 因为这套系统的核心复杂度（IPC 协议、事件总线、双进程生命周期、权限挂起）从 S0 就被设计成"对的形状"。
> S0 写的 `Command`/`Event` 判别联合、S2 铺开的 `EventBus`，到 S7 接入 MCP 时**完全不需要改协议骨架**——只是往联合类型里加一个模型类。
> 每一章都在已有契约上"长"出新能力，而不是推翻重来。这正是本教程想让你体会的工程节奏。

---

## 如何使用这份教程

### 前置条件

| 项 | 要求 |
|----|------|
| Python | `>=3.12, <3.13`（用 [`uv`](https://github.com/astral-sh/uv) 管理） |
| 包管理 | `uv sync` 后生成 `workagent` / `workagent-core` / `workagent-tui` 三个入口 |
| LLM | 一个 Anthropic 或 OpenAI 兼容 API Key（首选 Anthropic：`ANTHROPIC_API_KEY`） |
| 操作系统 | 类 Unix / Windows（守护进程监听 TCP 回环地址，不依赖 Unix Domain Socket） |

### 建议的阅读方式

1. 按 S0 → S7 的顺序读，**不要跳章**——每章的结尾都会预告下一章要解决的问题。
2. 每章都给出**真实源码路径**与**可运行命令**。建议你一边读一边 `uv run workagent-core` + `uv run workagent ...` 实际跑一遍。
3. 协议相关章节（S0/S2/Trace）请配合 `WIRE_PROTOCOL.md`（由 `scripts/gen_protocol_doc.py` 自动生成，请勿手改）对照阅读。

### 源码地图（按章节速查）

| 章节 | 关键目录 / 文件 |
|------|----------------|
| S0 | `src/workagent/core/bus/`（envelope/commands/events）、`transport/socket_server.py`、`transport/socket_client.py`、`core/app.py`、`cli/commands/ping.py` |
| S1 | `core/runner.py`、`core/loop.py`、`core/context.py`、`core/llm/`、`core/tools/`、`cli/commands/run.py` |
| S2 | `core/events/bus.py`、`core/events/writer.py`、`core/transport/ipc_broadcaster.py`、`core/app.py`（subscribe handler） |
| S3 | `core/task/`、`core/tools/builtin/task_*.py`、`tui/app.py` |
| Trace | `core/trace/`（record/writer/provider）、`cli/commands/trace.py` |
| S4 | `core/session/`（manager/model/store）、`core/tools/builtin/note_save.py`、`core/memory/loader.py` |
| S5 | `core/permissions/`（manager/policy/storage）、`core/tools/invocation.py` |
| S6 | `core/compact/`（compactor/budget）、`core/config.py`（compaction 段） |
| S7 | `core/skills/loader.py`、`core/subagent/`、`core/mcp/`、`core/agents/loader.py` |

---

## 一个贯穿全篇的约定

所有函数上方需有一行中文注释说明用途（`AGENT.md` / `CLAUDE.md` 强制要求）；测试函数上方需有两行中文注释（`# 功能：` / `# 设计：`）。本教程里的代码片段均来自真实源码，路径已标注，方便你跳转核对。

> 下一章：[S0 骨架与协议契约](./S0-骨架与协议契约.md)
