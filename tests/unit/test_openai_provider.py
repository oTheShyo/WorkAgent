from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from workagent.core.events.bus import EventBus
from workagent.core.llm.openai_provider import (
    OpenAIProvider,
    _convert_messages,
    _convert_tool_schemas,
    _map_stop_reason,
)

# --- helpers ----------------------------------------------------------------


# 异步可迭代 mock，支持 async for 遍历 chunk 列表
class FakeAsyncStream:
    def __init__(self, chunks: list[MagicMock]) -> None:
        self._chunks = chunks

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


# 构造 mock client，返回给定的 chunks 作为流式响应
def _make_mock_client(chunks: list[MagicMock]) -> MagicMock:
    mock_stream = FakeAsyncStream(chunks)
    mock_client = MagicMock()
    mock_client.chat = MagicMock()
    mock_client.chat.completions = MagicMock()
    mock_client.chat.completions.create = AsyncMock(return_value=mock_stream)
    return mock_client


# --- 消息格式转换测试 ─────────────────────────────────────────────────────


# 功能：验证简单字符串消息的转换
# 设计：最基础场景，content 是字符串时应原样映射
def test_convert_simple_user_message() -> None:
    msgs = [{"role": "user", "content": "hello"}]
    result = _convert_messages(msgs, system=None)
    assert result == [{"role": "user", "content": "hello"}]


# 功能：验证 system 提示作为首条消息注入
# 设计：Anthropic 把 system 作为独立参数，OpenAI 需要放在 messages 里
def test_convert_system_prompt() -> None:
    msgs = [{"role": "user", "content": "hello"}]
    result = _convert_messages(msgs, system="You are helpful")
    assert result[0] == {"role": "system", "content": "You are helpful"}
    assert result[1] == {"role": "user", "content": "hello"}


# 功能：验证 assistant 消息中 text 和 tool_use blocks 的拆分
# 设计：Anthropic 把 text 和 tool_use 放在同一个 content 列表，OpenAI 需要拆成 content + tool_calls
def test_convert_assistant_with_tool_use() -> None:
    msgs = [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me check"},
                {
                    "type": "tool_use",
                    "id": "call_123",
                    "name": "bash",
                    "input": {"command": "ls"},
                },
            ],
        }
    ]
    result = _convert_messages(msgs)
    assert len(result) == 1
    assert result[0]["role"] == "assistant"
    assert result[0]["content"] == "Let me check"
    assert len(result[0]["tool_calls"]) == 1
    tc = result[0]["tool_calls"][0]
    assert tc["id"] == "call_123"
    assert tc["function"]["name"] == "bash"
    assert json.loads(tc["function"]["arguments"]) == {"command": "ls"}


# 功能：验证 assistant 消息仅含 tool_use 时 content 设为 None
# 设计：OpenAI 规范要求 assistant 消息在仅含 tool_calls 时 content 为 null
def test_convert_assistant_only_tool_calls() -> None:
    msgs = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "bash",
                    "input": {"command": "pwd"},
                },
            ],
        }
    ]
    result = _convert_messages(msgs)
    assert result[0]["content"] is None
    assert len(result[0]["tool_calls"]) == 1


# 功能：验证 tool_result blocks 转为独立的 role=tool 消息
# 设计：Anthropic 把多个 tool_result 放在同一 user 消息的 content 列表里，OpenAI 要求每个结果独立一条
def test_convert_tool_result_blocks() -> None:
    msgs = [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "call_1", "name": "bash", "input": {"command": "ls"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "file1.txt"},
            ],
        },
    ]
    result = _convert_messages(msgs)
    # assistant 消息带 tool_calls
    assert result[0]["role"] == "assistant"
    assert "tool_calls" in result[0]
    # tool_result 变为 role=tool 的独立消息
    assert result[1]["role"] == "tool"
    assert result[1]["tool_call_id"] == "call_1"
    assert result[1]["content"] == "file1.txt"


