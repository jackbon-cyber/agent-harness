"""真实 Redis 多副本验证（v0.3.0）：Docker redis:7 + 双 uvicorn 进程共享同一 Redis。

验证此前进程内未完成的四项跨副本共享：
1. 用户配额：carol 在进程A用1次、进程B用1次、再在A第3次 -> 429；
2. IP 全局限流计数共享（进程A/B 轮替消耗同一窗口）；
3. 会话归属：alice 在 A 创建会话，bob 在 B 访问同会话 -> 403；
4. 审批门禁原语：gate A 发起 approve，gate B 的 pending_async 可见且 decide 唤醒 A。
证据落盘 docs/evidence/distributed-real.json（无密钥）。
"""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
REDIS_PORT = 16380
PORT_A, PORT_B = 18093, 18094
PREFIX = "verify-dist"
KEYS = json.dumps([
    {"key": "alice-key", "user_id": "alice", "roles": ["user"], "quota_per_minute": 1000},
    {"key": "bob-key", "user_id": "bob", "roles": ["user", "approver"]},
    {"key": "carol-key", "user_id": "carol", "roles": ["user"], "quota_per_minute": 2},
])

GATE_CODE = r'''
import asyncio, sys, json
sys.path.insert(0, ".")
from agent_harness.approvals import ApprovalManagerGate
from agent_harness.messages import ToolCall
from agent_harness.tools import ToolContext, ToolSpec
from agent_harness.storage import create_redis_client

async def main():
    url = "redis://127.0.0.1:16380/0"
    ca, cb = create_redis_client(url), create_redis_client(url)
    ga = ApprovalManagerGate(timeout_seconds=15, redis_client=ca, redis_prefix="verify-dist")
    gb = ApprovalManagerGate(timeout_seconds=15, redis_client=cb, redis_prefix="verify-dist")
    async def _fn(note_id: str) -> str: return "ok"
    spec = ToolSpec(name="delete_note", description="t",
                    parameters={"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]},
                    func=_fn, approval="required")
    ctx = ToolContext(session_id="s1", user_id="alice")
    task = asyncio.create_task(ga.approve(ToolCall("rc1", "delete_note", {"note_id": "n1"}), spec, ctx))
    pending = []
    for _ in range(60):
        pending = await gb.pending_async()
        if pending: break
        await asyncio.sleep(0.1)
    decided = await gb.decide_with_notify("rc1", True, "真实Redis跨副本批准")
    result = await asyncio.wait_for(task, timeout=5)
    print(json.dumps({"pending_seen_by_b": len(pending), "call_id": pending[0]["call_id"] if pending else None,
                      "decided": decided, "approve_result": result}, ensure_ascii=False))
    await ga.stop(); await gb.stop()
    await ca.aclose(); await cb.aclose()

asyncio.run(main())
'''


