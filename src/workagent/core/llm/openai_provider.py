from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx
from openai import APIConnectionError, AsyncOpenAI

from workagent.core.bus.events import LlmModelSelectedEvent, LlmTokenEvent, LlmUsageEvent
from workagent.core.events.bus import EventBus
from workagent.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

_MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    # OpenAI
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4-turbo": 128_000,
    "o3-mini": 200_000,
    # DeepSeek
    "deepseek-chat": 128_000,
    "deepseek-reasoner": 128_000,
    # Moonshot / Kimi
    "moonshot-v1-8k": 8_000,
    "moonshot-v1-32k": 32_000,
    "moonshot-v1-128k": 128_000,
    # Qwen
    "qwen-max": 32_000,
    "qwen-plus": 128_000,
    "qwen-turbo": 128_000,
    # GLM
    "glm-4": 128_000,
    "glm-4-flash": 128_000,
}

_MAX_STREAM_RETRIES = 3
_RETRY_BACKOFF_S = (1.0, 2.0, 4.0)

log = logging.getLogger(__name__)

# 返回指定模型的最大 context window token 数；未知模型默认 128k
def _context_window(model: str) -> int:
    return _MODEL_CONTEXT_WINDOWS.get(model, 128_000)


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 将 Anthropic 格式的消息列表转换为 OpenAI 格式；system 提示作为首条 system 消息
def _convert_messages(
    messages: list[dict[str, object]],
    system: str | None = None,
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    if system:
        result.append({"role": "system", "content": system})

    for msg in messages:
        role = msg["role"]
        content = msg["content"]

        # 简单字符串内容直接映射
        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue

        # content 是 block 列表时，按类型拆分处理
        if not isinstance(content, list):
            # 兜底：非字符串非列表直接转为字符串
            result.append({"role": role, "content": str(content)})
            continue

        text_parts: list[str] = []
        tool_calls: list[dict[str, object]] = []
        tool_result_msgs: list[dict[str, object]] = []

        for block in content:
            if not isinstance(block, dict):
                text_parts.append(str(block))
                continue

            btype = block.get("type", "")

            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                # Anthropic tool_use → OpenAI function tool_call
                tool_calls.append({
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {})),
                    },
                })
            elif btype == "tool_result":
                # Anthropic tool_result → OpenAI role=tool 消息
                tool_result_msgs.append({
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id", ""),
                    "content": block.get("content", ""),
                })
            elif btype == "thinking":
                # thinking blocks 仅供 Anthropic extended thinking 使用，OpenAI 不支持，直接丢弃
                pass

        # 拼装结果
        if role == "assistant":
            assistant_msg: dict[str, object] = {"role": "assistant"}
            if text_parts:
                assistant_msg["content"] = "".join(text_parts)
            elif tool_calls:
                assistant_msg["content"] = None
            else:
                assistant_msg["content"] = ""
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            result.append(assistant_msg)
        elif role == "user":
            # tool_result 消息必须紧跟前一条 assistant tool_calls 消息
            for tr in tool_result_msgs:
                result.append(tr)
            # 文本部分保留为 user 消息
            if text_parts:
                result.append({"role": "user", "content": "".join(text_parts)})
        else:
            # 其他 role（如 system）直接保留
            if text_parts:
                result.append({"role": role, "content": "".join(text_parts)})

    return result


# 将 Anthropic 格式的工具 schema 列表转换为 OpenAI function calling 格式
def _convert_tool_schemas(
    tool_schemas: list[dict[str, object]],
) -> list[dict[str, object]]:
    if not tool_schemas:
        return []
    result: list[dict[str, object]] = []
    for schema in tool_schemas:
        result.append({
            "type": "function",
            "function": {
                "name": schema.get("name", ""),
                "description": schema.get("description", ""),
                "parameters": schema.get("input_schema", {}),
            },
        })
    return result


# 将 OpenAI finish_reason 映射为 Anthropic stop_reason
def _map_stop_reason(finish_reason: str | None) -> str:
    mapping = {
        "stop": "end_turn",
        "tool_calls": "tool_use",
        "length": "max_tokens",
    }
    return mapping.get(finish_reason or "stop", "end_turn")