# 功能：验证 thinking blocks 在转换中被丢弃
# 设计：OpenAI 不支持 extended thinking，必须过滤掉以免发送不兼容的内容
def test_convert_thinking_blocks_dropped() -> None:
    msgs = [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "inner thought", "signature": "sig123"},
                {"type": "text", "text": "visible answer"},
            ],
        }
    ]
    result = _convert_messages(msgs)
    assert len(result) == 1
    assert result[0]["content"] == "visible answer"
    assert "tool_calls" not in result[0]


# 功能：验证混合 text + tool_result 的 user 消息拆分
# 设计：user 消息同时含文本和工具结果时，文本保留为 user 消息，结果转为 tool 消息
def test_convert_user_mixed_text_and_tool_result() -> None:
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check this"},
                {"type": "tool_result", "tool_use_id": "call_1", "content": "result"},
            ],
        }
    ]
    result = _convert_messages(msgs)
    # tool_result 先输出
    assert result[0]["role"] == "tool"
    assert result[0]["tool_call_id"] == "call_1"
    # text 后输出
    assert result[1]["role"] == "user"
    assert result[1]["content"] == "check this"


# --- 工具 schema 转换测试 ────────────────────────────────────────────────


# 功能：验证 Anthropic 工具 schema 到 OpenAI function 格式的转换
# 设计：input_schema → parameters 键名映射，并包裹在 type:function + function 外壳中
def test_convert_tool_schemas() -> None:
    anthropic_schemas = [
        {
            "name": "bash",
            "description": "Run a shell command",
            "input_schema": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        }
    ]
    result = _convert_tool_schemas(anthropic_schemas)
    assert len(result) == 1
    assert result[0]["type"] == "function"
    assert result[0]["function"]["name"] == "bash"
    assert result[0]["function"]["description"] == "Run a shell command"
    assert result[0]["function"]["parameters"]["properties"]["command"]["type"] == "string"


# 功能：验证空工具 schema 列表返回空列表
# 设计：compactor 调用 chat 时传空 schemas，不应生成任何 tool 定义
def test_convert_empty_tool_schemas() -> None:
    assert _convert_tool_schemas([]) == []


# --- stop_reason 映射测试 ──────────────────────────────────────────────


# 功能：验证 OpenAI finish_reason 到 Anthropic stop_reason 的映射
# 设计：三种主要映射 stop→end_turn, tool_calls→tool_use, length→max_tokens，未知值默认 end_turn
def test_map_stop_reason() -> None:
    assert _map_stop_reason("stop") == "end_turn"
    assert _map_stop_reason("tool_calls") == "tool_use"
    assert _map_stop_reason("length") == "max_tokens"
    assert _map_stop_reason(None) == "end_turn"
    assert _map_stop_reason("unknown") == "end_turn"


# --- Provider 集成测试 ────────────────────────────────────────────────


# 功能：验证 OpenAIProvider 能通过注入 mock client 正确处理流式文本响应
# 设计：模拟 OpenAI SDK 流式返回纯文本，确认 token 事件发布、LlmResponse 字段完整
@pytest.mark.asyncio
async def test_provider_text_response() -> None:
    # 构造 mock stream chunks
    chunk1 = MagicMock()
    chunk1.choices = [MagicMock()]
    chunk1.choices[0].delta = MagicMock(content="Hello")
    chunk1.choices[0].delta.tool_calls = None
    chunk1.choices[0].finish_reason = None
    chunk1.usage = None

    chunk2 = MagicMock()
    chunk2.choices = [MagicMock()]
    chunk2.choices[0].delta = MagicMock(content=" world")
    chunk2.choices[0].delta.tool_calls = None
    chunk2.choices[0].finish_reason = "stop"
    chunk2.usage = MagicMock(prompt_tokens=10, completion_tokens=5)

    # 构造 mock client
    mock_client = _make_mock_client([chunk1, chunk2])

    provider = OpenAIProvider(model="test-model", client=mock_client)
    bus = EventBus()
    response = await provider.chat(
        messages=[{"role": "user", "content": "hi"}],
        tool_schemas=[],
        bus=bus,
        run_id="test-run",
        step=1,
        system="You are helpful",
    )

    assert response.stop_reason == "end_turn"
    assert response.text == "Hello world"
    assert response.tool_calls == []
    assert response.thinking_blocks == []
    assert response.usage is not None
    assert response.usage.input_tokens == 10
    assert response.usage.output_tokens == 5


