# tests/test_hardening.py
"""生产硬化测试：可观测/安全/审批闭环/压缩落盘恢复/MCP 真实 stdio/边界校验。

对应 openspec/changes/harden-production/specs 的每条 Requirement。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_harness.approvals import ApprovalManagerGate
from agent_harness.builtin_tools import DELETE_NOTE_TOOL, builtin_plugin, note_exists, reset_notes
from agent_harness.config import Settings
from agent_harness.context import Compactor
from agent_harness.errors import ToolValidationError
from agent_harness.mcp import McpServerConfig, StdioMcpClient, register_mcp_servers
from agent_harness.messages import Message, ToolCall, validate_pairing
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.observability import Metrics
from agent_harness.runtime import AgentRuntime
from agent_harness.server import build_app, build_registry
from agent_harness.session import (
    EVENT_COMPACTION,
    EVENT_TOOL_RESULT,
    EVENT_TURN_COMPLETED,
    Event,
    SessionStore,
    events_to_messages,
)
from agent_harness.tools import APPROVAL_REQUIRED, PluginContainer, ToolRegistry, ToolSpec, validate_arguments

ROOT = Path(__file__).resolve().parent.parent


# ---- 可观测（Requirement: 可观测） ----
def test_metrics_snapshot_and_prometheus():
    m = Metrics()
    m.inc("agent_harness_turns_total")
    m.observe_ms("agent_harness_turn_seconds", 120)
    m.add_tokens(10, 5)
    snap = m.snapshot()
    assert snap["counters"]["agent_harness_turns_total"] == 1
    assert snap["tokens"] == {"prompt": 10, "completion": 5}
    assert snap["durations"]["agent_harness_turn_seconds"]["count"] == 1
    text = m.prometheus_text()
    assert "agent_harness_prompt_tokens 10" in text


def test_metrics_endpoint_after_turn(tmp_path):
    app = build_app(Settings(data_dir=tmp_path / "d", max_rounds=4), model=FakeModel([ModelResponse(text="收到")]))
    client = TestClient(app)
    assert client.post("/v1/rpc", json={"id": "1", "method": "prompt", "params": {"sessionId": "m1", "message": "在吗"}}).status_code == 200
    r = client.get("/v1/metrics")
    assert r.status_code == 200
    data = r.json()
    assert data["counters"].get("agent_harness_turns_total", 0) >= 1
    assert "agent_harness_model_seconds" in data["durations"]
    prom = client.get("/metrics")
    assert prom.status_code == 200 and "agent_harness_turns_total" in prom.text
    audit = client.get("/v1/audit")
    assert audit.status_code == 200 and "records" in audit.json()


# ---- 安全（Requirement: 安全基线） ----
def test_auth_required_returns_401(tmp_path):
    app = build_app(Settings(data_dir=tmp_path / "d", api_token="secret-test-token"), model=FakeModel())
    client = TestClient(app)
    r = client.post("/v1/rpc", json={"id": "1", "method": "prompt", "params": {"sessionId": "x", "message": "hi"}})
    assert r.status_code == 401
    r2 = client.post("/v1/rpc", json={"id": "1", "method": "prompt", "params": {"sessionId": "x", "message": "hi"}},
                     headers={"Authorization": "Bearer secret-test-token"})
    assert r2.status_code == 200


def test_rate_limit_returns_429(tmp_path):
    app = build_app(Settings(data_dir=tmp_path / "d", rate_limit_per_minute=2), model=FakeModel())
    client = TestClient(app)
    codes = [client.get("/v1/metrics").status_code for _ in range(3)]
    assert codes[:2] == [200, 200]
    assert codes[2] == 429


def test_message_too_long_rejected(tmp_path):
    app = build_app(Settings(data_dir=tmp_path / "d", max_message_chars=10), model=FakeModel())
    client = TestClient(app)
    r = client.post("/v1/rpc", json={"id": "1", "method": "prompt", "params": {"sessionId": "x", "message": "x" * 50}})
    assert r.status_code == 400


# ---- 审批闭环（Requirement: 审批闭环 fail-closed） ----
async def test_approval_deny_blocks_delete(tmp_path):
    reset_notes()
    gate = ApprovalManagerGate(timeout_seconds=5)
    registry = build_registry(Settings(data_dir=tmp_path / "d"), approval_gate=gate)
    await registry.execute(ToolCall("c0", "create_note", {"note_id": "n1", "content": "重要"}))
    assert note_exists("n1")

    async def deny():
        await asyncio.sleep(0.05)
        pending = gate.pending()
        assert len(pending) == 1 and pending[0]["tool"] == DELETE_NOTE_TOOL
        await gate.decide_with_notify(pending[0]["call_id"], False, "测试拒绝")

    task = asyncio.create_task(deny())
    with pytest.raises(Exception) as ei:
        await registry.execute(ToolCall("c1", "delete_note", {"note_id": "n1"}))
    await task
    assert "未获审批" in str(ei.value)
    assert note_exists("n1")  # 未执行
    denied = [r for r in registry.audit.records if r["tool"] == DELETE_NOTE_TOOL]
    assert denied and denied[-1]["recoverable"] is False


async def test_approval_timeout_fail_closed(tmp_path):
    reset_notes()
    gate = ApprovalManagerGate(timeout_seconds=0.2)
    registry = build_registry(Settings(data_dir=tmp_path / "d"), approval_gate=gate)
    await registry.execute(ToolCall("c0", "create_note", {"note_id": "n2", "content": "x"}))
    with pytest.raises(Exception, match="未获审批"):
        await registry.execute(ToolCall("c1", "delete_note", {"note_id": "n2"}))
    assert note_exists("n2")


async def test_approval_http_roundtrip(tmp_path, fake_model):
    """真异步 HTTP 往返：同一事件循环内并发发起 prompt，轮询审批并经 HTTP 批准。

    用 httpx ASGITransport 而非同步 TestClient+线程：TestClient 在 portal
    线程跑事件循环，与测试线程共享同一 app 时序不稳定；ASGITransport 是
    生产级 ASGI 直调，与 uvicorn 同一协议栈。
    """
    import httpx

    reset_notes()
    runtime_settings = Settings(data_dir=tmp_path / "data", max_rounds=6, approval_timeout_seconds=10)
    app = build_app(runtime_settings, model=fake_model)
    fake_model.push(ModelResponse(text="", tool_calls=[ToolCall("mk", "create_note", {"note_id": "hn", "content": "hi"})]))
    fake_model.push(ModelResponse(text="", tool_calls=[ToolCall("del1", "delete_note", {"note_id": "hn"})]))
    fake_model.push(ModelResponse(text="处理完成"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        async def decide_when_pending():
            for _ in range(100):
                resp = await client.get("/v1/approvals")
                pend = resp.json()["pending"]
                if pend:
                    r2 = await client.post(
                        f"/v1/approvals/{pend[0]['call_id']}/decide",
                        json={"call_id": pend[0]["call_id"], "approved": True, "reason": "测试批准"},
                    )
                    assert r2.status_code == 200, r2.text
                    return
                await asyncio.sleep(0.05)
            raise AssertionError("未出现待审批项")

        prompt_task = asyncio.create_task(client.post(
            "/v1/rpc",
            json={"id": "a1", "method": "prompt", "params": {"sessionId": "appr-1", "message": "建笔记再删掉"}},
            timeout=15,
        ))
        await decide_when_pending()
        resp = await prompt_task
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["tool_calls_made"] == 2
    assert not note_exists("hn")  # 批准后执行
    events = await app.state.store.read_events("appr-1")
    types = [e.type for e in events]
    assert "approval_decided" in types and EVENT_TOOL_RESULT in types
    # delete 的 tool_result 必须在 approval_decided 之后（create 的 tool_result 在其之前）
    decided_idx = types.index("approval_decided")
    later_results = [i for i, t in enumerate(types) if t == EVENT_TOOL_RESULT and i > decided_idx]
    assert later_results, types


# ---- 压缩落盘恢复（Requirement: 压缩快照落盘恢复） ----
async def test_compaction_snapshot_persists_and_recovers(tmp_path):
    store = SessionStore(tmp_path / "sdata")
    sid = "compact-1"

    async def summarize(old):
        return "目标是测试压缩；已完成若干轮次。"

    compactor = Compactor(trigger_tokens=10, keep_tokens=20, summarizer=summarize)
    msgs = [Message(role="system", content="sys")]
    for i in range(8):
        msgs.append(Message(role="user", content=f"问题{i} " * 10))
        msgs.append(Message(role="assistant", tool_calls=[ToolCall(f"c{i}", "get_current_time", {})]))
        msgs.append(Message(role="tool", content=f"结果{i}", tool_call_id=f"c{i}"))
    outcome = await compactor.compact_detailed(msgs)
    assert outcome.compacted
    snapshot_msgs = [m for m in outcome.messages if m.role != "system"]
    await store.append(sid, Event(type=EVENT_COMPACTION, data={
        "summary": outcome.summary, "dropped_count": outcome.dropped_count,
        "snapshot": [m.to_dict() for m in snapshot_msgs],
    }))
    # 新 Turn 增量
    await store.append(sid, Event(type=EVENT_TOOL_RESULT, data={"tool_call_id": "cx", "name": "t", "content": "增量结果"}))

    store2 = SessionStore(tmp_path / "sdata")  # 模拟重启
    messages, _ = events_to_messages(await store2.read_events(sid))
    # 增量 tool_result 无配对 assistant 会留在最后——检查首条为摘要且快照部分完整
    assert messages[0].content.startswith("[历史摘要]")
    assert validate_pairing(messages[: len(snapshot_msgs)]) == []


async def test_runtime_compaction_snapshot_in_file(tmp_path):
    # 通过 Runtime 真实路径：低阈值触发压缩，Turn 完成后文件中应有 compaction 事件
    settings = Settings(data_dir=tmp_path / "d", max_rounds=4,
                        compaction_trigger_tokens=30, compaction_keep_tokens=15)
    registry = build_registry(settings)
    model = FakeModel()
    for _ in range(6):
        model.push(ModelResponse(text="这是第" + "一" * 20 + "轮回答"))
    runtime = AgentRuntime(settings=settings, model=model, registry=registry,
                           store=SessionStore(settings.data_dir))
    for i in range(4):
        await runtime.run_turn("rt-1", f"问题{i}" + "长" * 30)
    store2 = SessionStore(settings.data_dir)
    events = await store2.read_events("rt-1")
    types = [e.type for e in events]
    assert EVENT_COMPACTION in types, types
    messages, _ = events_to_messages(events)
    assert messages and messages[0].content.startswith("[历史摘要]")


# ---- 记忆落盘（Requirement: 记忆落盘可靠性） ----
async def test_session_file_contains_full_turn(tmp_path):
    store = SessionStore(tmp_path / "d")
    await store.append("disk-1", Event(type=EVENT_TURN_COMPLETED, data={"rounds": 1}))
    path = tmp_path / "d" / "disk-1.jsonl"
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(lines[-1])["type"] == EVENT_TURN_COMPLETED


# ---- 参数边界 ----
def test_validate_bounds():
    schema = {"type": "object", "properties": {
        "s": {"type": "string", "maxLength": 3},
        "n": {"type": "number", "minimum": 0, "maximum": 10},
    }, "required": []}
    with pytest.raises(ToolValidationError):
        validate_arguments("t", schema, {"s": "abcd"})
    with pytest.raises(ToolValidationError):
        validate_arguments("t", schema, {"n": 11})
    validate_arguments("t", schema, {"s": "abc", "n": 5})


# ---- MCP 真实 stdio（Requirement: 真实传输） ----
async def test_stdio_mcp_real_roundtrip():
    server_py = ROOT / "scripts" / "mcp_echo_server.py"
    cfg = McpServerConfig(name="echo", command=sys.executable, args=[str(server_py)])
    client = StdioMcpClient(timeout_seconds=10)
    try:
        reg = ToolRegistry()
        loaded = await register_mcp_servers(reg, client, [cfg])
        assert loaded == ["echo"]
        assert "mcp_echo_echo" in reg.names()
        out = await reg.execute(ToolCall("m1", "mcp_echo_echo", {"text": "hello-mcp"}))
        assert out == "echo:hello-mcp"
    finally:
        await client.close()


async def test_delete_note_spec_requires_approval():
    from agent_harness.builtin_tools import builtin_plugin as bp
    spec = [t for t in bp().tools if t.name == DELETE_NOTE_TOOL][0]
    assert spec.approval == APPROVAL_REQUIRED
