# tests/test_gaps.py
"""close-production-gaps 测试：U1 Redis 存储 / U2 多用户鉴权 / U3 直方图 /
U4 笔记持久化 / E1 OTel / E2 RAG / E5 Webhook。每条对应 spec Scenario。"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from agent_harness.approvals import WebhookNotifier, sign_webhook_payload
from agent_harness.auth import EnvApiKeyProvider, hash_api_key
from agent_harness.builtin_tools import FileNoteStore
from agent_harness.config import Settings
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.observability import Metrics
from agent_harness.retrieval import (
    FileVectorIndex,
    HashingEmbedder,
    InMemoryVectorIndex,
    rag_plugin,
)
from agent_harness.runtime import AgentRuntime
from agent_harness.server import build_app, build_registry
from agent_harness.session import EVENT_TURN_COMPLETED, Event, events_to_messages
from agent_harness.storage import RedisSessionStore
from agent_harness.tools import ToolCall, ToolContext


# ---- U1 RedisSessionStore（fakeredis 真协议，跨实例恢复） ----
async def test_redis_store_cross_instance_recovery():
    from fakeredis.aioredis import FakeRedis

    client_a = FakeRedis(decode_responses=True)
    client_b = FakeRedis(decode_responses=True)
    await client_b.flushall()
    store_a = RedisSessionStore(client_a)
    store_b = RedisSessionStore(client_a)
    await store_a.append("s-redis", Event(type=EVENT_TURN_COMPLETED, data={"rounds": 1}))
    await store_a.append("s-redis", Event(type=EVENT_TURN_COMPLETED, data={"rounds": 2}))
    events_b = await store_b.read_events("s-redis")
    assert [e.data["rounds"] for e in events_b] == [1, 2]
    assert "s-redis" in await store_b.list_sessions()
    messages, _ = events_to_messages(events_b)
    assert messages == []
    await client_a.aclose()
    await client_b.aclose()


async def test_redis_backed_runtime_recovers_history():
    from fakeredis.aioredis import FakeRedis

    client = FakeRedis(decode_responses=True)
    store = RedisSessionStore(client)
    s = Settings(max_rounds=4)
    model = FakeModel([ModelResponse(text="你好，我是小明")])
    runtime = AgentRuntime(settings=s, model=model, registry=build_registry(s), store=store)
    await runtime.run_turn("rt-redis", "我叫小明")
    events = await store.read_events("rt-redis")
    types = [e.type for e in events]
    assert "turn_completed" in types and "user_message" in types
    await client.aclose()


# ---- U2 多用户鉴权 ----
def _two_user_settings(tmp_path, **kw):
    keys = [
        {"key": "alice-key", "user_id": "alice", "roles": ["user"], "quota_per_minute": 2},
        {"key": "bob-key", "user_id": "bob", "roles": ["user"]},
        {"key": "aud-key", "user_id": "aud", "roles": ["auditor"]},
    ]
    return Settings(data_dir=tmp_path / "d", max_rounds=4, rate_limit_per_minute=1000,
                    api_keys_json=json.dumps(keys), **kw)


def _auth(key):
    return {"Authorization": f"Bearer {key}"}


def test_apikey_hash_store_and_verify():
    provider = EnvApiKeyProvider.from_json_text(json.dumps(
        [{"key": "secret-1", "user_id": "alice", "roles": ["user"]}]))
    assert provider.authenticate("secret-1").user_id == "alice"
    assert provider.authenticate("wrong") is None
    # 存储侧只有哈希
    assert hash_api_key("secret-1") in provider._by_hash
    assert "secret-1" not in provider._by_hash


def test_multiuser_me_and_quota(tmp_path):
    app = build_app(_two_user_settings(tmp_path), model=FakeModel())
    client = TestClient(app)
    assert client.get("/v1/me").status_code == 401
    r1 = client.get("/v1/me", headers=_auth("alice-key"))
    assert r1.status_code == 200 and r1.json()["user_id"] == "alice"
    assert client.get("/v1/me", headers=_auth("alice-key")).status_code == 200
    # alice 配额 2/min：第三次 429；bob 不受影响
    assert client.get("/v1/me", headers=_auth("alice-key")).status_code == 429
    rb = client.get("/v1/me", headers=_auth("bob-key"))
    assert rb.status_code == 200 and rb.json()["user_id"] == "bob"


def test_multiuser_session_isolation(tmp_path):
    model = FakeModel([ModelResponse(text="alice 的回合")])
    app = build_app(_two_user_settings(tmp_path), model=model)
    client = TestClient(app)
    r = client.post("/v1/rpc", headers=_auth("alice-key"), json={
        "id": "1", "method": "prompt", "params": {"sessionId": "alice-s1", "message": "在吗"}})
    assert r.status_code == 200, r.text
    # bob 访问 alice 会话：rpc 403、SSE 403、列表不可见
    r2 = client.post("/v1/rpc", headers=_auth("bob-key"), json={
        "id": "2", "method": "prompt", "params": {"sessionId": "alice-s1", "message": "偷看"}})
    assert r2.status_code == 403
    r3 = client.get("/v1/sessions/alice-s1/events", headers=_auth("bob-key"))
    assert r3.status_code == 403
    sessions = client.get("/v1/sessions", headers=_auth("bob-key")).json()["sessions"]
    assert "alice-s1" not in sessions
    # alice 自己可见
    assert "alice-s1" in client.get("/v1/sessions", headers=_auth("alice-key")).json()["sessions"]


def test_role_gates(tmp_path):
    app = build_app(_two_user_settings(tmp_path), model=FakeModel())
    client = TestClient(app)
    # auditor 可读审计/指标
    assert client.get("/v1/audit", headers=_auth("aud-key")).status_code == 200
    assert client.get("/v1/metrics", headers=_auth("aud-key")).status_code == 200
    # 普通 user 不可读审计
    assert client.get("/v1/audit", headers=_auth("bob-key")).status_code == 403
    # auditor 不可审批 decide
    r = client.post("/v1/approvals/nonexistent/decide", headers=_auth("aud-key"),
                    json={"call_id": "nonexistent", "approved": True, "reason": "x"})
    assert r.status_code == 403


def test_legacy_token_still_admin(tmp_path):
    s = Settings(data_dir=tmp_path / "d", api_token="legacy-tok", max_rounds=4)
    app = build_app(s, model=FakeModel())
    client = TestClient(app)
    r = client.get("/v1/me", headers={"Authorization": "Bearer legacy-tok"})
    assert r.status_code == 200 and r.json()["roles"] == ["admin"]
    assert client.get("/v1/audit", headers={"Authorization": "Bearer legacy-tok"}).status_code == 200


# ---- U3 直方图 ----
def test_histogram_buckets_and_prometheus():
    m = Metrics()
    for v in (5, 50, 500, 5000):
        m.observe_ms("agent_harness_turn_seconds", v)
    snap = m.snapshot()["durations"]["agent_harness_turn_seconds"]
    assert snap["count"] == 4 and snap["sum_ms"] == 5555.0
    buckets = snap["buckets"]
    assert buckets["10.0"] == 1 and buckets["100.0"] == 2 and buckets["+Inf"] == 4
    text = m.prometheus_text()
    assert 'agent_harness_turn_seconds_bucket{le="100.0"} 2' in text
    assert "agent_harness_turn_seconds_count 4" in text
    assert "agent_harness_turn_seconds_sum" in text


# ---- U4 笔记持久化 ----
def test_file_note_store_restart_recovery(tmp_path):
    path = tmp_path / "notes.json"
    store = FileNoteStore(path)
    store.create("n1", "重要内容")
    assert FileNoteStore(path).exists("n1")
    assert FileNoteStore(path).delete("n1") is True
    assert FileNoteStore(path).exists("n1") is False


# ---- E1 OTel ----
async def test_turn_span_recorded(tmp_path):
    pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "test"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    s = Settings(data_dir=tmp_path / "d", max_rounds=4)
    runtime = AgentRuntime(settings=s, model=FakeModel([ModelResponse(text="ok")]),
                           registry=build_registry(s), store=__import__("agent_harness.session", fromlist=["SessionStore"]).SessionStore(s.data_dir))
    await runtime.run_turn("otel-1", "你好")
    spans = exporter.get_finished_spans()
    names = [sp.name for sp in spans]
    assert "agent_harness.turn" in names
    span = next(sp for sp in spans if sp.name == "agent_harness.turn")
    assert span.attributes.get("session_id") == "otel-1"


# ---- E2 RAG ----
def test_inmemory_rag_retrieval_ranking():
    idx = InMemoryVectorIndex(HashingEmbedder(dim=128))
    idx.add("weather", "Beijing weather sunny travel guide")
    idx.add("stock", "stock market finance earnings report")
    hits = idx.search("Beijing weather", top_k=2)
    assert hits[0]["doc_id"] == "weather"


async def test_rag_plugin_tools_and_file_restart(tmp_path):
    path = tmp_path / "rag.json"
    idx = FileVectorIndex(path)
    reg = build_registry(Settings(data_dir=tmp_path / "d"), approval_gate=None)
    plugin = rag_plugin(idx)
    reg.register_many(plugin.tools)
    out = await reg.execute(ToolCall("r1", "index_document",
                                     {"doc_id": "d1", "text": "Beijing weather sunny travel guide"}),
                            ToolContext())
    assert "indexed" in str(out)
    await reg.execute(ToolCall("r2", "index_document",
                               {"doc_id": "d2", "text": "stock market finance earnings"}), ToolContext())
    hits = FileVectorIndex(path).search("Beijing weather", top_k=2)
    assert hits[0]["doc_id"] == "d1"


# ---- E5 Webhook ----
def test_webhook_signature_value():
    body = b'{"a":1}'
    expected = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert sign_webhook_payload(body, "s3cret") == expected


async def test_webhook_notifier_posts_signed(tmp_path):
    received: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            received["body"] = self.rfile.read(length)
            received["sig"] = self.headers.get("X-Harness-Signature")
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):  # 静默
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/hook"
        notifier = WebhookNotifier(url, secret="topsecret")
        ok = await notifier.notify({"type": "approval_requested", "call_id": "c1", "tool": "delete_note"})
        assert ok is True
        assert received["sig"] == sign_webhook_payload(received["body"], "topsecret")
        payload = json.loads(received["body"].decode())
        assert payload["call_id"] == "c1" and payload["tool"] == "delete_note"
    finally:
        server.shutdown()


# ---- E4 TLS 配置 ----
def test_tls_settings_property():
    assert Settings(tls_cert_file="c.pem", tls_key_file="k.pem").tls_enabled is True
    assert Settings(tls_cert_file="c.pem").tls_enabled is False
