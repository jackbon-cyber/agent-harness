# agent_harness/auth.py
"""多用户鉴权（U2）：API Key 哈希存储 / 角色 / 配额 / 会话归属。

为什么哈希存储：配置文件或日志泄露时不直接暴露明文密钥；比较用
secrets.compare_digest 避免时序侧信道。静态 Bearer 作为 legacy 通道
保留（命中即 admin 主体），保证既有部署零改动可用。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_AUDITOR = "auditor"
ROLE_APPROVER = "approver"
ALL_ROLES = (ROLE_ADMIN, ROLE_USER, ROLE_AUDITOR, ROLE_APPROVER)
ANON_USER_ID = "anonymous"


def hash_api_key(api_key: str) -> str:
    """API Key 的 SHA-256 十六进制哈希（存储侧永不落明文）。"""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def verify_api_key(candidate: str, key_hash: str) -> bool:
    return secrets.compare_digest(hash_api_key(candidate), key_hash)


@dataclass(frozen=True)
class Principal:
    """一次请求的主体：谁在调、能做什么、配额多少（0=不限）。"""

    user_id: str
    roles: tuple[str, ...] = (ROLE_USER,)
    quota_per_minute: int = 0
    auth_mode: str = "apikey"

    def has_role(self, *roles: str) -> bool:
        return ROLE_ADMIN in self.roles or any(r in self.roles for r in roles)


@dataclass(frozen=True)
class ApiKeyRecord:
    key_hash: str
    user_id: str
    roles: tuple[str, ...] = (ROLE_USER,)
    quota_per_minute: int = 0


class AuthProvider(Protocol):
    """鉴权策略协议：接入方接 SSO/OIDC 时实现 authenticate 即可替换。"""

    mode: str

    def authenticate(self, presented: str) -> Principal | None:
        ...


class StaticTokenProvider:
    """legacy 静态 Bearer：命中即 admin（兼容既有部署）。"""

    mode = "static_token"

    def __init__(self, api_token: str):
        self._token = api_token

    def authenticate(self, presented: str) -> Principal | None:
        if self._token and presented and secrets.compare_digest(presented, self._token):
            return Principal(user_id="legacy-admin", roles=(ROLE_ADMIN,), auth_mode=self.mode)
        return None


class EnvApiKeyProvider:
    """多 API Key：从 JSON 配置（环境变量或文件）加载，记录只存哈希。

    配置格式：[{"key": "明文（仅加载时哈希）", "user_id": "alice",
    "roles": ["user"], "quota_per_minute": 60}] 或 key_hash 形式。
    """

    mode = "apikey"

    def __init__(self, records: list[ApiKeyRecord]):
        self._by_hash = {r.key_hash: r for r in records}

    @classmethod
    def from_json_text(cls, text: str) -> EnvApiKeyProvider:
        raw = json.loads(text)
        records: list[ApiKeyRecord] = []
        for item in raw:
            key_hash = item.get("key_hash") or (hash_api_key(item["key"]) if item.get("key") else "")
            if not key_hash:
                continue
            records.append(ApiKeyRecord(
                key_hash=key_hash,
                user_id=str(item.get("user_id") or "user"),
                roles=tuple(item.get("roles") or [ROLE_USER]),
                quota_per_minute=int(item.get("quota_per_minute") or 0),
            ))
        return cls(records)

    @classmethod
    def from_file(cls, path: Path) -> EnvApiKeyProvider:
        return cls.from_json_text(Path(path).read_text(encoding="utf-8"))

    def authenticate(self, presented: str) -> Principal | None:
        if not presented:
            return None
        record = self._by_hash.get(hash_api_key(presented))
        if record is None:
            return None
        return Principal(user_id=record.user_id, roles=record.roles,
                         quota_per_minute=record.quota_per_minute, auth_mode=self.mode)


class CompositeAuthProvider:
    """组合多个 Provider（API Key 优先、legacy 兜底），任一命中即通过。"""

    mode = "composite"

    def __init__(self, providers: list[AuthProvider]):
        self._providers = providers

    def authenticate(self, presented: str) -> Principal | None:
        for provider in self._providers:
            principal = provider.authenticate(presented)
            if principal is not None:
                return principal
        return None


def build_auth_provider(api_token: str, api_keys_json: str = "", api_keys_file: str = "") -> AuthProvider | None:
    """按配置装配鉴权：无任何凭证配置时返回 None（本地开发免鉴权）。"""
    providers: list[AuthProvider] = []
    if api_keys_file:
        providers.append(EnvApiKeyProvider.from_file(Path(api_keys_file)))
    elif api_keys_json:
        providers.append(EnvApiKeyProvider.from_json_text(api_keys_json))
    if api_token:
        providers.append(StaticTokenProvider(api_token))
    if not providers:
        return None
    if len(providers) == 1:
        return providers[0]
    return CompositeAuthProvider(providers)


class SlidingWindowLimiter:
    """滑窗限流器：按 key 计数（IP 或 user_id），窗口内超额返回 True。"""

    def __init__(self, limit_per_minute: int, window_seconds: float = 60.0):
        self._limit = max(1, limit_per_minute)
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def try_acquire(self, key: str) -> bool:
        now = time.time()
        hits = self._hits[key]
        while hits and now - hits[0] > self._window:
            hits.popleft()
        if len(hits) >= self._limit:
            return False
        hits.append(now)
        return True


class UserQuotaLimiter:
    """用户级配额：主体自带 quota 时优先于全局/IP 限额（0 表示用默认）。"""

    def __init__(self, default_per_minute: int):
        self._default = max(1, default_per_minute)
        self._limiters: dict[str, SlidingWindowLimiter] = {}

    def try_acquire(self, principal: Principal) -> bool:
        limit = principal.quota_per_minute or self._default
        limiter = self._limiters.get(principal.user_id)
        if limiter is None:
            limiter = SlidingWindowLimiter(limit)
            self._limiters[principal.user_id] = limiter
        return limiter.try_acquire(principal.user_id)


class RedisSlidingWindowLimiter:
    """分布式滑窗限流（v0.3.0）：共享计数落 Redis Sorted Set，任一副本判定全局窗口。

    为什么 Sorted Set 而不是 INCR 固定窗：固定窗在窗口边界可放行 2 倍流量；
    ZSET 按时间戳成员实现真滑窗语义，与进程内 SlidingWindowLimiter 等价替换。
    单次判定用 pipeline 一次往返（删过期→加成员→计数→设TTL），FakeRedis
    与真实 Redis 均支持；超限回滚刚加入的成员，保证计数不被拒绝请求污染。
    """

    def __init__(self, client: Any, prefix: str = "agent-harness", kind: str = "quota"):
        self._client = client
        self._prefix = prefix.rstrip(":")
        self._kind = kind

    def _key(self, key: str) -> str:
        return f"{self._prefix}:ratelimit:{self._kind}:{key}"

    async def try_acquire(self, key: str, limit: int, window_seconds: float = 60.0) -> bool:
        limit = max(1, int(limit))
        now = time.time()
        member = f"{now:.6f}:{uuid.uuid4().hex[:12]}"
        redis_key = self._key(key)
        pipe = self._client.pipeline(transaction=True)
        pipe.zremrangebyscore(redis_key, 0, now - window_seconds)
        pipe.zadd(redis_key, {member: now})
        pipe.zcard(redis_key)
        pipe.expire(redis_key, int(window_seconds) + 5)
        results = await pipe.execute()
        count = int(results[2])
        if count > limit:
            await self._client.zrem(redis_key, member)
            return False
        return True


class RedisUserQuotaLimiter:
    """分布式用户配额：主体自带 quota 时优先（0 表示用默认），计数跨副本共享。"""

    def __init__(self, client: Any, default_per_minute: int, prefix: str = "agent-harness"):
        self._default = max(1, default_per_minute)
        self._limiter = RedisSlidingWindowLimiter(client, prefix=prefix, kind="quota")

    async def try_acquire(self, principal: Principal) -> bool:
        limit = principal.quota_per_minute or self._default
        return await self._limiter.try_acquire(principal.user_id, limit)


class RedisSessionOwners:
    """分布式会话归属（v0.3.0）：owner 落 Redis String（SET NX 首登记胜出），跨副本一致。

    语义与进程内 SessionOwners 完全一致：未登记即放行（首访问者认领），
    非 admin 仅能访问自己登记的会话。键无 TTL：会话本身在 RedisSessionStore
    中同样常驻，归属键与其生命周期一致；清理会话时接入方可 DEL 同名键。
    """

    def __init__(self, client: Any, prefix: str = "agent-harness"):
        self._client = client
        self._prefix = prefix.rstrip(":")

    def _key(self, session_id: str) -> str:
        return f"{self._prefix}:session-owner:{session_id}"

    async def owner_of(self, session_id: str) -> str | None:
        owner = await self._client.get(self._key(session_id))
        return str(owner) if owner is not None else None

    async def register(self, session_id: str, principal: Principal) -> None:
        await self._client.set(self._key(session_id), principal.user_id, nx=True)

    async def can_access(self, session_id: str, principal: Principal) -> bool:
        if principal.has_role(ROLE_ADMIN):
            return True
        owner = await self.owner_of(session_id)
        return owner is None or owner == principal.user_id

    async def visible_sessions(self, session_ids: list[str], principal: Principal) -> list[str]:
        if principal.has_role(ROLE_ADMIN):
            return list(session_ids)
        if not session_ids:
            return []
        keys = [self._key(s) for s in session_ids]
        owners = await self._client.mget(keys)
        return [
            sid for sid, owner in zip(session_ids, owners, strict=False)
            if owner is None or str(owner) == principal.user_id
        ]


@dataclass
class SessionOwners:
    """会话归属注册表：首次访问登记主体，非 admin 跨用户访问被拒（403）。"""

    _owners: dict[str, str] = field(default_factory=dict)

    def owner_of(self, session_id: str) -> str | None:
        return self._owners.get(session_id)

    def register(self, session_id: str, principal: Principal) -> None:
        self._owners.setdefault(session_id, principal.user_id)

    def can_access(self, session_id: str, principal: Principal) -> bool:
        owner = self._owners.get(session_id)
        if owner is None or principal.has_role(ROLE_ADMIN):
            return True
        return owner == principal.user_id

    def visible_sessions(self, session_ids: list[str], principal: Principal) -> list[str]:
        if principal.has_role(ROLE_ADMIN):
            return list(session_ids)
        return [s for s in session_ids if self._owners.get(s) in (None, principal.user_id)]
