# agent_harness/server.py
"""服务化入口（文章 §八 Protocol）：FastAPI 适配统一协议 + SSE 事件流。

生产基线（harden-production + close-production-gaps）：
- 鉴权：legacy 静态 Bearer 与多 API Key/角色/配额/会话归属并存（auth.py）；
- 存储：JSONL 默认，AGENT_REDIS_URL 非空启用 RedisSessionStore（同接口）；
- IP 限流 + 用户配额 + 请求体上限；结构化日志与 /metrics（直方图）；
- 审批门禁：决策先落盘再放行，超时 fail-closed，事件可 Webhook 外发（HMAC）；
- 原生 TLS：AGENT_TLS_CERT_FILE/KEY_FILE 齐备时 uvicorn 以 HTTPS 启动。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)

from agent_harness.approvals import ApprovalManagerGate, WebhookNotifier
from agent_harness.auth import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_AUDITOR,
    Principal,
    RedisSessionOwners,
    RedisSlidingWindowLimiter,
    RedisUserQuotaLimiter,
    SessionOwners,
    UserQuotaLimiter,
    build_auth_provider,
)
from agent_harness.builtin_tools import FileNoteStore, builtin_plugin
from agent_harness.config import Settings
from agent_harness.deepagents_adapter import available_backends
from agent_harness.distributed_state import (
    RedisAuditStore,
    RedisCancelSignal,
    RedisEventBus,
)
from agent_harness.errors import HarnessError
from agent_harness.model import FakeModel, OpenAICompatibleModel
from agent_harness.observability import configure_logging, setup_tracing
from agent_harness.protocol import (
    ApprovalDecision,
    CancelParams,
    JsonRpcRequest,
    PromptParams,
    PromptResult,
)
from agent_harness.retrieval import FileVectorIndex, InMemoryVectorIndex, rag_plugin
from agent_harness.runtime import HarnessFacade
from agent_harness.session import (
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    Event,
    SessionStore,
    new_id,
)
from agent_harness.storage import RedisSessionStore, create_redis_client
from agent_harness.tools import PluginContainer, ToolRegistry

logger = logging.getLogger("agent_harness.server")

def _find_frontend_path() -> Path:
    """定位前端入口：源码直跑、pip 安装（site-packages）、Docker（/app 或工作目录）三路径兼容。

    旧实现只按 __file__ 上溯一层：pip 安装后落到 site-packages，找不到仓库的
    frontend/，首页会误走回退文案（容器实测发现）。按候选顺序取首个存在者。
    """
    env_path = __import__("os").environ.get("AGENT_FRONTEND_PATH", "")
    candidates = [
        Path(env_path) if env_path else Path("/nonexistent-frontend"),
        Path("/app/frontend/index.html"),
        Path.cwd() / "frontend" / "index.html",
        Path(__file__).resolve().parent.parent / "frontend" / "index.html",
        Path(__file__).resolve().parent / "frontend" / "index.html",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[3]


FRONTEND_PATH = _find_frontend_path()
MAX_BODY_BYTES = 1_000_000
ANON_ADMIN = Principal(user_id="anonymous", roles=(ROLE_ADMIN,), auth_mode="none")


def build_registry(settings: Settings, approval_gate: Any = None, audit_store: Any = None) -> ToolRegistry:
    registry = ToolRegistry(
        default_timeout_seconds=settings.tool_timeout_seconds,
        approval_gate=approval_gate,
        audit_store=audit_store,
    )
    container = PluginContainer(registry)
    note_store = FileNoteStore(settings.notes_path) if settings.notes_path else None
    container.add(builtin_plugin(note_store=note_store))
    if settings.rag_enabled:
        index = FileVectorIndex(Path(settings.rag_data_path)) if settings.rag_data_path else InMemoryVectorIndex()
        container.add(rag_plugin(index))
    container.load_all()
    return registry


def _presented_token(authorization: str | None, token_query: str | None = None) -> str:
    if authorization and authorization.startswith("Bearer "):
        return authorization[len("Bearer "):]
    return token_query or ""


def build_app(
    settings: Settings | None = None,
    *,
    model: Any = None,
    store: Any = None,
    redis_client: Any = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)
    if settings.otel_enabled:
        setup_tracing(settings.otel_endpoint)
    # 共享 Redis 客户端：配置 AGENT_REDIS_URL 时会话/审批/限流/归属/审计/SSE/取消跨副本共享；
    # 测试可注入同一 fakeredis 客户端双开两 app 模拟多副本（不需要真实 Redis）。
    shared_redis = redis_client
    if shared_redis is None and settings.redis_url and store is None:
        shared_redis = create_redis_client(settings.redis_url)
    approval_gate = ApprovalManagerGate(
        timeout_seconds=settings.approval_timeout_seconds,
        redis_client=shared_redis,
        redis_prefix=settings.redis_prefix,
    )
    audit_store = (
        RedisAuditStore(shared_redis, prefix=settings.redis_prefix, max_records=settings.audit_max_records)
        if shared_redis is not None else None
    )
    registry = build_registry(settings, approval_gate=approval_gate, audit_store=audit_store)
    if store is None:
        if shared_redis is not None:
            store = RedisSessionStore(shared_redis, prefix=settings.redis_prefix)
        else:
            store = SessionStore(settings.data_dir)
    store_backend = "redis" if shared_redis is not None else "jsonl"

    if model is not None:
        facade_model = model
    elif settings.llm_enabled:
        facade_model = OpenAICompatibleModel(
            settings.llm_base_url, settings.llm_api_key, settings.llm_model,
            settings.llm_timeout_seconds, max_retries=settings.model_max_retries,
        )
    else:
        facade_model = FakeModel()
    facade = HarnessFacade(settings, registry, store=store, model=facade_model)
    metrics = facade.runtime.metrics
    # v0.4.0 进程外三件套：分布式时注入取消信号与事件总线；单机保持 None 走本地路径。
    event_bus = RedisEventBus(shared_redis, prefix=settings.redis_prefix) if shared_redis is not None else None
    if shared_redis is not None:
        facade.runtime.cancel_signal = RedisCancelSignal(shared_redis, prefix=settings.redis_prefix)

    auth_provider = build_auth_provider(settings.api_token, settings.api_keys_json, settings.api_keys_file)
    distributed = shared_redis is not None
    quota_limiter = (
        RedisUserQuotaLimiter(shared_redis, settings.rate_limit_per_minute, prefix=settings.redis_prefix)
        if distributed else UserQuotaLimiter(settings.rate_limit_per_minute)
    )
    ip_limiter = (
        RedisSlidingWindowLimiter(shared_redis, prefix=settings.redis_prefix, kind="ip")
        if distributed else None
    )
    owners = RedisSessionOwners(shared_redis, prefix=settings.redis_prefix) if distributed else SessionOwners()
    subscribers: dict[str, list[asyncio.Queue]] = {}
    rate_hits: dict[str, deque[float]] = defaultdict(deque)
    webhook = WebhookNotifier(settings.approval_webhook_url, settings.approval_webhook_secret) if settings.approval_webhook_url else None

    async def _sink(payload: dict[str, Any]) -> None:
        sid = str(payload.get("session_id") or "")
        for q in list(subscribers.get(sid, [])):
            await q.put(payload)
        if event_bus is not None and sid:
            try:
                await event_bus.publish(sid, payload)
            except Exception:
                logger.exception("redis event bus publish failed session=%s", sid)

    async def _approval_notifier(payload: dict[str, Any]) -> None:
        sid = str(payload.get("session_id") or "")
        etype = payload.get("type") or ""
        if sid and etype in (EVENT_APPROVAL_REQUESTED, EVENT_APPROVAL_DECIDED):
            await store.append(sid, Event(type=etype, data={
                "call_id": payload.get("call_id", ""), "tool": payload.get("tool", ""),
                "arguments": payload.get("arguments", {}), "approved": payload.get("approved"),
                "reason": payload.get("reason", ""), "user_id": payload.get("user_id", ""),
            }))
        metrics.inc(f"agent_harness_{etype}_total" if etype else "agent_harness_approval_events_total")
        await _sink(payload)
        if webhook is not None:
            asyncio.create_task(webhook.notify(payload))

    approval_gate.set_notifier(_approval_notifier)

    def authenticate(authorization: str | None, token_query: str | None = None) -> Principal:
        if auth_provider is None:
            return ANON_ADMIN
        principal = auth_provider.authenticate(_presented_token(authorization, token_query))
        if principal is None:
            raise HTTPException(status_code=401, detail="需要有效的 Bearer 令牌")
        return principal

    def require_auth(authorization: str | None, token_query: str | None = None) -> Principal:
        return authenticate(authorization, token_query)

    def require_role(principal: Principal, *roles: str) -> None:
        if not principal.has_role(*roles):
            raise HTTPException(status_code=403, detail=f"需要角色: {'/'.join(roles)}")

    async def enforce_quota(principal: Principal) -> None:
        if principal.quota_per_minute <= 0:
            return
        if distributed:
            acquired = await quota_limiter.try_acquire(principal)
        else:
            acquired = quota_limiter.try_acquire(principal)
        if not acquired:
            metrics.inc("agent_harness_http_quota_limited_total")
            raise HTTPException(status_code=429, detail="用户配额超限，请稍后再试")

    async def rate_limited(ip: str) -> bool:
        if distributed:
            return not await ip_limiter.try_acquire(ip, max(1, settings.rate_limit_per_minute))
        now = time.time()
        hits = rate_hits[ip]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= max(1, settings.rate_limit_per_minute):
            return True
        hits.append(now)
        return False

    async def owners_can_access(session_id: str, principal: Principal) -> bool:
        if distributed:
            return await owners.can_access(session_id, principal)
        return owners.can_access(session_id, principal)

    async def owners_register(session_id: str, principal: Principal) -> None:
        if distributed:
            await owners.register(session_id, principal)
        else:
            owners.register(session_id, principal)

    async def owners_visible(session_ids: list[str], principal: Principal) -> list[str]:
        if distributed:
            return await owners.visible_sessions(session_ids, principal)
        return owners.visible_sessions(session_ids, principal)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("agent-harness 启动 model=%s llm_enabled=%s tools=%s store=%s auth=%s distributed=%s",
                    settings.llm_model, settings.llm_enabled, registry.names(), store_backend,
                    auth_provider.mode if auth_provider else "none", distributed)
        if distributed:
            await approval_gate.start()
        try:
            yield
        finally:
            if distributed:
                await approval_gate.stop()

    app = FastAPI(title="Agent Harness", version="0.4.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.facade = facade
    app.state.registry = registry
    app.state.store = store
    app.state.store_backend = store_backend
    app.state.audit_store = audit_store
    app.state.event_bus = event_bus
    app.state.cancel_signal = facade.runtime.cancel_signal
    app.state.subscribers = subscribers
    app.state.approval_gate = approval_gate
    app.state.metrics = metrics
    app.state.auth_provider = auth_provider
    app.state.session_owners = owners

    class GuardrailMiddleware:
        """纯 ASGI 限流/体积守卫：不得用 BaseHTTPMiddleware。

        BaseHTTPMiddleware 会把流式响应缓冲至上游结束才下发第一帧，
        SSE(/v1/sessions/{id}/events) 在其下永不实时（v0.4.0 双 app 实测定位）；
        纯 ASGI 中间件逐帧透传 send，SSE 心跳与事件均可实时到达客户端。
        """

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") == "http" and str(scope.get("path", "")).startswith("/v1/"):
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in scope.get("headers") or []
                }
                length = headers.get("content-length")
                if length:
                    try:
                        too_big = int(length) > MAX_BODY_BYTES
                    except ValueError:
                        too_big = False
                    if too_big:
                        await JSONResponse({"detail": "请求体过大"}, status_code=413)(scope, receive, send)
                        return
                client = scope.get("client") or ["-"]
                ip = str(client[0])
                if await rate_limited(ip):
                    metrics.inc("agent_harness_http_rate_limited_total")
                    await JSONResponse({"detail": "请求过于频繁，请稍后再试"}, status_code=429)(scope, receive, send)
                    return
            await self._inner(scope, receive, send)

    app.add_middleware(GuardrailMiddleware)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "llm_enabled": settings.llm_enabled,
            "model": settings.llm_model if settings.llm_enabled else "fake-local",
            "tools": registry.names(),
            "backends": available_backends(),
            "auth_required": auth_provider is not None,
            "auth_mode": auth_provider.mode if auth_provider else "none",
            "store_backend": store_backend,
            "audit_backend": "redis" if audit_store is not None else "memory",
            "sse_backend": "redis" if event_bus is not None else "memory",
            "cancel_backend": "redis" if facade.runtime.cancel_signal is not None else "memory",
            "rag_enabled": settings.rag_enabled,
            "otel_enabled": settings.otel_enabled,
            "tls_enabled": settings.tls_enabled,
            "pending_approvals": len(await approval_gate.pending_async()),
        }

    @app.get("/v1/me")
    async def me(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        principal = authenticate(authorization)
        await enforce_quota(principal)
        return {"user_id": principal.user_id, "roles": list(principal.roles),
                "quota_per_minute": principal.quota_per_minute, "auth_mode": principal.auth_mode}

    @app.get("/metrics")
    async def prometheus_metrics(authorization: str | None = Header(default=None)) -> PlainTextResponse:
        principal = authenticate(authorization)
        require_role(principal, ROLE_AUDITOR)
        return PlainTextResponse(metrics.prometheus_text(), media_type="text/plain")

    @app.get("/v1/metrics")
    async def json_metrics(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        principal = authenticate(authorization)
        require_role(principal, ROLE_AUDITOR)
        await enforce_quota(principal)
        return metrics.snapshot()

    @app.get("/v1/audit")
    async def audit(authorization: str | None = Header(default=None), limit: int = 100) -> dict[str, Any]:
        principal = authenticate(authorization)
        require_role(principal, ROLE_AUDITOR)
        await enforce_quota(principal)
        capped = max(1, min(limit, 1000))
        if audit_store is not None:
            records = await audit_store.read_recent(capped)
        else:
            records = registry.audit.records[-capped:]
        return {"records": records, "total_returned": len(records), "backend": "redis" if audit_store is not None else "memory"}

    @app.get("/v1/approvals")
    async def list_approvals(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        principal = authenticate(authorization)
        await enforce_quota(principal)
        return {"pending": await approval_gate.pending_async()}

    @app.post("/v1/approvals/{call_id}/decide")
    async def decide_approval(call_id: str, body: ApprovalDecision, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        principal = authenticate(authorization)
        require_role(principal, ROLE_APPROVER)
        await enforce_quota(principal)
        ok = await approval_gate.decide_with_notify(call_id, body.approved, body.reason)
        if not ok:
            raise HTTPException(status_code=404, detail=f"无待审批项: {call_id}")
        return {"call_id": call_id, "approved": body.approved, "decided": True}

    @app.post("/v1/rpc")
    async def rpc(req: JsonRpcRequest, authorization: str | None = Header(default=None)) -> JSONResponse:
        principal = authenticate(authorization)
        await enforce_quota(principal)
        rid = req.id or new_id("req_")
        try:
            if req.method == "prompt":
                params = PromptParams(**req.params)
                if not await owners_can_access(params.session_id, principal):
                    return JSONResponse({"id": rid, "error": {"code": -32000, "message": "无权访问该会话"}}, status_code=403)
                if len(params.message) > settings.max_message_chars:
                    return JSONResponse({"id": rid, "error": {"code": -32600,
                        "message": f"消息过长: {len(params.message)} > {settings.max_message_chars}"}}, status_code=400)
                await owners_register(params.session_id, principal)
                q: asyncio.Queue = asyncio.Queue()
                subscribers.setdefault(params.session_id, []).append(q)
                try:
                    result = await facade.runtime.run_turn(
                        params.session_id, params.message,
                        system_prompt=params.system_prompt, user_id=principal.user_id or params.user_id,
                        on_event=_sink,
                    )
                finally:
                    lst = subscribers.get(params.session_id, [])
                    if q in lst:
                        lst.remove(q)
                return JSONResponse({"id": rid, "result": PromptResult(
                    run_id=result.run_id, session_id=result.session_id, text=result.text,
                    rounds=result.rounds, tool_calls_made=result.tool_calls_made,
                    compacted=result.compacted, cancelled=result.cancelled, error=result.error,
                    prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                    cost_ms=result.cost_ms,
                ).model_dump()})
            if req.method == "cancel":
                params = CancelParams(**req.params)
                if not await owners_can_access(params.session_id, principal):
                    return JSONResponse({"id": rid, "error": {"code": -32000, "message": "无权访问该会话"}}, status_code=403)
                ok = await facade.runtime.cancel_async(params.session_id)
                return JSONResponse({"id": rid, "result": {"cancelled": ok}})
            if req.method == "health":
                return JSONResponse({"id": rid, "result": await health()})
            return JSONResponse({"id": rid, "error": {"code": -32601, "message": f"未知方法: {req.method}"}}, status_code=400)
        except HTTPException:
            raise
        except HarnessError as exc:
            return JSONResponse({"id": rid, "error": {"code": -32000, "message": str(exc)}}, status_code=400)
        except Exception:
            logger.exception("rpc failed")
            return JSONResponse({"id": rid, "error": {"code": -32603, "message": "内部错误"}}, status_code=500)

    @app.get("/v1/sessions/{session_id}/events")
    async def session_events(session_id: str, request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
        principal = authenticate(authorization, request.query_params.get("token"))
        if not await owners_can_access(session_id, principal):
            raise HTTPException(status_code=403, detail="无权访问该会话")
        await enforce_quota(principal)

        async def gen():
            if event_bus is not None:
                subscription = event_bus.open_subscription(session_id)
                await subscription.start()
                try:
                    yield f"data: {json.dumps({'type': 'subscribed', 'session_id': session_id})}\n\n"
                    while not await request.is_disconnected():
                        try:
                            payload = await subscription.next_event(timeout=15)
                            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        except TimeoutError:
                            yield ": keep-alive\n\n"
                finally:
                    await subscription.aclose()
                return
            q: asyncio.Queue = asyncio.Queue()
            subscribers.setdefault(session_id, []).append(q)
            try:
                yield f"data: {json.dumps({'type': 'subscribed', 'session_id': session_id})}\n\n"
                while not await request.is_disconnected():
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                lst = subscribers.get(session_id, [])
                if q in lst:
                    lst.remove(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/v1/sessions")
    async def list_sessions(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        principal = authenticate(authorization)
        await enforce_quota(principal)
        return {"sessions": await owners_visible(await store.list_sessions(), principal)}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if FRONTEND_PATH.exists():
            return HTMLResponse(FRONTEND_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Agent Harness</h1><p>前端未构建，请查看 /health</p>")

    return app


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    kwargs: dict[str, Any] = {}
    if settings.tls_enabled:
        kwargs["ssl_certfile"] = settings.tls_cert_file
        kwargs["ssl_keyfile"] = settings.tls_key_file
    uvicorn.run(build_app(settings), host=settings.host, port=settings.port, **kwargs)


if __name__ == "__main__":
    main()