# 功能：验证 OpenAIProvider 能正确处理流式工具调用
# 设计：模拟 OpenAI SDK 流式返回 tool_calls delta 片段，确认 ToolCallBlock 拼装正确
@pytest.mark.asyncio
async def test_provider_tool_call_response() -> None:
    # 工具调用片段：id 和 name 在第一个 chunk，arguments 在后续 chunk
    tc_delta1 = MagicMock()
    tc_delta1.index = 0
    tc_delta1.id = "call_abc"
    tc_delta1.function = MagicMock()
    tc_delta1.function.name = "bash"
    tc_delta1.function.arguments = None

    tc_delta2 = MagicMock()
    tc_delta2.index = 0
    tc_delta2.id = None
    tc_delta2.function = MagicMock()
    tc_delta2.function.name = None
    tc_delta2.function.arguments = '{"comm'

    tc_delta3 = MagicMock()
    tc_delta3.index = 0
    tc_delta3.id = None
    tc_delta3.function = MagicMock()
    tc_delta3.function.name = None
    tc_delta3.function.arguments = 'and": "ls"}'

    chunk1 = MagicMock()
    chunk1.choices = [MagicMock()]
    chunk1.choices[0].delta = MagicMock(content=None, tool_calls=[tc_delta1])
    chunk1.choices[0].finish_reason = None
    chunk1.usage = None

    chunk2 = MagicMock()
    chunk2.choices = [MagicMock()]
    chunk2.choices[0].delta = MagicMock(content=None, tool_calls=[tc_delta2])
    chunk2.choices[0].finish_reason = None
    chunk2.usage = None

    chunk3 = MagicMock()
    chunk3.choices = [MagicMock()]
    chunk3.choices[0].delta = MagicMock(content=None, tool_calls=[tc_delta3])
    chunk3.choices[0].finish_reason = "tool_calls"
    chunk3.usage = MagicMock(prompt_tokens=20, completion_tokens=10)

    mock_client = _make_mock_client([chunk1, chunk2, chunk3])

    provider = OpenAIProvider(model="test-model", client=mock_client)
    bus = EventBus()
    response = await provider.chat(
        messages=[{"role": "user", "content": "list files"}],
        tool_schemas=[{"name": "bash", "description": "Run command", "input_schema": {"type": "object"}}],
        bus=bus,
        run_id="test-run",
        step=1,
    )

    assert response.stop_reason == "tool_use"
    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].id == "call_abc"
    assert response.tool_calls[0].name == "bash"
    assert response.tool_calls[0].input == {"command": "ls"}


# 功能：验证 finish_reason 为 stop 但存在 tool_calls 时修正为 tool_use
# 设计：部分国产模型返回 stop 但同时有 tool_calls，需要兼容修正
@pytest.mark.asyncio
async def test_provider_stop_with_tool_calls_auto_fix() -> None:
    tc_delta = MagicMock()
    tc_delta.index = 0
    tc_delta.id = "call_fix"
    tc_delta.function = MagicMock()
    tc_delta.function.name = "bash"
    tc_delta.function.arguments = '{"command":"pwd"}'

    chunk = MagicMock()
    chunk.choices = [MagicMock()]
    chunk.choices[0].delta = MagicMock(content=None, tool_calls=[tc_delta])
    chunk.choices[0].finish_reason = "stop"  # 模型返回了 stop 但有 tool_calls
    chunk.usage = MagicMock(prompt_tokens=10, completion_tokens=5)

    mock_client = _make_mock_client([chunk])

    provider = OpenAIProvider(model="test-model", client=mock_client)
    bus = EventBus()
    response = await provider.chat(
        messages=[{"role": "user", "content": "pwd"}],
        tool_schemas=[{"name": "bash", "description": "Run", "input_schema": {"type": "object"}}],
        bus=bus,
        run_id="test-run",
        step=1,
    )

    assert response.stop_reason == "tool_use"  # 修正为 tool_use


