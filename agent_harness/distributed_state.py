# agent_harness/distributed_state.py
"""进程外共享状态三件套（v0.4.0）：工具审计存储 / SSE 事件总线 / Turn 取消信号。

为什么单独立模块：三项都是「事件型/信号型跨副本状态」，与会话存储（storage.py）
同属状态层却语义迥异——审计是 append-only 日志（List），SSE 是瞬时广播（Pub/Sub），
取消是带归属校验的一次性信号（键 + 广播）。收敛为一个深模块，tools/runtime/server
只依赖窄接口；未配置 Redis 时三件套不构造，单机路径零变化。

机制与 v0.3.0 审批分布式同源：低延迟 Pub/Sub + 键轮询兜底。Pub/Sub 可能丢消息
（订阅未就绪），故取消信号同时落键、由运行副本轮询，_audit 则以 List 落盘可回读。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

logger = logging.getLogger("agent_harness.distributed_state")

DEFAULT_AUDIT_MAX_RECORDS = 1000
DEFAULT_CANCEL_TTL_SECONDS = 300
CANCEL_POLL_INTERVAL_SECONDS = 0.1
CANCEL_CHANNEL_SUFFIX = "cancel-events"
SESSION_EVENTS_CHANNEL_PREFIX = "session-events"


class RedisAuditStore:
    """工具审计共享存储：List 存储，RPUSH + LTRIM 封顶，LRANGE 读最近 N 条。

    顺序语义与旧进程内 `records[-n:]` 一致（写入顺序、旧→新）。
    """

    def __init__(self, client: Any, prefix: str = "agent-harness", max_records: int = DEFAULT_AUDIT_MAX_RECORDS):
        self._client = client
        self._prefix = prefix.rstrip(":")
        self._max_records = max(1, int(max_records))

    @property
    def key(self) -> str:
        return f"{self._prefix}:audit:records"

    @property
    def max_records(self) -> int:
        return self._max_records

    async def append(self, record: dict[str, Any]) -> None:
        """落一条审计。失败由调用方决定（AuditStep 记日志不改变业务结果）。"""
        await self._client.rpush(self.key, json.dumps(record, ensure_ascii=False))
        await self._client.ltrim(self.key, -self._max_records, -1)

    async def read_recent(self, limit: int) -> list[dict[str, Any]]:
        """读取最近 `limit` 条（写入顺序，旧→新）；坏行跳过记 warning。"""
        n = max(1, int(limit))
        raw_items = await self._client.lrange(self.key, -n, -1)
        records: list[dict[str, Any]] = []
        for raw in raw_items or []:
            try:
                records.append(json.loads(raw))
            except (TypeError, ValueError):
                logger.warning("redis audit 含损坏记录，已跳过")
        return records


class RedisEventBus:
    """会话事件总线：Pub/Sub 频道 `{prefix}:session-events:{session_id}`。

    只做瞬时转发不做重放——会话事件日志已由 SessionStore 落盘，断线恢复走日志回放。
    """

    def __init__(self, client: Any, prefix: str = "agent-harness"):
        self._client = client
        self._prefix = prefix.rstrip(":")

    def channel(self, session_id: str) -> str:
        return f"{self._prefix}:{SESSION_EVENTS_CHANNEL_PREFIX}:{session_id}"

    async def publish(self, session_id: str, payload: dict[str, Any]) -> None:
        await self._client.publish(self.channel(session_id), json.dumps(payload, ensure_ascii=False))

    def open_subscription(self, session_id: str) -> SessionSubscription:
        """打开一个可限时等待的订阅（供 SSE 端点心跳场景使用，超时不杀监听）。"""
        return SessionSubscription(self._client, self._prefix, session_id)

    async def subscribe(self, session_id: str) -> AsyncIterator[dict[str, Any]]:
        """订阅会话频道并逐条 yield 事件 dict；坏 JSON 跳过。调用方 break 后须 aclose 收口。"""
        subscription = self.open_subscription(session_id)
        await subscription.start()
        try:
            while True:
                yield await subscription.next_event()
        finally:
            await subscription.aclose()


class SessionSubscription:
    """一次 Redis 频道订阅：后台泵任务写入队列，消费者限时取件（超时仅心跳不断订）。

    直接对 async generator 的 __anext__ 做 wait_for 并取消，会把生成器打死；
    故 SSE 端点必须用本类（队列解耦），简单消费才用 RedisEventBus.subscribe()。
    """

    def __init__(self, client: Any, prefix: str, session_id: str):
        self._client = client
        self._prefix = prefix.rstrip(":")
        self.session_id = session_id
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._pubsub: Any = None
        self._pump_task: asyncio.Task[Any] | None = None

    @property
    def channel(self) -> str:
        return f"{self._prefix}:{SESSION_EVENTS_CHANNEL_PREFIX}:{self.session_id}"

    async def start(self) -> SessionSubscription:
        self._pubsub = self._client.pubsub(ignore_subscribe_messages=True)
        await self._pubsub.subscribe(self.channel)
        self._pump_task = asyncio.create_task(self._pump(), name=f"eventbus-pump-{self.session_id}")
        return self

    async def _pump(self) -> None:
        async for message in self._pubsub.listen():
            if not message or message.get("type") != "message":
                continue
            try:
                payload = json.loads(message.get("data") or "{}")
            except (TypeError, ValueError):
                logger.warning("redis event bus 含坏消息，已跳过")
                continue
            if isinstance(payload, dict):
                await self._queue.put(payload)

    async def next_event(self, timeout: float | None = None) -> dict[str, Any]:
        """取下一条；timeout 非空时超时抛 TimeoutError（订阅不受影响）。"""
        if timeout is None:
            return await self._queue.get()
        return await asyncio.wait_for(self._queue.get(), timeout=timeout)

    async def aclose(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("redis event bus pump failed session=%s", self.session_id)
            self._pump_task = None
        if self._pubsub is not None:
            try:
                await self._pubsub.unsubscribe(self.channel)
                await self._pubsub.aclose()
            except Exception:
                logger.exception("redis event bus unsubscribe failed session=%s", self.session_id)
            self._pubsub = None


class RedisCancelSignal:
    """Turn 取消信号：取消键 `{prefix}:cancel:{session_id}`（TTL 回收）+ Pub/Sub 广播。

    键值带 run_id 归属：watcher 只认领本轮信号，收尾清理只删本轮键，
    避免陈旧信号误杀下一 Turn、也避免清掉并发新信号。TTL 到期自动回收。
    """

    def __init__(
        self,
        client: Any,
        prefix: str = "agent-harness",
        ttl_seconds: int = DEFAULT_CANCEL_TTL_SECONDS,
        poll_interval_seconds: float = CANCEL_POLL_INTERVAL_SECONDS,
    ):
        self._client = client
        self._prefix = prefix.rstrip(":")
        self._ttl = max(1, int(ttl_seconds))
        self._poll = poll_interval_seconds

    def key(self, session_id: str) -> str:
        return f"{self._prefix}:cancel:{session_id}"

    @property
    def channel(self) -> str:
        return f"{self._prefix}:{CANCEL_CHANNEL_SUFFIX}"

    def _running_key(self, session_id: str) -> str:
        return f"{self._prefix}:running:{session_id}"

    async def register_running(self, session_id: str, run_id: str) -> None:
        """登记运行中 Turn（供任一副本的 cancel 判断是否命中，避免空写信号误杀后续 Turn）。"""
        await self._client.set(self._running_key(session_id), run_id, ex=self._ttl)

    async def refresh_running(self, session_id: str, run_id: str) -> None:
        """长 Turn 时延长运行登记 TTL（仅当仍归本轮）。"""
        if await self._client.get(self._running_key(session_id)) == run_id:
            await self._client.expire(self._running_key(session_id), self._ttl)

    async def unregister_running(self, session_id: str, run_id: str) -> None:
        if await self._client.get(self._running_key(session_id)) == run_id:
            await self._client.delete(self._running_key(session_id))

    async def running_run_id(self, session_id: str) -> str | None:
        value = await self._client.get(self._running_key(session_id))
        return str(value) if value else None

    @staticmethod
    def _parse_signal(stored: str) -> tuple[str, float]:
        """信号值格式 `<run_id>|<requested_at_epoch>`；无归属信号 run_id 为空。"""
        if "|" in stored:
            run_id, _, ts = stored.partition("|")
            try:
                return run_id, float(ts)
            except ValueError:
                return run_id, 0.0
        return stored, 0.0

    async def request_cancel(self, session_id: str, run_id: str = "") -> None:
        """先落键（轮询兜底的事实源）再广播（低延迟唤醒）。值带时间戳防陈旧信号误杀。"""
        requested_at = __import__("time").time()
        await self._client.set(self.key(session_id), f"{run_id}|{requested_at}", ex=self._ttl)
        await self._client.publish(
            self.channel,
            json.dumps({"session_id": session_id, "run_id": run_id, "requested_at": requested_at}, ensure_ascii=False),
        )

    async def is_cancelled(self, session_id: str, run_id: str, not_before: float = 0.0) -> bool:
        """本轮是否被取消：信号归属本轮（或无归属）且时间戳不早于本轮开始（防陈旧信号）。"""
        value = await self._client.get(self.key(session_id))
        if value is None:
            return False
        stored_run, requested_at = self._parse_signal(str(value))
        if requested_at < not_before:
            return False
        return stored_run == run_id or stored_run in ("", "1") or not run_id

    async def clear(self, session_id: str, run_id: str, not_before: float = 0.0) -> None:
        """仅当键仍归本轮（或无归属且不早于本轮开始）时删除（不误删并发新信号）。"""
        value = await self._client.get(self.key(session_id))
        if value is None:
            return
        stored_run, requested_at = self._parse_signal(str(value))
        if requested_at >= not_before and (stored_run == run_id or stored_run in ("", "1")):
            await self._client.delete(self.key(session_id))

    async def watch(
        self, session_id: str, run_id: str, on_cancel: Callable[[], None], not_before: float = 0.0
    ) -> None:
        """等待取消：轮询键兜底 + 订阅频道低延迟唤醒；命中即调用 on_cancel 并返回。

        供 runtime 的 watcher 任务使用；任务被取消（Turn 收尾）时干净退出。
        """
        pubsub = self._client.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(self.channel)
        try:
            while True:
                if await self.is_cancelled(session_id, run_id, not_before):
                    on_cancel()
                    return
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=self._poll)
                if message and message.get("type") == "message":
                    try:
                        payload = json.loads(message.get("data") or "{}")
                    except (TypeError, ValueError):
                        payload = {}
                    if str(payload.get("session_id") or "") == session_id and (
                        float(payload.get("requested_at") or 0.0) >= not_before
                    ) and (
                        not payload.get("run_id") or payload.get("run_id") == run_id or not run_id
                    ):
                        on_cancel()
                        return
        finally:
            try:
                await pubsub.unsubscribe(self.channel)
                await pubsub.aclose()
            except Exception:
                logger.exception("cancel watch unsubscribe failed session=%s", session_id)


async def wait_for_event(agen: AsyncIterator[dict[str, Any]], timeout: float) -> dict[str, Any]:
    """以超时取订阅下一条；超时抛 TimeoutError 供端点层发心跳（收口于此处避免重复样板）。

    subscribe() 内部以队列解耦，可安全 cancel anext、后续继续取（不丢监听）。
    """
    return await asyncio.wait_for(agen.__anext__(), timeout=timeout)
