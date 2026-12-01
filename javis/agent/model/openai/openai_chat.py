from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

from ..model import Model
from ..proto import (
    BlockEnd,
    BlockStart,
    BlockType,
    ContentBlock,
    FinishChunk,
    FinishReason,
    LlmFailure,
    ReasoningBlock,
    ReasoningDelta,
    StreamChunk,
    TextBlock,
    TextDelta,
    TokenUsage,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultBlock,
    UsageChunk,
)
from ..request import Message, ModelRequest
from ..response import ModelResponse
from ..transport import ServerSentEvent


def _mask_key(key: str | None) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _finish_reason(raw_reason: str) -> FinishReason:
    if raw_reason == "length":
        return FinishReason(kind="max_tokens")
    if raw_reason == "tool_calls":
        return FinishReason(kind="tool_calls")
    return FinishReason(kind="stop")


def _token_usage(usage: dict[str, Any]) -> TokenUsage:
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    prompt_details = usage.get("prompt_tokens_details") or {}
    cached_tokens = int(prompt_details.get("cached_tokens") or 0)
    completion_details = usage.get("completion_tokens_details") or {}
    reasoning_tokens = completion_details.get("reasoning_tokens")
    return TokenUsage(
        input_tokens=max(prompt_tokens - cached_tokens, 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
        cache_read_tokens=cached_tokens or None,
        reasoning_tokens=int(reasoning_tokens) if reasoning_tokens is not None else None,
    )


class _OpenAIStreamTranslator:
    """Translate one OpenAI completion stream into the local wire protocol."""

    def __init__(self) -> None:
        self._next_block_index = 0
        self._active_kind: str | None = None
        self._active_index: int | None = None
        self._active_text: list[str] = []
        self._tool_blocks: dict[int, int] = {}
        self._tool_calls: dict[int, dict[str, str]] = {}
        self._choice_finished = False
        self._finalized = False
        self._pending_finish: FinishChunk | None = None

    def translate(self, event: ServerSentEvent) -> list[StreamChunk]:
        if not event.data or event.data == "[DONE]":
            return []

        payload = json.loads(event.data)
        chunks: list[StreamChunk] = []
        choices = payload.get("choices") or []
        if choices and not self._choice_finished:
            chunks.extend(self._translate_choice(choices[0]))

        usage = payload.get("usage")
        if usage:
            chunks.append(UsageChunk(usage=_token_usage(usage)))
        return chunks

    def finish(self) -> list[StreamChunk]:
        if self._finalized:
            return []
        self._finalized = True
        chunks = self._close_active()
        chunks.extend(self._flush_tool_blocks())
        chunks.append(
            self._pending_finish
            or FinishChunk(reason=FinishReason(kind="stop"))
        )
        return chunks

    def fail(self, error: Exception) -> FinishChunk:
        self._finalized = True
        status_code = getattr(error, "status_code", None)
        failure_kind = "provider" if isinstance(status_code, int) else "transport"
        return FinishChunk(
            reason=FinishReason(
                kind="error",
                failure=LlmFailure(
                    kind=failure_kind,
                    message=str(error),
                    status_code=status_code if isinstance(status_code, int) else None,
                    provider="openai",
                    retryable=False,
                ),
            ),
            raw_reason=type(error).__name__,
        )

    def _translate_choice(self, choice: dict[str, Any]) -> list[StreamChunk]:
        delta = choice.get("delta") or {}
        chunks: list[StreamChunk] = []

        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if reasoning:
            chunks.extend(self._start_text_block("reasoning"))
            self._active_text.append(str(reasoning))
            chunks.append(ReasoningDelta(index=self._active_index or 0, text=str(reasoning)))

        content = delta.get("content")
        if content:
            chunks.extend(self._start_text_block("text"))
            self._active_text.append(str(content))
            chunks.append(TextDelta(index=self._active_index or 0, text=str(content)))

        for tool_call in delta.get("tool_calls") or []:
            chunks.extend(self._translate_tool_call(tool_call, choice))

        raw_reason = choice.get("finish_reason")
        if raw_reason:
            self._choice_finished = True
            chunks.extend(self._close_active())
            chunks.extend(self._flush_tool_blocks())
            self._pending_finish = FinishChunk(
                reason=_finish_reason(str(raw_reason)),
                raw_reason=str(raw_reason),
            )

        return chunks

    def _start_text_block(self, kind: BlockType) -> list[StreamChunk]:
        if self._active_kind == kind:
            return []

        chunks = self._close_active()
        chunks.extend(self._flush_tool_blocks())
        index = self._allocate_block_index()
        self._active_kind = kind
        self._active_index = index
        self._active_text = []
        chunks.append(BlockStart(index=index, block_type=kind))
        return chunks

    def _close_active(self) -> list[StreamChunk]:
        if self._active_kind is None or self._active_index is None:
            return []

        text = "".join(self._active_text)
        if self._active_kind == "reasoning":
            block = ReasoningBlock(text=text)
        else:
            block = TextBlock(text=text)
        index = self._active_index
        self._active_kind = None
        self._active_index = None
        self._active_text = []
        return [BlockEnd(index=index, block=block)]

    def _translate_tool_call(
        self,
        tool_call: dict[str, Any],
        choice: dict[str, Any],
    ) -> list[StreamChunk]:
        raw_provider_index = tool_call.get("index")
        provider_index = int(
            raw_provider_index
            if raw_provider_index is not None
            else choice.get("index") or 0
        )
        function = tool_call.get("function") or {}
        chunks: list[StreamChunk] = []

        if provider_index not in self._tool_blocks:
            chunks.extend(self._close_active())
            index = self._allocate_block_index()
            self._tool_blocks[provider_index] = index
            self._tool_calls[provider_index] = {
                "id": "",
                "name": "",
                "arguments": "",
            }
            chunks.append(BlockStart(index=index, block_type="tool-call"))

        index = self._tool_blocks[provider_index]
        call = self._tool_calls[provider_index]
        call["id"] = str(tool_call.get("id") or call["id"])
        call["name"] = str(function.get("name") or call["name"])
        arguments_delta = str(function.get("arguments") or "")
        call["arguments"] += arguments_delta
        chunks.append(
            ToolCallDelta(
                index=index,
                id=str(tool_call.get("id") or ""),
                name=function.get("name"),
                arguments_delta=arguments_delta,
            )
        )
        return chunks

    def _flush_tool_blocks(self) -> list[StreamChunk]:
        chunks: list[StreamChunk] = []
        for provider_index in sorted(self._tool_blocks):
            call = self._tool_calls[provider_index]
            chunks.append(
                BlockEnd(
                    index=self._tool_blocks[provider_index],
                    block=ToolCallBlock(
                        id=call["id"],
                        name=call["name"],
                        arguments=call["arguments"],
                    ),
                )
            )
        self._tool_blocks.clear()
        self._tool_calls.clear()
        return chunks

    def _allocate_block_index(self) -> int:
        index = self._next_block_index
        self._next_block_index += 1
        return index


class OpenAIChat(Model):
    provider = "openai"

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        base_url: str = "https://api.openai.com/v1",
        timeout: int = 3,
        max_retries: int = 3,
        headers: dict[str, str] | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(model, api_key, base_url, timeout, max_retries, headers, extra_body)

    def info(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "api_key": _mask_key(self.api_key),
            "base_url": self.base_url,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "headers": self.headers,
            "extra_body": self.extra_body,
        }

    def _url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self.headers:
            headers.update(self.headers)
        return headers

    def _resolve_instruction_role(self) -> str:
        if self.provider == "openai" and self._is_o1_or_newer(self.model):
            return "developer"
        return "system"

    def _is_o1_or_newer(self, model: str) -> bool:
        model = (model or "").lower()
        return model.startswith(("o1", "o3", "o4"))

    def _format_message(self, message: Message) -> list[dict[str, Any]]:
        role = self._resolve_instruction_role() if message.role == "system" else message.role
        if message.role == "tool":
            results = [block for block in message.content if isinstance(block, ToolResultBlock)]
            if results:
                return [
                    {
                        "role": "tool",
                        "tool_call_id": result.tool_call_id,
                        "content": result.content,
                    }
                    for result in results
                ]
            return [{"role": role, "content": message.text}]

        entry: dict[str, Any] = {"role": role, "content": message.text}
        calls = [block for block in message.content if isinstance(block, ToolCallBlock)]
        if calls:
            entry["content"] = message.text or None
            entry["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.arguments,
                    },
                }
                for call in calls
            ]
        return [entry]

    def _request_messages(self, request: ModelRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append(
                {
                    "role": self._resolve_instruction_role(),
                    "content": request.system,
                }
            )
        for message in request.messages:
            messages.extend(self._format_message(message))
        return messages

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._request_messages(request),
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.max_tokens is not None:
            body["max_tokens"] = request.max_tokens
        if request.tools:
            body["tools"] = request.tools
        if request.stop is not None:
            body["stop"] = request.stop
        if request.response_format is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.response_format.name,
                    "schema": request.response_format.json_schema,
                    "strict": True,
                },
            }

        body.update(self.extra_body)
        body.update(request.extra)
        return body

    def invoke(self, request: ModelRequest) -> ModelResponse:
        return self._collect_response(self.invoke_stream(request))

    async def ainvoke(self, request: ModelRequest) -> ModelResponse:
        blocks: list[ContentBlock] = []
        finish_reason: FinishReason | None = None
        async for chunk in self.ainvoke_stream(request):
            if isinstance(chunk, BlockEnd) and chunk.block is not None:
                blocks.append(chunk.block)
            elif isinstance(chunk, FinishChunk):
                finish_reason = chunk.reason
        return ModelResponse(
            blocks=blocks,
            finish_reason=finish_reason or FinishReason(kind="stop"),
        )

    def invoke_stream(self, request: ModelRequest) -> Iterator[StreamChunk]:
        translator = _OpenAIStreamTranslator()
        try:
            for sse in self._transport.stream(
                self._url(),
                self._headers(),
                self._body(request),
            ):
                yield from translator.translate(sse)
        except Exception as error:  # noqa: BLE001 - transport failures become protocol chunks
            yield translator.fail(error)
            return
        yield from translator.finish()

    async def ainvoke_stream(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        translator = _OpenAIStreamTranslator()
        try:
            async for sse in self._transport.astream(
                self._url(),
                self._headers(),
                self._body(request),
            ):
                for chunk in translator.translate(sse):
                    yield chunk
        except Exception as error:  # noqa: BLE001 - transport failures become protocol chunks
            yield translator.fail(error)
            return
        for chunk in translator.finish():
            yield chunk

    @staticmethod
    def _collect_response(chunks: Iterator[StreamChunk]) -> ModelResponse:
        blocks: list[ContentBlock] = []
        finish_reason: FinishReason | None = None
        for chunk in chunks:
            if isinstance(chunk, BlockEnd) and chunk.block is not None:
                blocks.append(chunk.block)
            elif isinstance(chunk, FinishChunk):
                finish_reason = chunk.reason
        return ModelResponse(
            blocks=blocks,
            finish_reason=finish_reason or FinishReason(kind="stop"),
        )
