"""
OpenAI Compatible Provider — OpenAI 兼容 API

Covers: OpenAI, MiniMax, Moonshot/Kimi, DeepSeek, Qwen, and any custom endpoint.
涵盖：OpenAI、MiniMax、Kimi、DeepSeek、Qwen 及任何自定义端点。
"""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncGenerator

from cc_mini_agent.providers.base import LLMProvider, LLMResponse, LLMStreamEvent, LLMToolCall

logger = logging.getLogger(__name__)


class OpenAICompatibleProvider(LLMProvider):
    """Provider for any OpenAI-compatible API / OpenAI 兼容 API 的 Provider
    Covers: OpenAI, MiniMax, Moonshot/Kimi, DeepSeek, and any custom endpoint.
    涵盖：OpenAI、MiniMax、Kimi、DeepSeek 及任何自定义端点。
    """

    name = "openai_compatible"

    def __init__(self, api_key: str, base_url: str = "https://api.openai.com/v1", **kwargs):
        from openai import AsyncOpenAI
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self._extra = kwargs  # e.g. reasoning_split for MiniMax

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, **kwargs) -> LLMResponse:
        req: dict[str, Any] = {
            "model": kwargs.get("model", "gpt-4o"),
            "messages": messages,
            "max_tokens": kwargs.get("max_tokens", 4096),
            "temperature": kwargs.get("temperature", 0.0),
        }
        if tools:
            req["tools"] = tools
            req["tool_choice"] = kwargs.get("tool_choice", "auto")

        # Pass through any extra params (e.g. reasoning_split for MiniMax)
        for k, v in self._extra.items():
            req[k] = v

        response = await self._client.chat.completions.create(**req)
        choice = response.choices[0]
        msg = choice.message

        # Normalize tool calls
        tool_calls = []
        for tc in (msg.tool_calls or []):
            tool_calls.append(LLMToolCall(
                id=tc.id,
                name=tc.function.name,
                arguments=json.loads(tc.function.arguments),
            ))

        # Extract thinking/reasoning if present (MiniMax, DeepSeek)
        thinking = None
        if hasattr(msg, "reasoning_content") and msg.reasoning_content:
            thinking = msg.reasoning_content

        return LLMResponse(
            content=msg.content,
            tool_calls=tool_calls,
            thinking=thinking,
            finish_reason=choice.finish_reason or "stop",
            usage={
                "prompt_tokens": getattr(response.usage, "prompt_tokens", 0),
                "completion_tokens": getattr(response.usage, "completion_tokens", 0),
            } if response.usage else {},
        )

    async def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        **kwargs,
    ) -> AsyncGenerator[LLMStreamEvent, None]:
        req: dict[str, Any] = {
            "model": kwargs.get("model", "gpt-4o"),
            "messages": messages,
            "max_tokens": kwargs.get("max_tokens", 4096),
            "temperature": kwargs.get("temperature", 0.0),
            "stream": True,
        }
        if tools:
            req["tools"] = tools
            req["tool_choice"] = kwargs.get("tool_choice", "auto")

        for k, v in self._extra.items():
            req[k] = v

        stream = await self._client.chat.completions.create(**req)

        content_parts: list[str] = []
        thinking_parts: list[str] = []
        finish_reason = "stop"
        tool_call_chunks: dict[int, dict[str, Any]] = {}

        async for chunk in stream:
            if not chunk.choices:
                continue

            choice = chunk.choices[0]
            if choice.finish_reason:
                finish_reason = choice.finish_reason

            delta = choice.delta
            content_delta = getattr(delta, "content", None)
            if content_delta:
                content_parts.append(content_delta)
                yield LLMStreamEvent(type="content_delta", content_delta=content_delta)

            thinking_delta = getattr(delta, "reasoning_content", None)
            if thinking_delta:
                thinking_parts.append(thinking_delta)
                yield LLMStreamEvent(type="thinking_delta", thinking_delta=thinking_delta)

            for tc in (getattr(delta, "tool_calls", None) or []):
                index = getattr(tc, "index", 0) or 0
                slot = tool_call_chunks.setdefault(
                    index,
                    {"id": "", "name": "", "arguments": []},
                )
                if getattr(tc, "id", None):
                    slot["id"] = tc.id
                function = getattr(tc, "function", None)
                if function:
                    if getattr(function, "name", None):
                        slot["name"] = function.name
                    if getattr(function, "arguments", None):
                        slot["arguments"].append(function.arguments)

        tool_calls: list[LLMToolCall] = []
        for index in sorted(tool_call_chunks):
            slot = tool_call_chunks[index]
            raw_args = "".join(slot["arguments"]) or "{}"
            try:
                arguments = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid streamed tool arguments for {slot['name']}: {exc}"
                ) from exc
            tool_calls.append(
                LLMToolCall(
                    id=slot["id"] or f"tool_call_{index}",
                    name=slot["name"],
                    arguments=arguments,
                )
            )

        response = LLMResponse(
            content="".join(content_parts) or None,
            tool_calls=tool_calls,
            thinking="".join(thinking_parts) or None,
            finish_reason=finish_reason,
            usage={},
        )
        yield LLMStreamEvent(type="final_response", final_response=response)
