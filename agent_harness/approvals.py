# agent_harness/approvals.py
"""人工审批门禁（文章 §7.3）：需审批工具阻塞等待外部决策，超时默认拒绝（fail-closed）。

为什么 fail-closed：审批通道不可用/超时时若放行，等于把删除类操作交给模型默认通过；
生产语义必须是「未获批准 = 不执行」，与文章「自主决策不等于不受约束执行」一致。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from agent_harness.messages import ToolCall
from agent_harness.tools import ToolContext, ToolSpec

logger = logging.getLogger("agent_harness.approvals")

Notifier = Callable[[dict[str, Any]], Awaitable[None]]


class ApprovalManagerGate:
    """实现 ApprovalGate 协议：pending 以 call_id 索引，HTTP 层通过 decide() 回填。"""

    def __init__(self, timeout_seconds: float = 120.0):
        self._timeout = timeout_seconds
        self._pending: dict[str, dict[str, Any]] = {}
        self._notifier: Notifier | None = None

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def pending(self) -> list[dict[str, Any]]:
        return [
            {
                "call_id": item["call_id"],
                "tool": item["tool"],
                "arguments": item["arguments"],
                "session_id": item["session_id"],
                "user_id": item["user_id"],
                "requested_at": item["requested_at"],
            }
            for item in self._pending.values()
        ]

    async def _notify(self, payload: dict[str, Any]) -> None:
        if self._notifier is not None:
            try:
                await self._notifier(payload)
            except Exception:
                logger.exception("approval notifier failed call_id=%s", payload.get("call_id"))

    async def approve(self, call: ToolCall, spec: ToolSpec, context: ToolContext) -> bool:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        self._pending[call.call_id] = {
            "call_id": call.call_id,
            "tool": spec.name,
            "arguments": dict(call.arguments),
            "session_id": context.session_id,
            "user_id": context.user_id,
            "requested_at": time.time(),
            "future": future,
            "loop": loop,
            "context": context,
        }
        await self._notify({
            "type": "approval_requested",
            "call_id": call.call_id,
            "tool": spec.name,
            "arguments": dict(call.arguments),
            "session_id": context.session_id,
            "user_id": context.user_id,
        })
        try:
            approved = await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError:
            logger.warning("approval timeout call_id=%s tool=%s -> deny (fail-closed)", call.call_id, spec.name)
            approved = False
            await self._notify({"type": "approval_decided", "call_id": call.call_id, "approved": False,
                                "reason": "timeout", "session_id": context.session_id})
        finally:
            self._pending.pop(call.call_id, None)
        return approved

    def decide(self, call_id: str, approved: bool, reason: str = "") -> bool:
        """外部决策入口（HTTP 层调用）；线程安全：经 call_soon_threadsafe 回到等待循环设值。

        审批审计通知由 decide_with_notify 在放行前完成；直接调用本方法时
        调用方（server）负责补审计。返回是否命中待审批项。
        """
        item = self._pending.get(call_id)
        if item is None:
            return False
        future: asyncio.Future[bool] = item["future"]
        loop: asyncio.AbstractEventLoop = item.get("loop") or asyncio.get_event_loop()

        def _resolve() -> None:
            if not future.done():
                future.set_result(approved)

        if loop.is_running():
            loop.call_soon_threadsafe(_resolve)
        else:
            _resolve()
        return True

    async def decide_with_notify(self, call_id: str, approved: bool, reason: str = "") -> bool:
        item = self._pending.get(call_id)
        if item is None:
            return False
        # 先通知（审计/事件落盘）再放行，避免执行先于审计留痕
        await self._notify({
            "type": "approval_decided",
            "call_id": call_id,
            "approved": approved,
            "reason": reason,
            "session_id": item["session_id"],
            "user_id": item["user_id"],
        })
        return self.decide(call_id, approved, reason)

def sign_webhook_payload(body: bytes, secret: str) -> str:
    """HMAC-SHA256 签名头值（E5）：接收方以共享密钥验签防伪造。"""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class WebhookNotifier:
    """审批事件外发（企业微信/钉钉等机器人）：POST + HMAC 签名 + 指数退避重试。

    失败仅记日志、绝不阻塞审批——外发不可用时审批仍 fail-closed。
    """

    def __init__(self, url: str, secret: str = "", max_retries: int = 2, timeout_seconds: float = 5.0):
        self._url = url
        self._secret = secret
        self._max_retries = max(0, max_retries)
        self._timeout = timeout_seconds

    async def notify(self, payload: dict[str, Any]) -> bool:
        import httpx

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["X-Harness-Signature"] = sign_webhook_payload(body, self._secret)
        for attempt in range(self._max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(self._url, content=body, headers=headers)
                if resp.status_code < 400:
                    return True
                logger.warning("webhook non-2xx status=%s attempt=%s", resp.status_code, attempt)
            except Exception:
                logger.exception("webhook notify failed attempt=%s url=%s", attempt, self._url)
            if attempt < self._max_retries:
                await asyncio.sleep(min(2.0 ** attempt, 4.0) * 0.2)
        return False
