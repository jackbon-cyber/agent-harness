# agent_harness/model.py
"""第一层·模型交互层：LLM API / Streaming（文章 §二）。

设计要点（对应文章原话）：
- 网络分片 != SSE 事件边界，必须缓冲拼接后逐行解析；
- 只读支持中断（cancel_event），取消的是请求不是进程；
- 模型只返回决策（文本/工具调用请求），执行权在 Harness。
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol

from agent_harness.errors import ModelError
from agent_harness.messages import Message, ToolCall

logger = logging.getLogger("agent_harness.model")

CHAT_COMPLETIONS_PATH = "/chat/completions"


@dataclass
class ModelResponse:
    """一次模型响应的归一化结果。"""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""


class ModelClient(Protocol):
    """模型客户端协议：LLM 交互层唯一入口，接入方可替换为任意兼容端点。"""

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ModelResponse:
        ...

    async def stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        """流式输出文本增量（SSE 分片解析后逐片段产出）。"""
        ...


def _parse_tool_calls(raw_calls: list[dict[str, Any]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for raw in raw_calls or []:
        function = raw.get("function") or {}
        arguments = function.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                raise ModelError(f"模型返回的工具参数不是合法 JSON: {arguments!r}") from None
        calls.append(
            ToolCall(
                call_id=raw.get("id") or "",
                name=function.get("name") or "",
                arguments=arguments if isinstance(arguments, dict) else {},
            )
        )
    return calls


class OpenAICompatibleModel:
    """兼容 OpenAI Chat Completions 的模型客户端（千问/DeepSeek/本地 vLLM 等均可）。

    为什么用 httpx 而非厂商 SDK：底座要支持任意 OpenAI 兼容端点，
    避免接入方被单一 SDK 绑定；超时/重试/流式解析在本层统一治理。
    """

    def __init__(self, base_url: str, api_key: str, model: str, timeout_seconds: float = 60.0, max_retries: int = 2):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Authorization": f"Bearer {self._api_key}"}

    def _payload(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [m.to_openai() for m in messages],
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
        return payload

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ModelResponse:
        import httpx

        if cancel_event is not None and cancel_event.is_set():
            raise ModelError("请求已被取消")
        last_exc: Exception | None = None
        response = None
        for attempt in range(self._max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(
                        f"{self._base_url}{CHAT_COMPLETIONS_PATH}",
                        headers=self._headers(),
                        json=self._payload(messages, tools, stream=False),
                    )
                if response.status_code not in (429, 500, 502, 503, 504) or attempt >= self._max_retries:
                    break
                last_exc = ModelError(f"模型返回 HTTP {response.status_code}: {response.text[:300]}")
            except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as exc:
                last_exc = exc
                if attempt >= self._max_retries:
                    raise ModelError(f"模型请求失败（重试{self._max_retries}次后）: {exc}") from exc
            except httpx.HTTPError as exc:
                raise ModelError(f"模型请求失败: {exc}") from exc
            await asyncio.sleep(0.5 * (2 ** attempt))
        assert response is not None
        if response.status_code >= 400:
            raise ModelError(f"模型返回 HTTP {response.status_code}: {response.text[:300]}")
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise ModelError(f"模型响应缺少 choices: {str(data)[:300]}")
        message = choices[0].get("message") or {}
        return ModelResponse(
            text=message.get("content") or "",
            tool_calls=_parse_tool_calls(message.get("tool_calls") or []),
            usage=data.get("usage") or {},
            finish_reason=choices[0].get("finish_reason") or "",
        )

    async def stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        import httpx

        buffer = ""
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                async with client.stream(
                    "POST",
                    f"{self._base_url}{CHAT_COMPLETIONS_PATH}",
                    headers=self._headers(),
                    json=self._payload(messages, tools, stream=True),
                ) as response:
                    if response.status_code >= 400:
                        body = await response.aread()
                        raise ModelError(f"模型返回 HTTP {response.status_code}: {body[:300]!r}")
                    async for chunk in response.aiter_text():
                        if cancel_event is not None and cancel_event.is_set():
                            raise ModelError("请求已被取消")
                        buffer += chunk
                        # SSE 以换行分事件；网络分片可能在事件中间断开，必须缓冲到完整行再解析
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            payload = line[len("data:"):].strip()
                            if payload == "[DONE]":
                                return
                            text = _extract_stream_text(payload)
                            if text:
                                yield text
        except ModelError:
            raise
        except httpx.HTTPError as exc:
            raise ModelError(f"流式模型请求失败: {exc}") from exc


def _extract_stream_text(payload: str) -> str:
    try:
        data = json.loads(payload)
    except ValueError:
        logger.warning("忽略无法解析的 SSE 分片: %s", payload[:120])
        return ""
    choices = data.get("choices") or []
    if not choices:
        return ""
    delta = choices[0].get("delta") or {}
    return delta.get("content") or ""


class FakeModel:
    """可编程伪模型：单测与本地联调专用，禁止用于声称真实场景通过。

    脚本为回调列表：每轮 complete() 依次弹出一个脚本结果（文本或工具调用），
    脚本耗尽后返回空文本。stream() 将本轮文本逐字产出，验证缓冲拼接逻辑。
    """

    def __init__(self, script: list[ModelResponse] | None = None):
        self._script = list(script or [])
        self.calls: list[list[Message]] = []

    def push(self, response: ModelResponse) -> None:
        self._script.append(response)

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ModelResponse:
        if cancel_event is not None and cancel_event.is_set():
            raise ModelError("请求已被取消")
        self.calls.append(list(messages))
        if self._script:
            return self._script.pop(0)
        return ModelResponse(text="")

    async def stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        response = await self.complete(messages, tools, cancel_event)
        for ch in response.text:
            if cancel_event is not None and cancel_event.is_set():
                raise ModelError("请求已被取消")
            yield ch
