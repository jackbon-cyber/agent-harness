"""v0.4.0 进程外三件套测试：审计存储 / SSE 事件总线 / Turn 取消信号跨副本共享。

共享 FakeRedis(Server) 双客户端模拟两副本；另含双 app（ASGI 传输）端到端：
A 执行工具后 B 的 /v1/audit 可见、B 订阅 SSE 收到 A 的 Turn 事件、
B 的 cancel 中止 A 的慢速 Turn、无 Redis 时三后端回退 memory。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agent_harness.builtin_tools import reset_notes
from agent_harness.config import Settings
from agent_harness.distributed_state import (
    RedisAuditStore,
    RedisCancelSignal,
    RedisEventBus,
)
from agent_harness.errors import ModelError
from agent_harness.messages import ToolCall
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.runtime import AgentRuntime
from agent_harness.server import build_app
from agent_harness.storage import RedisSessionStore
from agent_harness.tools import ToolRegistry


def _shared_clients():
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis

    server = FakeServer()
    return (
        FakeRedis(server=server, decode_responses=True),
        FakeRedis(server=server, decode_responses=True),
    )


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class SlowModel:
    """慢模型：轮询 cancel_event，置位后以 ModelError 收口（模拟长响应被取消）。"""

    def __init__(self, text: str = "slow-done"):
        self._text = text
        self.calls = 0

    async def complete(self, messages, tools=None, cancel_event=None):
        self.calls += 1
        for _ in range(200):
            if cancel_event is not None and cancel_event.is_set():
                raise ModelError("请求已被取消")
            await asyncio.sleep(0.05)
        return ModelResponse(text=self._text)


# ---------------- 原语级（distributed_state 三件套） ----------------

async def test_audit_store_cross_replica_and_cap():
    client_a, client_b = _shared_clients()
    store_a = RedisAuditStore(client_a, prefix="t-oop-audit", max_records=3)
    store_b = RedisAuditStore(client_b, prefix="t-oop-audit", max_records=1000)
    try:
        for i in range(5):
            await store_a.append({"tool": "create_note", "call_id": f"c{i}", "status": "ok"})
        # B 副本读到最近 3 条（封顶淘汰最旧），顺序为写入顺序
        records = await store_b.read_recent(10)
        assert [r["call_id"] for r in records] == ["c2", "c3", "c4"]
        assert records[0]["tool"] == "create_note"
        # 坏行跳过不崩
        await client_a.rpush(store_a.key, "not-json")
        assert [r["call_id"] for r in await store_b.read_recent(10)] == ["c2", "c3", "c4"]
    finally:
        await client_a.aclose()
        await client_b.aclose()


async def test_event_bus_cross_replica_and_bad_payload():
    client_a, client_b = _shared_clients()
    bus_a = RedisEventBus(client_a, prefix="t-oop-bus")
    bus_b = RedisEventBus(client_b, prefix="t-oop-bus")
    sub = bus_b.open_subscription("sess-1")
    try:
        await sub.start()
        await asyncio.sleep(0.1)
        # 坏 JSON 先行，合法事件随后能被收到（坏消息跳过不断订）
        await client_a.publish(bus_a.channel("sess-1"), "not-json")
        await bus_a.publish("sess-1", {"type": "turn_started", "session_id": "sess-1", "run_id": "r1"})
        payload = await sub.next_event(timeout=3)
        assert payload["type"] == "turn_started" and payload["run_id"] == "r1"
        # 限时等待超时不杀订阅：超时后仍能收到下一条
        with pytest.raises(TimeoutError):
            await sub.next_event(timeout=0.2)
        await bus_a.publish("sess-1", {"type": "assistant", "session_id": "sess-1", "text": "hi"})
        assert (await sub.next_event(timeout=3))["text"] == "hi"
        # 其他会话频道互不串扰
        with pytest.raises(TimeoutError):
            await bus_a.publish("sess-2", {"type": "assistant", "session_id": "sess-2", "text": "x"})
            await sub.next_event(timeout=0.3)
    finally:
        await sub.aclose()
        await client_a.aclose()
        await client_b.aclose()


async def test_cancel_signal_stale_not_claimed():
    client_a, client_b = _shared_clients()
    signal = RedisCancelSignal(client_a, prefix="t-oop-cancel")
    try:
        await signal.request_cancel("sess-1", run_id="run_old")
        assert await signal.is_cancelled("sess-1", "run_old", not_before=0.0) is True
        # 新一轮 Turn（started 晚于信号时间戳）不认领陈旧信号
        import time

        assert await signal.is_cancelled("sess-1", "run_new", not_before=time.time() + 10) is False
        assert await signal.is_cancelled("sess-1", "run_other", not_before=0.0) is False
        assert await signal.is_cancelled("no-such", "run_new", not_before=0.0) is False
    finally:
        await client_a.aclose()
        await client_b.aclose()


# ---------------- Runtime 级：跨副本取消运行中 Turn ----------------

async def test_runtime_cross_replica_cancel_and_no_stale_kill(tmp_path):
    client_a, client_b = _shared_clients()
    prefix = "t-oop-rt"
    settings = Settings(data_dir=tmp_path / "d")
    runtime_a = AgentRuntime(
        settings=settings, model=SlowModel(), registry=ToolRegistry(),
        store=RedisSessionStore(client_a, prefix=prefix),
        cancel_signal=RedisCancelSignal(client_a, prefix=prefix),
    )
    runtime_b = AgentRuntime(
        settings=settings, model=FakeModel(), registry=ToolRegistry(),
        store=RedisSessionStore(client_b, prefix=prefix),
        cancel_signal=RedisCancelSignal(client_b, prefix=prefix),
    )
    try:
        # 无运行中 Turn 时跨副本 cancel 未命中（且不留信号）
        assert await runtime_b.cancel_async("sess-rt") is False

        task = asyncio.create_task(runtime_a.run_turn("sess-rt", "慢任务"))
        # 等运行登记落 Redis
        for _ in range(100):
            if await runtime_b.cancel_signal.running_run_id("sess-rt"):
                break
            await asyncio.sleep(0.05)
        assert await runtime_b.cancel_signal.running_run_id("sess-rt")

        assert await runtime_b.cancel_async("sess-rt") is True
        result = await asyncio.wait_for(task, timeout=10)
        assert result.cancelled is True

        # 陈旧信号不误杀后续 Turn：换快模型在同一会话再跑一轮应正常完成
        runtime_a.model = FakeModel(script=[ModelResponse(text="第二轮完成")])
        result2 = await asyncio.wait_for(runtime_a.run_turn("sess-rt", "后续问题"), timeout=10)
        assert result2.cancelled is False and result2.text == "第二轮完成"
        # 收尾后运行登记已清
        assert await runtime_b.cancel_signal.running_run_id("sess-rt") is None
    finally:
        await client_a.aclose()
        await client_b.aclose()


# ---------------- 双 app 级：审计 / SSE / 取消端到端 ----------------

def _oop_settings(tmp_path):
    keys = [
        {"key": "alice-key", "user_id": "alice", "roles": ["user", "admin", "auditor", "approver"],
         "quota_per_minute": 1000},
        {"key": "bob-key", "user_id": "bob", "roles": ["user"], "quota_per_minute": 1000},
    ]
    return Settings(
        data_dir=tmp_path / "d",
        max_rounds=6,
        rate_limit_per_minute=1000,
        api_keys_json=json.dumps(keys),
        approval_timeout_seconds=15,
        redis_prefix="t-oop-app",
    )


@pytest.mark.asyncio
async def test_two_apps_audit_sse_cancel_cross_replica(tmp_path):
    import httpx

    reset_notes()
    client_a, client_b = _shared_clients()
    settings = _oop_settings(tmp_path)
    model_a = FakeModel()
    model_a.push(ModelResponse(text="", tool_calls=[ToolCall("mk1", "create_note", {"note_id": "oop1", "content": "hi"})]))
    model_a.push(ModelResponse(text="建好了"))
    app_a = build_app(settings, model=model_a, redis_client=client_a)
    app_b = build_app(settings, model=SlowModel(), redis_client=client_b)
    transport_a = httpx.ASGITransport(app=app_a)
    transport_b = httpx.ASGITransport(app=app_b)
    try:
        async with httpx.AsyncClient(transport=transport_a, base_url="http://a") as ca, \
            httpx.AsyncClient(transport=transport_b, base_url="http://b") as cb:
            # health 披露三后端为 redis
            health_b = (await cb.get("/health")).json()
            assert health_b["audit_backend"] == health_b["sse_backend"] == health_b["cancel_backend"] == "redis"

            # --- SSE 跨副本：B 经其事件总线订阅（即 SSE 端点所用通道），
            #     A 执行 Turn，B 收到 turn_started。
            #     注：httpx ASGITransport 会缓冲流式响应直至结束，无法验证实时帧，
            #     故此处以端点实际使用的 RedisEventBus 订阅断言跨副本投递；
            #     真实 uvicorn 进程的 SSE 帧在 verify_distributed_real.py 端到端断言。
            subscription = app_b.state.event_bus.open_subscription("oop-sess")
            await subscription.start()
            try:
                prompt_resp = await ca.post(
                    "/v1/rpc", headers=_auth("alice-key"),
                    json={"id": "p1", "method": "prompt",
                          "params": {"sessionId": "oop-sess", "message": "建个笔记"}},
                    timeout=20,
                )
                assert prompt_resp.status_code == 200, prompt_resp.text
                seen_types = []
                for _ in range(20):
                    payload = await subscription.next_event(timeout=3)
                    seen_types.append(payload.get("type"))
                    if payload.get("type") == "turn_started":
                        break
                assert "turn_started" in seen_types
            finally:
                await subscription.aclose()

            # --- 审计跨副本：B 的 /v1/audit 可见 A 执行的工具记录 ---
            audit_b = (await cb.get("/v1/audit?limit=100", headers=_auth("alice-key"))).json()
            assert audit_b.get("backend") == "redis"
            tools_seen = [r["tool"] for r in audit_b["records"] if r.get("session_id") == "oop-sess"]
            assert "create_note" in tools_seen

            # --- 取消跨副本：A 慢 Turn 在跑，B 发 cancel ---
            # B 的模型是 SlowModel，A 当前模型脚本已耗尽，换 A 的 runtime 模型为慢模型
            app_a.state.facade.runtime.model = SlowModel()
            slow_task = asyncio.create_task(ca.post(
                "/v1/rpc", headers=_auth("alice-key"),
                json={"id": "p2", "method": "prompt",
                      "params": {"sessionId": "oop-slow", "message": "慢慢想"}},
                timeout=30,
            ))
            started = False
            for _ in range(120):
                await asyncio.sleep(0.05)
                if await client_b.get("t-oop-app:running:oop-slow"):
                    started = True
                    break
            assert started, "A 的慢 Turn 未在 Redis 登记运行"
            # owner 是 alice，B 用 alice key 发 cancel（归属校验通过）
            cancel_resp = await cb.post(
                "/v1/rpc", headers=_auth("alice-key"),
                json={"id": "c1", "method": "cancel", "params": {"sessionId": "oop-slow"}},
            )
            assert cancel_resp.json()["result"]["cancelled"] is True, cancel_resp.text
            slow_resp = await asyncio.wait_for(slow_task, timeout=15)
            assert slow_resp.json()["result"]["cancelled"] is True

            # 无运行 Turn 时 cancel 未命中
            none_resp = await cb.post(
                "/v1/rpc", headers=_auth("alice-key"),
                json={"id": "c2", "method": "cancel", "params": {"sessionId": "oop-slow"}},
            )
            assert none_resp.json()["result"]["cancelled"] is False
    finally:
        await app_a.state.approval_gate.stop()
        await app_b.state.approval_gate.stop()
        await client_a.aclose()
        await client_b.aclose()


@pytest.mark.asyncio
async def test_memory_fallback_when_no_redis(tmp_path):
    """未配置 Redis：三后端为 memory，prompt/审计本地路径行为不变。"""
    import httpx

    reset_notes()
    settings = _oop_settings(tmp_path)
    model = FakeModel()
    model.push(ModelResponse(text="", tool_calls=[ToolCall("mk9", "create_note", {"note_id": "mem1", "content": "hi"})]))
    model.push(ModelResponse(text="done"))
    app = build_app(settings, model=model)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://m") as cm:
        health = (await cm.get("/health")).json()
        assert health["audit_backend"] == health["sse_backend"] == health["cancel_backend"] == "memory"
        resp = await cm.post(
            "/v1/rpc", headers=_auth("alice-key"),
            json={"id": "m1", "method": "prompt", "params": {"sessionId": "mem-sess", "message": "建笔记"}},
        )
        assert resp.status_code == 200 and resp.json()["result"]["text"] == "done"
        audit = (await cm.get("/v1/audit", headers=_auth("alice-key"))).json()
        assert audit.get("backend") == "memory"
        assert any(r["tool"] == "create_note" for r in audit["records"])
        # 本地 cancel 同步路径仍可用（无运行 Turn → 未命中）
        cancel = await cm.post(
            "/v1/rpc", headers=_auth("alice-key"),
            json={"id": "m2", "method": "cancel", "params": {"sessionId": "mem-sess"}},
        )
        assert cancel.json()["result"]["cancelled"] is False