# 功能：验证流式无 usage 时使用估算值
# 设计：部分国产模型端点不在流式响应中返回 usage，provider 应使用字符估算而不崩溃
@pytest.mark.asyncio
async def test_provider_usage_estimation_when_missing() -> None:
    chunk = MagicMock()
    chunk.choices = [MagicMock()]
    chunk.choices[0].delta = MagicMock(content="answer text")
    chunk.choices[0].delta.tool_calls = None
    chunk.choices[0].finish_reason = "stop"
    chunk.usage = None  # 模型不返回 usage

    mock_client = _make_mock_client([chunk])

    provider = OpenAIProvider(model="test-model", client=mock_client)
    bus = EventBus()
    response = await provider.chat(
        messages=[{"role": "user", "content": "hello"}],
        tool_schemas=[],
        bus=bus,
        run_id="test-run",
        step=1,
    )

    assert response.usage is not None
    assert response.usage.input_tokens > 0  # 粗略估算应有正值
    assert response.usage.output_tokens > 0


# 功能：验证 tool_call arguments JSON 解析失败时降级为空字典
# 设计：部分模型可能返回非法 JSON arguments，provider 应容错处理而非抛异常
@pytest.mark.asyncio
async def test_provider_tool_call_bad_json_arguments() -> None:
    tc_delta = MagicMock()
    tc_delta.index = 0
    tc_delta.id = "call_bad"
    tc_delta.function = MagicMock()
    tc_delta.function.name = "bash"
    tc_delta.function.arguments = "not-json{"

    chunk = MagicMock()
    chunk.choices = [MagicMock()]
    chunk.choices[0].delta = MagicMock(content=None, tool_calls=[tc_delta])
    chunk.choices[0].finish_reason = "tool_calls"
    chunk.usage = MagicMock(prompt_tokens=10, completion_tokens=5)

    mock_client = _make_mock_client([chunk])

    provider = OpenAIProvider(model="test-model", client=mock_client)
    bus = EventBus()
    response = await provider.chat(
        messages=[{"role": "user", "content": "test"}],
        tool_schemas=[],
        bus=bus,
        run_id="test-run",
        step=1,
    )

    assert len(response.tool_calls) == 1
    assert response.tool_calls[0].input == {}  # JSON 解析失败降级为空字典


# --- config provider_type 测试 ──────────────────────────────────────────


# 功能：验证 config 中 provider_type 字段能正确读取环境变量
# 设计：测试 WORKAGENT_LLM_PROVIDER 环境变量设置后，config.llm.provider_type 被正确覆盖
def test_config_provider_type_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from workagent.core.config import WorkAgentConfig, _apply_env

    config = WorkAgentConfig()
    monkeypatch.setenv("WORKAGENT_LLM_PROVIDER", "openai")
    _apply_env(config)
    assert config.llm.provider_type == "openai"


# 功能：验证 config 中 openai section 能正确读取环境变量
# 设计：测试 WORKAGENT_OPENAI_API_KEY 和 WORKAGENT_OPENAI_BASE_URL 的覆盖
def test_config_openai_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from workagent.core.config import WorkAgentConfig, _apply_env

    config = WorkAgentConfig()
    monkeypatch.setenv("WORKAGENT_OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("WORKAGENT_OPENAI_BASE_URL", "https://api.deepseek.com/v1")
    _apply_env(config)
    assert config.openai.api_key == "sk-test"
    assert config.openai.base_url == "https://api.deepseek.com/v1"
