"""v0.3.0 多副本测试：共享 FakeRedis(Server) 双客户端/双 app 模拟两副本。

覆盖此前未完成的两项（跨副本审批 + 全局限流）及附带项（会话归属跨副本）。
每条用例对应 docs/PRODUCTION_STATUS.md 的 v0.3.0 声明。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agent_harness.approvals import ApprovalManagerGate
from agent_harness.auth import (
    Principal,
    RedisSessionOwners,
    RedisSlidingWindowLimiter,
)
from agent_harness.builtin_tools import note_exists, reset_notes
from agent_harness.config import Settings
from agent_harness.messages import ToolCall
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.server import build_app
from agent_harness.tools import APPROVAL_REQUIRED, ToolContext, ToolSpec


def _shared_clients():
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis

    server = FakeServer()
    return (
        FakeRedis(server=server, decode_responses=True),
        FakeRedis(server=server, decode_responses=True),
    )


def _delete_spec() -> ToolSpec:
    async def _fn(note_id: str) -> str:
        return f"deleted {note_id}"

    return ToolSpec(
        name="delete_note",
        description="test",
        parameters={"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]},
        func=_fn,
        approval=APPROVAL_REQUIRED,
    )


async def test_cross_replica_approval_approve_and_deny():
    client_a, client_b = _shared_clients()
    gate_a = ApprovalManagerGate(timeout_seconds=10, redis_client=client_a, redis_prefix="t-approve")
    gate_b = ApprovalManagerGate(timeout_seconds=10, redis_client=client_b, redis_prefix="t-approve")
    spec = _delete_spec()
    ctx = ToolContext(session_id="s1", user_id="alice")
    try:
        # --- approve 路径：A 发起，B 轮询可见并在 B 上决策 ---
        task = asyncio.create_task(
            gate_a.approve(ToolCall("c1", "delete_note", {"note_id": "n1"}), spec, ctx)
        )
        pending = []
        for _ in range(50):
            pending = await gate_b.pending_async()
            if pending:
                break
            await asyncio.sleep(0.05)
        assert len(pending) == 1 and pending[0]["call_id"] == "c1"
        assert pending[0]["arguments"] == {"note_id": "n1"}
        assert await gate_b.decide_with_notify("c1", True, "批准") is True
        assert await asyncio.wait_for(task, timeout=5) is True
        # 重复决策/未知 call_id 均不命中（单胜者语义）
        assert await gate_b.decide_with_notify("c1", True, "重复") is False
        assert await gate_b.decide_with_notify("missing", True, "无") is False

        # --- deny 路径：B 拒绝，A 的 Future 得到 False（fail-closed） ---
        task2 = asyncio.create_task(
            gate_a.approve(ToolCall("c2", "delete_note", {"note_id": "n2"}), spec, ctx)
        )
        for _ in range(50):
            if await gate_b.pending_async():
                break
            await asyncio.sleep(0.05)
        assert await gate_b.decide_with_notify("c2", False, "拒绝") is True
        assert await asyncio.wait_for(task2, timeout=5) is False
    finally:
        await gate_a.stop()
        await gate_b.stop()
        await client_a.aclose()
        await client_b.aclose()


async def test_distributed_sliding_window_shared_count_and_rollback():
    client_a, client_b = _shared_clients()
    lim_a = RedisSlidingWindowLimiter(client_a, prefix="t-limit", kind="quota")
    lim_b = RedisSlidingWindowLimiter(client_b, prefix="t-limit", kind="quota")
    try:
        assert await lim_a.try_acquire("alice", 3) is True
        assert await lim_b.try_acquire("alice", 3) is True
        assert await lim_a.try_acquire("alice", 3) is True
        # 第 4 次跨副本被拒，且被拒成员被回滚（计数仍为 3，不污染窗口）
        assert await lim_b.try_acquire("alice", 3) is False
        assert await client_a.zcard("t-limit:ratelimit:quota:alice") == 3
        # 不同 key 不受影响
        assert await lim_b.try_acquire("bob", 3) is True
    finally:
        await client_a.aclose()
        await client_b.aclose()


async def test_distributed_session_owners_cross_replica():
    client_a, client_b = _shared_clients()
    owners_a = RedisSessionOwners(client_a, prefix="t-owner")
    owners_b = RedisSessionOwners(client_b, prefix="t-owner")
    alice = Principal(user_id="alice", roles=("user",))
    bob = Principal(user_id="bob", roles=("user",))
    admin = Principal(user_id="root", roles=("admin",))
    try:
        await owners_a.register("sess-1", alice)
        # B 副本读到 A 登记的归属
        assert await owners_b.owner_of("sess-1") == "alice"
        assert await owners_b.can_access("sess-1", alice) is True
        assert await owners_b.can_access("sess-1", bob) is False
        assert await owners_b.can_access("sess-1", admin) is True
        # 首登记胜出：B 再登记 bob 不覆盖
        await owners_b.register("sess-1", bob)
        assert await owners_b.owner_of("sess-1") == "alice"
        assert await owners_b.visible_sessions(["sess-1", "sess-2"], bob) == ["sess-2"]
        assert await owners_b.visible_sessions(["sess-1"], admin) == ["sess-1"]
    finally:
        await client_a.aclose()
        await client_b.aclose()


def _two_replica_settings(tmp_path):
    keys = [
        {"key": "alice-key", "user_id": "alice", "roles": ["user"], "quota_per_minute": 100},
        {"key": "bob-key", "user_id": "bob", "roles": ["user", "approver"]},
        {"key": "carol-key", "user_id": "carol", "roles": ["user"], "quota_per_minute": 2},
    ]
    return Settings(
        data_dir=tmp_path / "d",
        max_rounds=6,
        rate_limit_per_minute=1000,
        api_keys_json=json.dumps(keys),
        approval_timeout_seconds=15,
    )


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.mark.asyncio
async def test_two_apps_cross_replica_approval_and_quota(tmp_path):
    """双 app 共享同一 FakeRedis Server：A 发起的审批在 B 上可见并裁定；
    alice 配额在两副本间共享计数（共 2 次，第 3 次跨副本 429）。"""
    import httpx

    reset_notes()
    client_a, client_b = _shared_clients()
    settings = _two_replica_settings(tmp_path)
    model_a = FakeModel()
    model_a.push(ModelResponse(text="", tool_calls=[ToolCall("mk", "create_note", {"note_id": "hn2", "content": "hi"})]))
    model_a.push(ModelResponse(text="", tool_calls=[ToolCall("del1", "delete_note", {"note_id": "hn2"})]))
    model_a.push(ModelResponse(text="done"))
    app_a = build_app(settings, model=model_a, redis_client=client_a)
    app_b = build_app(settings, model=FakeModel(), redis_client=client_b)

    transport_a = httpx.ASGITransport(app=app_a)
    transport_b = httpx.ASGITransport(app=app_b)
    async with httpx.AsyncClient(transport=transport_a, base_url="http://a") as ca, \
        httpx.AsyncClient(transport=transport_b, base_url="http://b") as cb:
        # 配额共享：carol 在 A 用 1 次、B 用 1 次、再在 A 应 429（计数跨副本共享）
        assert (await ca.get("/v1/me", headers=_auth("carol-key"))).status_code == 200
        assert (await cb.get("/v1/me", headers=_auth("carol-key"))).status_code == 200
        assert (await ca.get("/v1/me", headers=_auth("carol-key"))).status_code == 429
        # bob（approver）在 B 不受 alice 配额影响
        assert (await cb.get("/v1/me", headers=_auth("bob-key"))).status_code == 200

        prompt_task = asyncio.create_task(ca.post(
            "/v1/rpc", headers=_auth("alice-key"),
            json={"id": "a1", "method": "prompt", "params": {"sessionId": "xr-1", "message": "建笔记再删"}},
            timeout=20,
        ))
        # 在副本 B 上轮询待审批并批准（决策点与等待点不在同一副本）
        decided = False
        for _ in range(120):
            await asyncio.sleep(0.05)
            pend = (await cb.get("/v1/approvals", headers=_auth("bob-key"))).json()["pending"]
            if pend:
                r = await cb.post(
                    f"/v1/approvals/{pend[0]['call_id']}/decide", headers=_auth("bob-key"),
                    json={"call_id": pend[0]["call_id"], "approved": True, "reason": "跨副本批准"},
                )
                assert r.status_code == 200, r.text
                decided = True
                break
        assert decided, "副本 B 未看到副本 A 的 pending 审批"
        resp = await asyncio.wait_for(prompt_task, timeout=10)
        assert resp.status_code == 200, resp.text
        assert not note_exists("hn2"), "批准后 delete_note 应已执行"

        # 会话归属跨副本：alice 的会话在 B 上对 bob 不可访问（403）
        r2 = await cb.post("/v1/rpc", headers=_auth("bob-key"), json={
            "id": "2", "method": "prompt", "params": {"sessionId": "xr-1", "message": "偷看"}})
        # bob 有 approver 角色但非会话 owner 且非 admin -> 403
        # （若 FakeModel 空脚本会产生空回合，也必须先被归属门禁拦截）
        assert r2.status_code == 403, r2.text

    await app_a.state.approval_gate.stop()
    await app_b.state.approval_gate.stop()
    await client_a.aclose()
    await client_b.aclose()
