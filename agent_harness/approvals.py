"""人工审批门禁（文章 §7.3）：需审批工具阻塞等待外部决策，超时默认拒绝（fail-closed）。

为什么 fail-closed：审批通道不可用/超时时若放行，等于把删除类操作交给模型默认通过；
生产语义必须是「未获批准 = 不执行」，与文章「自主决策不等于不受约束执行」一致。

多副本（v0.3.0）：配置 Redis 客户端后，pending 元数据落 Redis Hash
（{prefix}:approval:{call_id}），任一副本决策先落审计通知、再写决策键
并向 {prefix}:approval-events 频道发布；持有 Future 的副本经 Pub/Sub
监听即时唤醒，并以 50ms 轮询决策键兜底（订阅未启动/消息丢失也不丢决策）。
本地无 Redis 时保持原进程内语义，兼容既有部署与单测。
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

DECISION_POLL_INTERVAL_SECONDS = 0.05
APPROVAL_KEY_TTL_GRACE_SECONDS = 60


class ApprovalManagerGate:
    """实现 ApprovalGate 协议：pending 以 call_id 索引，HTTP 层通过 decide() 回填。

    redis_client 非空时升级为分布式门禁：pending/决策经 Redis 跨副本共享，
    本地 Future 仅是等待句柄，决策事实以 Redis 决策键为准（TTL 自动回收）。
    """

    def __init__(
        self,
        timeout_seconds: float = 120.0,
        redis_client: Any = None,
        redis_prefix: str = "agent-harness",
    ):
        self._timeout = timeout_seconds
        self._pending: dict[str, dict[str, Any]] = {}
        self._notifier: Notifier | None = None
        self._redis = redis_client
        self._prefix = redis_prefix.rstrip(":")
        self._pubsub: Any = None
        self._listener_task: asyncio.Task[Any] | None = None

    @property
    def distributed(self) -> bool:
        return self._redis is not None

    def _pending_key(self, call_id: str) -> str:
        return f"{self._prefix}:approval:{call_id}"

    def _decision_key(self, call_id: str) -> str:
        return f"{self._prefix}:approval-decision:{call_id}"

    @property
    def _events_channel(self) -> str:
        return f"{self._prefix}:approval-events"

    def set_notifier(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def pending(self) -> list[dict[str, Any]]:
        """本地 pending（同步兼容接口）；分布式场景请用 pending_async 看全量。"""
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

    async def pending_async(self) -> list[dict[str, Any]]:
        """全量 pending：分布式时读 Redis Hash 键（任一副本可见全部待审批）。"""
        if self._redis is None:
            return self.pending()
        keys = await self._redis.keys(f"{self._prefix}:approval:*")
        items: list[dict[str, Any]] = []
        for key in sorted(str(k) for k in (keys or [])):
            raw = await self._redis.hgetall(key)
            if not raw:
                continue
            try:
                arguments = json.loads(raw.get("arguments") or "{}")
            except (TypeError, ValueError):
                arguments = {}
            items.append({
                "call_id": raw.get("call_id", ""),
                "tool": raw.get("tool", ""),
                "arguments": arguments,
                "session_id": raw.get("session_id", ""),
                "user_id": raw.get("user_id", ""),
                "requested_at": float(raw.get("requested_at") or 0.0),
            })
        return items

    async def _notify(self, payload: dict[str, Any]) -> None:
        if self._notifier is not None:
            try:
                await self._notifier(payload)
            except Exception:
                logger.exception("approval notifier failed call_id=%s", payload.get("call_id"))

    def _resolve_local(self, call_id: str, approved: bool) -> bool:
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

    async def start(self) -> None:
        """启动 Pub/Sub 监听（低延迟唤醒）；未启动时仍有轮询兜底，不影响决策正确性。"""
        if self._redis is None or self._listener_task is not None:
            return
        self._pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await self._pubsub.subscribe(self._events_channel)
        self._listener_task = asyncio.create_task(self._listen(), name="approval-pubsub-listener")

    async def stop(self) -> None:
        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except asyncio.CancelledError:
                pass
            self._listener_task = None
        if self._pubsub is not None:
            try:
                await self._pubsub.unsubscribe(self._events_channel)
                await self._pubsub.aclose()
            except Exception:
                logger.exception("approval pubsub close failed")
            self._pubsub = None

    async def _listen(self) -> None:
        while True:
            try:
                message = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("approval pubsub listen failed, retrying")
                await asyncio.sleep(0.5)
                continue
            if not message or message.get("type") != "message":
                continue
            try:
                payload = json.loads(message.get("data") or "{}")
            except (TypeError, ValueError):
                continue
            call_id = str(payload.get("call_id") or "")
            if call_id:
                self._resolve_local(call_id, bool(payload.get("approved")))

    async def _wait_distributed(self, call_id: str, future: asyncio.Future[bool]) -> bool:
        """等待本地 Future（Pub/Sub 唤醒）与 Redis 决策键轮询的先到者。"""
        deadline = asyncio.get_running_loop().time() + self._timeout
        while True:
            if future.done():
                return future.result()
            decision = await self._redis.get(self._decision_key(call_id))
            if decision is not None:
                approved = str(decision) == "1"
                self._resolve_local(call_id, approved)
                return approved
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"approval wait exceeded {self._timeout}s")
            await asyncio.sleep(DECISION_POLL_INTERVAL_SECONDS)

    async def approve(self, call: ToolCall, spec: ToolSpec, context: ToolContext) -> bool:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        requested_at = time.time()
        item = {
            "call_id": call.call_id,
            "tool": spec.name,
            "arguments": dict(call.arguments),
            "session_id": context.session_id,
            "user_id": context.user_id,
            "requested_at": requested_at,
            "future": future,
            "loop": loop,
            "context": context,
        }
        self._pending[call.call_id] = item
        if self._redis is not None and self._listener_task is None:
            await self.start()
        if self._redis is not None:
            ttl = int(self._timeout) + APPROVAL_KEY_TTL_GRACE_SECONDS
            await self._redis.hset(self._pending_key(call.call_id), mapping={
                "call_id": call.call_id,
                "tool": spec.name,
                "arguments": json.dumps(dict(call.arguments), ensure_ascii=False),
                "session_id": context.session_id,
                "user_id": context.user_id,
                "requested_at": str(requested_at),
            })
            await self._redis.expire(self._pending_key(call.call_id), ttl)
        await self._notify({
            "type": "approval_requested",
            "call_id": call.call_id,
            "tool": spec.name,
            "arguments": dict(call.arguments),
            "session_id": context.session_id,
            "user_id": context.user_id,
        })
        try:
            if self._redis is not None:
                approved = await self._wait_distributed(call.call_id, future)
            else:
                approved = await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError:
            logger.warning("approval timeout call_id=%s tool=%s -> deny (fail-closed)", call.call_id, spec.name)
            approved = False
            await self._notify({"type": "approval_decided", "call_id": call.call_id, "approved": False,
                                "reason": "timeout", "session_id": context.session_id})
        finally:
            self._pending.pop(call.call_id, None)
            if self._redis is not None:
                # 清理本副本残留的 pending 与决策键；TTL 另有兜底回收（清理失败不影响裁定）。
                try:
                    await self._redis.delete(self._pending_key(call.call_id), self._decision_key(call.call_id))
                except Exception:
                    logger.exception("approval redis cleanup failed call_id=%s", call.call_id)
        return approved

    def decide(self, call_id: str, approved: bool, reason: str = "") -> bool:
        """本地决策入口（HTTP 层在本副本命中时调用）；线程安全经 call_soon_threadsafe 回填。

        审批审计通知由 decide_with_notify 在放行前完成；直接调用本方法时
        调用方（server）负责补审计。返回是否命中待审批项。
        """
        return self._resolve_local(call_id, approved)

    async def decide_with_notify(self, call_id: str, approved: bool, reason: str = "") -> bool:
        if self._redis is not None:
            return await self._decide_distributed(call_id, approved, reason)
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

    async def _decide_distributed(self, call_id: str, approved: bool, reason: str = "") -> bool:
        """跨副本决策：以 DEL pending 键作单胜者认领，并发重复决策仅一次生效。

        顺序刻意为「先审计通知落盘 → 再写决策键/发 Pub/Sub」。这样任一副本的
        审计接口都能看到决策留痕，且执行必在留痕之后（与本地路径同语义）。
        """
        raw = await self._redis.hgetall(self._pending_key(call_id))
        if not raw:
            # 持有 Future 的本副本若 Hash 未写入（短暂竞态），回退本地裁定。
            item = self._pending.get(call_id)
            if item is None:
                return False
            await self._notify({
                "type": "approval_decided", "call_id": call_id, "approved": approved,
                "reason": reason, "session_id": item["session_id"], "user_id": item["user_id"],
            })
            return self.decide(call_id, approved, reason)
        claimed = await self._redis.delete(self._pending_key(call_id))
        if not claimed:
            return False
        await self._notify({
            "type": "approval_decided",
            "call_id": call_id,
            "approved": approved,
            "reason": reason,
            "session_id": raw.get("session_id", ""),
            "user_id": raw.get("user_id", ""),
        })
        ttl = int(self._timeout) + APPROVAL_KEY_TTL_GRACE_SECONDS
        await self._redis.set(self._decision_key(call_id), "1" if approved else "0", ex=ttl)
        await self._redis.publish(self._events_channel, json.dumps(
            {"call_id": call_id, "approved": approved, "reason": reason}, ensure_ascii=False))
        self._resolve_local(call_id, approved)
        return True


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
