# agent_harness/server.py
"""服务化入口（文章 §八 Protocol）：FastAPI 适配统一协议 + SSE 事件流。

为什么单独 Adapter 层：Runtime 不感知 HTTP；同一 Runtime 可挂 Web/IDE/CLI。
鉴权：AGENT_HARNESS_API_TOKEN 非空时所有 /v1 接口要求 Bearer；为空仅本地开发。
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from agent_harness.builtin_tools import builtin_plugin
from agent_harness.config import Settings
from agent_harness.deepagents_adapter import available_backends
from agent_harness.errors import HarnessError
from agent_harness.model import FakeModel, OpenAICompatibleModel
from agent_harness.protocol import CancelParams, JsonRpcRequest, PromptParams, PromptResult
from agent_harness.runtime import HarnessFacade
from agent_harness.session import SessionStore, new_id
from agent_harness.tools import PluginContainer, ToolRegistry

logger = logging.getLogger("agent_harness.server")

FRONTEND_PATH = Path(__file__).resolve().parent.parent / "frontend" / "index.html"


def build_registry(settings: Settings) -> ToolRegistry:
    registry = ToolRegistry(default_timeout_seconds=settings.tool_timeout_seconds)
    container = PluginContainer(registry)
    container.add(builtin_plugin())
    container.load_all()
    return registry


def build_app(settings: Settings | None = None, *, model: Any = None) -> FastAPI:
    settings = settings or Settings.from_env()
    registry = build_registry(settings)
    store = SessionStore(settings.data_dir)

    if model is not None:
        facade_model = model
    elif settings.llm_enabled:
        facade_model = OpenAICompatibleModel(settings.llm_base_url, settings.llm_api_key, settings.llm_model, settings.llm_timeout_seconds)
    else:
        # 本地开发/测试：FakeModel 只回显收到/已结束，不冒充真实推理
        facade_model = FakeModel()
    facade = HarnessFacade(settings, registry, store=store, model=facade_model)
    # 实时执行中的并发任务（SSE 订阅者队列）
    subscribers: dict[str, list[asyncio.Queue]] = {}

    async def _sink(payload: dict[str, Any]) -> None:
        sid = str(payload.get("session_id") or "")
        for q in list(subscribers.get(sid, [])):
            await q.put(payload)

    def require_auth(authorization: str | None) -> None:
        if settings.api_token and authorization != f"Bearer {settings.api_token}":
            raise HTTPException(status_code=401, detail="需要有效的 Bearer 令牌")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("agent-harness 启动 model=%s llm_enabled=%s tools=%s",
                    settings.llm_model, settings.llm_enabled, registry.names())
        yield

    app = FastAPI(title="Agent Harness", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.facade = facade
    app.state.registry = registry
    app.state.store = store
    app.state.subscribers = subscribers

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "llm_enabled": settings.llm_enabled,
            "model": settings.llm_model if settings.llm_enabled else "fake-local",
            "tools": registry.names(),
            "backends": available_backends(),
            "auth_required": bool(settings.api_token),
        }

    @app.post("/v1/rpc")
    async def rpc(req: JsonRpcRequest, authorization: str | None = Header(default=None)) -> JSONResponse:
        require_auth(authorization)
        rid = req.id or new_id("req_")
        try:
            if req.method == "prompt":
                params = PromptParams(**req.params)
                # 订阅本会话事件到队列，SSE 端是另一路，本 RPC 本身同步返回结论
                q: asyncio.Queue = asyncio.Queue()
                subscribers.setdefault(params.session_id, []).append(q)
                try:
                    result = await facade.runtime.run_turn(
                        params.session_id, params.message,
                        system_prompt=params.system_prompt, user_id=params.user_id,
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
                ).model_dump()})
            if req.method == "cancel":
                params = CancelParams(**req.params)
                ok = facade.runtime.cancel(params.session_id)
                return JSONResponse({"id": rid, "result": {"cancelled": ok}})
            if req.method == "health":
                return JSONResponse({"id": rid, "result": await health()})
            return JSONResponse({"id": rid, "error": {"code": -32601, "message": f"未知方法: {req.method}"}}, status_code=400)
        except HarnessError as exc:
            return JSONResponse({"id": rid, "error": {"code": -32000, "message": str(exc)}}, status_code=400)
        except Exception as exc:  # noqa: BLE001 边界层统一转协议错误，不泄露栈
            logger.exception("rpc failed")
            return JSONResponse({"id": rid, "error": {"code": -32603, "message": "内部错误"}}, status_code=500)

    @app.get("/v1/sessions/{session_id}/events")
    async def session_events(session_id: str, request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
        require_auth(authorization)

        async def gen():
            q: asyncio.Queue = asyncio.Queue()
            subscribers.setdefault(session_id, []).append(q)
            try:
                yield f"data: {json.dumps({'type': 'subscribed', 'session_id': session_id})}\n\n"
                while not await request.is_disconnected():
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                lst = subscribers.get(session_id, [])
                if q in lst:
                    lst.remove(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/v1/sessions")
    async def list_sessions(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        require_auth(authorization)
        return {"sessions": await store.list_sessions()}

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if FRONTEND_PATH.exists():
            return HTMLResponse(FRONTEND_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Agent Harness</h1><p>前端未构建，请查看 /health</p>")

    return app


def main() -> None:
    import uvicorn

    settings = Settings.from_env()
    uvicorn.run(build_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