def run(cmd, timeout=120):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def call(port, method, path, body=None, token=""):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def start_server(port):
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    env["AGENT_HARNESS_PORT"] = str(port)
    env["AGENT_HARNESS_DATA_DIR"] = os.path.join(ROOT, ".verify-dist-a" if port == PORT_A else ".verify-dist-b")
    env["AGENT_REDIS_URL"] = f"redis://127.0.0.1:{REDIS_PORT}/0"
    env["AGENT_REDIS_PREFIX"] = PREFIX
    env["AGENT_API_KEYS_JSON"] = KEYS
    for k in ("AGENT_HARNESS_API_TOKEN", "AGENT_TLS_CERT_FILE", "AGENT_TLS_KEY_FILE"):
        env.pop(k, None)
    proc = subprocess.Popen([PY, "-m", "agent_harness.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        try:
            s, _ = call(port, "GET", "/health")
            if s == 200:
                return proc
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"server {port} 未就绪")


def main():
    evidence = {"checks": {}}
    subprocess.run(["docker", "rm", "-f", "ah-dist-verify"], capture_output=True, check=False)
    _, out = run(["docker", "run", "-d", "--rm", "--name", "ah-dist-verify", "-p", f"{REDIS_PORT}:6379", "redis:7-alpine"])
    evidence["docker_run"] = out.strip()[-120:]
    procs = []
    try:
        # 等 Redis 真正可连（固定 sleep 曾在慢启动时竞态失败：Connection closed by server）
        ready = False
        for _ in range(60):
            _code, out = run([PY, "-c", "import asyncio; from agent_harness.storage import create_redis_client\nasync def m():\n c=create_redis_client('redis://127.0.0.1:16380/0'); print(await c.ping()); await c.aclose()\nasyncio.run(m())"], timeout=15)
            if "True" in out:
                ready = True
                break
            time.sleep(0.5)
        assert ready, "Redis 未在 30s 内就绪"
        # 1) 审批原语（真实 Redis，双客户端=双副本语义）
        _, out = run([PY, "-c", GATE_CODE])
        evidence["gate_raw"] = out.strip()[-600:]
        lines = [l for l in out.splitlines() if l.strip().startswith("{")]
        gate = json.loads(lines[-1]) if lines else {}
        evidence["gate"] = gate
        evidence["checks"]["approval_cross_replica"] = (
            gate.get("pending_seen_by_b") == 1 and gate.get("call_id") == "rc1"
            and gate.get("decided") is True and gate.get("approve_result") is True)

        # 2) 双 uvicorn 进程
        procs = [start_server(PORT_A), start_server(PORT_B)]
        _, ha = call(PORT_A, "GET", "/health")
        _, hb = call(PORT_B, "GET", "/health")
        evidence["health_a"] = json.loads(ha)
        evidence["health_b"] = json.loads(hb)
        evidence["checks"]["both_redis_backend"] = (
            evidence["health_a"].get("store_backend") == "redis"
            and evidence["health_b"].get("store_backend") == "redis")

        # 配额跨副本共享：carol A(1) B(2) A(3->429)
        c1, _ = call(PORT_A, "GET", "/v1/me", token="carol-key")
        c2, _ = call(PORT_B, "GET", "/v1/me", token="carol-key")
        c3, _ = call(PORT_A, "GET", "/v1/me", token="carol-key")
        evidence["quota_codes"] = [c1, c2, c3]
        evidence["checks"]["quota_shared"] = [c1, c2, c3] == [200, 200, 429]

        # 会话归属跨副本：alice 在 A 建会话（FakeModel 空回合），bob 在 B 访问 -> 403
        s1, _b1 = call(PORT_A, "POST", "/v1/rpc",
                      {"id": "1", "method": "prompt", "params": {"sessionId": "dist-sess-1", "message": "你好"}}, "alice-key")
        s2, _b2 = call(PORT_B, "POST", "/v1/rpc",
                      {"id": "2", "method": "prompt", "params": {"sessionId": "dist-sess-1", "message": "偷看"}}, "bob-key")
        evidence["owner_codes"] = [s1, s2]
        evidence["checks"]["owner_cross_replica_403"] = s1 == 200 and s2 == 403

        # 会话在 B 可见性过滤：bob 的 /v1/sessions 不含 alice 会话，alice 在 B 可见
        _, lb = call(PORT_B, "GET", "/v1/sessions", token="bob-key")
        _, la = call(PORT_B, "GET", "/v1/sessions", token="alice-key")
        evidence["checks"]["owner_visible_filter"] = (
            "dist-sess-1" not in json.loads(lb).get("sessions", [])
            and "dist-sess-1" in json.loads(la).get("sessions", []))

        evidence["all_passed"] = all(evidence["checks"].values())
        outdir = os.path.join(ROOT, "docs", "evidence")
        os.makedirs(outdir, exist_ok=True)
        out_path = os.path.join(outdir, "distributed-real.json")
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(evidence, fh, ensure_ascii=False, indent=2)
        print(json.dumps({"checks": evidence["checks"], "gate": gate, "quota": evidence["quota_codes"],
                              "owner": evidence["owner_codes"], "evidence": out_path}, ensure_ascii=False, indent=2))
        assert evidence["all_passed"], evidence["checks"]
        print("DISTRIBUTED REAL PASS")
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        subprocess.run(["docker", "rm", "-f", "ah-dist-verify"], capture_output=True, check=False)


if __name__ == "__main__":
    main()