class OpenAIProvider:
    # 初始化 OpenAI 兼容客户端；支持自定义 base_url 以接入国产模型；client 可在测试时注入
    def __init__(
        self,
        model: str,
        *,
        base_url: str | None = None,
        client: Any = None,
    ) -> None:
        if client is None:
            # 优先读取 WORKAGENT_OPENAI_API_KEY，兼容 OPENAI_API_KEY
            api_key = os.environ.get("WORKAGENT_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
            if not api_key:
                raise SystemExit("WORKAGENT_OPENAI_API_KEY or OPENAI_API_KEY not set")
            # base_url 优先读取参数，其次读取环境变量
            effective_base_url = base_url or os.environ.get("WORKAGENT_OPENAI_BASE_URL")
            # base_url 为空时传 None 让 SDK 使用默认端点
            self._client: Any = AsyncOpenAI(
                api_key=api_key,
                base_url=effective_base_url if effective_base_url else None,
                max_retries=3,
            )
        else:
            self._client = client
        self._model = model

    # 流式调用 OpenAI 兼容 API，逐 token 发布事件并返回 LlmResponse；网络中断时自动重试
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        await bus.publish(
            LlmModelSelectedEvent(run_id=run_id, model=self._model, strategy="static", ts=_now())
        )

        openai_messages = _convert_messages(messages, system=system)
        openai_tools = _convert_tool_schemas(tool_schemas)

        kwargs: dict[str, object] = {
            "model": self._model,
            "messages": openai_messages,
            "max_tokens": 8192,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if openai_tools:
            kwargs["tools"] = openai_tools

        text_parts: list[str] = []
        finish_reason: str | None = None
        # OpenAI 流式 tool_calls 是增量片段，需要按 index 拼装
        tool_call_fragments: dict[int, dict[str, Any]] = {}
        usage_data: dict[str, int] = {}

        for attempt in range(1, _MAX_STREAM_RETRIES + 1):
            text_parts = []
            tool_call_fragments = {}
            finish_reason = None
            usage_data = {}
            try:
                stream = await self._client.chat.completions.create(**kwargs)
                async for chunk in stream:
                    if not chunk.choices:
                        # 仅包含 usage 的尾部 chunk（无 choices）
                        if hasattr(chunk, "usage") and chunk.usage is not None:
                            usage_data["input_tokens"] = chunk.usage.prompt_tokens or 0
                            usage_data["output_tokens"] = chunk.usage.completion_tokens or 0
                        continue

                    choice = chunk.choices[0]
                    delta = choice.delta

                    # 文本 token
                    if delta.content:
                        # 仅首次尝试发布 token 事件，避免重试时重复
                        if attempt == 1:
                            await bus.publish(
                                LlmTokenEvent(run_id=run_id, token=delta.content, ts=_now())
                            )
                        text_parts.append(delta.content)

                    # 工具调用片段按 index 拼装
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index
                            if idx not in tool_call_fragments:
                                tool_call_fragments[idx] = {
                                    "id": "",
                                    "name": "",
                                    "arguments_chunks": [],
                                }
                            if tc.id:
                                tool_call_fragments[idx]["id"] = tc.id
                            if tc.function and tc.function.name:
                                tool_call_fragments[idx]["name"] = tc.function.name
                            if tc.function and tc.function.arguments:
                                tool_call_fragments[idx]["arguments_chunks"].append(
                                    tc.function.arguments
                                )

                    # finish_reason 出现在最后一个 chunk
                    if choice.finish_reason is not None:
                        finish_reason = choice.finish_reason

                    # 尾部 usage（部分模型在流末尾返回）
                    if hasattr(chunk, "usage") and chunk.usage is not None:
                        usage_data["input_tokens"] = chunk.usage.prompt_tokens or 0
                        usage_data["output_tokens"] = chunk.usage.completion_tokens or 0

                break  # 成功完成流式请求
            except (
                APIConnectionError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.ConnectError,
            ) as exc:
                if attempt == _MAX_STREAM_RETRIES:
                    log.error(
                        "stream failed after %d attempts run_id=%s step=%d: %s",
                        _MAX_STREAM_RETRIES, run_id, step, exc,
                    )
                    raise
                delay = _RETRY_BACKOFF_S[attempt - 1]
                log.warning(
                    "stream dropped (attempt %d/%d) run_id=%s step=%d: %s — retrying in %.0fs",
                    attempt, _MAX_STREAM_RETRIES, run_id, step, exc, delay,
                )
                await asyncio.sleep(delay)

        # 拼装 tool_calls
        tool_calls: list[ToolCallBlock] = []
        for idx in sorted(tool_call_fragments.keys()):
            frag = tool_call_fragments[idx]
            arguments_str = "".join(frag["arguments_chunks"])
            try:
                arguments_dict = json.loads(arguments_str) if arguments_str else {}
            except json.JSONDecodeError:
                log.warning(
                    "tool_call arguments JSON decode failed run_id=%s name=%s, using empty dict",
                    run_id, frag["name"],
                )
                arguments_dict = {}
            tool_calls.append(
                ToolCallBlock(id=frag["id"], name=frag["name"], input=arguments_dict)
            )

        # stop_reason 映射
        stop_reason = _map_stop_reason(finish_reason)

        # 如果有 tool_calls 但 finish_reason 是 stop，修正为 tool_use
        if tool_calls and stop_reason == "end_turn":
            stop_reason = "tool_use"

        # usage 统计；若流式未返回 usage，则用估算值
        input_tokens = usage_data.get("input_tokens", 0)
        output_tokens = usage_data.get("output_tokens", 0)
        if not input_tokens and not output_tokens:
            # 粗略估算：输入 ≈ messages 字符数/4，输出 ≈ 生成文本字符数/4
            input_tokens = sum(len(str(m)) for m in messages) // 4
            output_tokens = len("".join(text_parts)) // 4

        context_pct = input_tokens / _context_window(self._model)

        await bus.publish(
            LlmUsageEvent(
                run_id=run_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_input_tokens=0,   # OpenAI 兼容端点不支持 prompt caching
                cache_creation_input_tokens=0,
                context_pct=context_pct,
                ts=_now(),
            )
        )

        return LlmResponse(
            stop_reason=stop_reason,
            tool_calls=tool_calls,
            text="".join(text_parts),
            thinking_blocks=[],  # OpenAI 兼容端点不支持 extended thinking
            usage=UsageStats(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
                context_pct=context_pct,
            ),
        )
