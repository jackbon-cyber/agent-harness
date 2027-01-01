# agent_harness/storage.py
"""Redis 会话存储（U1，多副本）：与 JSONL 同接口的 Redis 实现。

为什么用 List + INCR seq + 分布式锁：
- List 天然有序，按 seq 回放与 events_to_messages 的快照基线语义完全兼容；
- 多副本并发 append 时用 SET NX 锁串行化「取 seq → 写事件」，避免乱序；
- 接口与 SessionStore 一致，上层（Runtime/Facade）无感替换。
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Protocol

logger = logging.getLogger("agent_harness.storage")

# 延迟导入 redis，避免未启用 Redis 时底座强依赖可选包。
try:  # pragma: no cover - 取决于部署 extras
    import redis.asyncio as aioredis
except ImportError:  # pragma: no cover
    aioredis = None  # type: ignore[assignment]


class SessionStoreProtocol(Protocol):
    """会话存储契约：JSONL 与 Redis 实现共用，Runtime 只依赖此协议。"""

    async def append(self, session_id: str, event: Any) -> Any:
        ...

    async def read_events(self, session_id: str) -> list[Any]:
        ...

    async def list_sessions(self) -> list[str]:
        ...


def create_redis_client(url: str):
    """构造 redis.asyncio 客户端；未安装 redis extra 时明确报错而非静默降级。"""
    if aioredis is None:
        raise RuntimeError("未安装 redis 可选依赖：pip install agent-harness[redis]")
    return aioredis.from_url(url, decode_responses=True)


class RedisSessionStore:
    """Redis 事件存储：{prefix}:session:{sid}:events (List) 按 seq 有序。"""

    def __init__(self, client: Any, prefix: str = "agent-harness"):
        self._client = client
        self._prefix = prefix.rstrip(":")

    @classmethod
    def from_url(cls, url: str, prefix: str = "agent-harness") -> RedisSessionStore:
        return cls(create_redis_client(url), prefix=prefix)

    def _events_key(self, session_id: str) -> str:
        return f"{self._prefix}:session:{session_id}:events"

    def _seq_key(self, session_id: str) -> str:
        return f"{self._prefix}:session:{session_id}:seq"

    def _lock_key(self, session_id: str) -> str:
        return f"{self._prefix}:session:{session_id}:lock"

    async def append(self, session_id: str, event: Any) -> Any:
        from agent_harness.session import Event

        token = uuid.uuid4().hex
        lock_key = self._lock_key(session_id)
        acquired = False
        for _ in range(50):
            if await self._client.set(lock_key, token, nx=True, px=2000):
                acquired = True
                break
            await asyncio.sleep(0.02)
        if not acquired:
            raise RuntimeError(f"获取会话锁超时: {session_id}")
        try:
            seq = int(await self._client.incr(self._seq_key(session_id)))
            payload = event.to_dict()
            payload["seq"] = seq
            await self._client.rpush(self._events_key(session_id), json.dumps(payload, ensure_ascii=False))
            return Event.from_dict(payload)
        finally:
            # 仅当自己持有锁时才释放（Lua 等价的简单持有者检查）
            current = await self._client.get(lock_key)
            if current == token:
                await self._client.delete(lock_key)

    async def read_events(self, session_id: str) -> list[Any]:
        from agent_harness.session import Event

        raw_items = await self._client.lrange(self._events_key(session_id), 0, -1)
        events: list[Any] = []
        for raw in raw_items or []:
            try:
                events.append(Event.from_dict(json.loads(raw)))
            except (ValueError, TypeError):
                logger.warning("redis session %s 含损坏事件，已跳过", session_id)
        return events

    async def list_sessions(self) -> list[str]:
        pattern = f"{self._prefix}:session:*:events"
        keys = await self._client.keys(pattern)
        suffix = ":events"
        found: set[str] = set()
        for key in keys or []:
            name = key.decode() if isinstance(key, bytes) else str(key)
            if name.endswith(suffix):
                found.add(name[len(f"{self._prefix}:session:"):-len(suffix)])
        return sorted(found)
