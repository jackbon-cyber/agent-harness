# tests/test_server.py
"""服务化端到端（§八协议 + 前后端联调）：TestClient 走真实 HTTP 路由。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from agent_harness.messages import ToolCall
from agent_harness.model import ModelResponse


def test_health(app):
    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "ok"
    assert "get_current_time" in d["tools"]
    assert "backends" in d  # 诚实披露 deepagents 是否安装


def test_rpc_prompt_tool_loop(app, settings):
    # app 的 fake model 在 conftest 注入；通过 app.state.facade 链路压入脚本
    app.state.facade.model.push(ModelResponse(text="", tool_calls=[ToolCall("k1", "get_current_time", {})]))
    app.state.facade.model.push(ModelResponse(text="时间为工具结果所示"))
    client = TestClient(app)
    r = client.post("/v1/rpc", json={"id": "r1", "method": "prompt", "params": {"sessionId": "web-1", "message": "现在几点？"}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["tool_calls_made"] == 1
    assert "工具" in result["text"]


def test_rpc_cancel_and_unknown_method(app):
    client = TestClient(app)
    r = client.post("/v1/rpc", json={"id": "r2", "method": "cancel", "params": {"sessionId": "never"}})
    assert r.json()["result"]["cancelled"] is False
    r2 = client.post("/v1/rpc", json={"id": "r3", "method": "nope", "params": {}})
    assert r2.status_code == 400


def test_index_serves_frontend(app):
    client = TestClient(app)
    r = client.get("/")
    assert r.status_code == 200
    assert "Agent Harness" in r.text


def test_sessions_list_after_prompt(app):
    app.state.facade.model.push(ModelResponse(text="你好"))
    client = TestClient(app)
    client.post("/v1/rpc", json={"id": "r4", "method": "prompt", "params": {"sessionId": "web-2", "message": "在吗"}})
    r = client.get("/v1/sessions")
    assert "web-2" in r.json()["sessions"]
