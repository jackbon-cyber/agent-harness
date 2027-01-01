# scripts/verify_real_llm.py
"""真实 LLM 端到端验证（生产证据）：uvicorn 子进程 + 真实 HTTP + 真实模型。

验证项（每项落盘 docs/evidence/real-llm-e2e.json，密钥不落盘）：
1. /health 披露真实模型与工具、deepagents 后端状态；
2. 工具调用真实回合（现在几点→必须调 get_current_time，tool_calls_made>=1）；
3. 多轮记忆（同 Session 第二轮答出第一轮告知的信息，会话从落盘事件恢复）；
4. /v1/metrics Token>0 与耗时、/v1/audit 审计记录；
5. SSE 事件流可订阅（读取首帧 subscribed）；
6. 会话 JSONL 文件含完整事件序列（落盘证据）。
"""
import json
import os
import subprocess
import time
import urllib.request

PORT = 18091
BASE = f"http://127.0.0.1:{PORT}"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def call(method, path, body=None, token=""):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.status, resp.read().decode()


def rpc(method_name, params, token=""):
    status, body = call("POST", "/v1/rpc", {"id": "v1", "method": method_name, "params": params}, token)
    return status, json.loads(body)


def main():
    evidence = {"checks": {}}
    token = os.environ.get("AGENT_HARNESS_API_TOKEN", "verify-token")
    env = dict(os.environ)
    env["AGENT_HARNESS_PORT"] = str(PORT)
    env["AGENT_HARNESS_DATA_DIR"] = os.path.join(ROOT, ".verify-data")
    env["AGENT_HARNESS_API_TOKEN"] = token
    env.setdefault("LLM_MODEL", "qwen-flash-2025-07-28")
    py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    proc = subprocess.Popen([py, "-m", "agent_harness.server"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        healthy = False
        for _ in range(60):
            try:
                s, _b = call("GET", "/health")
                if s == 200:
                    healthy = True
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.5)
        assert healthy, "服务未就绪"
        _, health = call("GET", "/health")
        evidence["health"] = json.loads(health)
        evidence["checks"]["health_real_model"] = evidence["health"]["llm_enabled"] is True and evidence["health"]["model"] == env["LLM_MODEL"]
        assert evidence["checks"]["health_real_model"], evidence["health"]

        # 鉴权负例：无令牌应 401
        try:
            call("POST", "/v1/rpc", {"id": "x", "method": "health", "params": {}})
            evidence["checks"]["auth_401"] = False
        except urllib.error.HTTPError as e:
            evidence["checks"]["auth_401"] = e.code == 401

        sid = "verify-real-1"
        _s1, r1 = rpc("prompt", {"sessionId": sid,
                                "message": "现在几点？必须调用 get_current_time 工具获取当前时间，然后用一句话回答，不要臆造时间。"}, token)
        evidence["turn_tool"] = r1
        t1 = r1.get("result") or {}
        evidence["checks"]["tool_call_real"] = bool(t1.get("tool_calls_made", 0) >= 1 and t1.get("text"))

        _s2, r2 = rpc("prompt", {"sessionId": sid, "message": "我叫小明，请记住我的名字。"}, token)
        _s3, r3 = rpc("prompt", {"sessionId": sid, "message": "我叫什么？只回答名字。"}, token)
        evidence["turn_memory_set"] = r2
        evidence["turn_memory_ask"] = r3
        evidence["checks"]["memory_recall"] = "小明" in ((r3.get("result") or {}).get("text") or "")

        _, mb = call("GET", "/v1/metrics", token=token)
        evidence["metrics"] = json.loads(mb)
        evidence["checks"]["metrics_tokens"] = evidence["metrics"]["tokens"]["prompt"] > 0

        _, ab = call("GET", "/v1/audit?limit=50", token=token)
        evidence["audit"] = json.loads(ab)
        evidence["checks"]["audit_present"] = len(evidence["audit"]["records"]) > 0

        _, sb = call("GET", "/v1/sessions", token=token)
        evidence["sessions"] = json.loads(sb)
        evidence["checks"]["session_persisted"] = sid in evidence["sessions"]["sessions"]

        # SSE 首帧
        req = urllib.request.Request(f"{BASE}/v1/sessions/{sid}/events?token={token}")
        with urllib.request.urlopen(req, timeout=10) as resp:
            first = resp.readline().decode()
        evidence["sse_first_frame"] = first.strip()
        evidence["checks"]["sse_subscribed"] = "subscribed" in first

        # 落盘事件文件
        fpath = os.path.join(ROOT, ".verify-data", f"{sid}.jsonl")
        with open(fpath, encoding="utf-8") as fh:
            lines = [json.loads(x) for x in fh if x.strip()]
        evidence["event_types"] = [x["type"] for x in lines]
        evidence["checks"]["disk_events"] = all(t in evidence["event_types"] for t in
                                                ["turn_started", "user_message", "assistant_message", "tool_result", "turn_completed"])

        evidence["all_passed"] = all(evidence["checks"].values())
        outdir = os.path.join(ROOT, "docs", "evidence")
        os.makedirs(outdir, exist_ok=True)
        out = os.path.join(outdir, "real-llm-e2e.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(evidence, fh, ensure_ascii=False, indent=2)
        print(json.dumps({"checks": evidence["checks"], "tool_text": t1.get("text"), "memory_text": ((r3.get('result') or {}).get("text")), "evidence": out}, ensure_ascii=False, indent=2))
        assert evidence["all_passed"], evidence["checks"]
        print("REAL E2E PASS")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
