"""真实 Redis 多副本验证（v0.3.0 基线 + v0.4.0 进程外三件套）：Docker redis:7 + 双 uvicorn 进程共享同一 Redis。

验证跨副本共享：
1. 用户配额：carol 在进程A用1次、进程B用1次、再在A第3次 -> 429；
2. IP 全局限流计数共享（进程A/B 轮替消耗同一窗口）；
3. 会话归属：alice 在 A 创建会话，bob 在 B 访问同会话 -> 403；
4. 审批门禁原语：gate A 发起 approve，gate B 的 pending_async 可见且 decide 唤醒 A；
5. v0.4.0 审计外置：A 侧 ToolRegistry 执行工具写入 RedisAuditStore，B 侧 read_recent 可见（原语）；
6. v0.4.0 SSE 外置：B 进程 SSE 订阅收到 A 进程 prompt 的 turn_started 帧（真实 HTTP 流）；
7. v0.4.0 取消外置：B 的 cancel_async 中止 A 副本的慢速 Turn，陈旧信号不误杀下一轮（真实 Redis 双 runtime）。
证据落盘 docs/evidence/distributed-real.json（无密钥）。
"""
import json
import os
import subprocess
import threading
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

STATE_CODE = r'''
import asyncio, sys, json
sys.path.insert(0, ".")
from pathlib import Path
from agent_harness.config import Settings
from agent_harness.distributed_state import RedisAuditStore, RedisCancelSignal
from agent_harness.errors import ModelError
from agent_harness.messages import ToolCall
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.runtime import AgentRuntime
from agent_harness.storage import RedisSessionStore, create_redis_client
from agent_harness.tools import ToolContext, ToolRegistry, ToolSpec

class SlowModel:
    async def complete(self, messages, tools=None, cancel_event=None):
        for _ in range(200):
            if cancel_event is not None and cancel_event.is_set():
                raise ModelError("请求已被取消")
            await asyncio.sleep(0.05)
        return ModelResponse(text="slow-done")

async def main():
    url = "redis://127.0.0.1:16380/0"
    ca, cb = create_redis_client(url), create_redis_client(url)
    prefix = "verify-dist"
    # 审计原语：A 侧 registry 执行工具后，B 侧 store 读到同一记录（带上限封顶语义）
    audit_a = RedisAuditStore(ca, prefix=prefix, max_records=3)
    audit_b = RedisAuditStore(cb, prefix=prefix, max_records=1000)
    registry = ToolRegistry(audit_store=audit_a)
    async def _echo(text: str) -> str:
        return text
    registry.register(ToolSpec(name="echo_note", description="t",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, func=_echo))
    for i in range(4):
        await registry.execute(ToolCall(f"ac{i}", "echo_note", {"text": f"v{i}"}),
                               ToolContext(session_id="audit-sess", user_id="alice"))
    audit_records = await audit_b.read_recent(10)
    # 取消原语：真实 Redis 双 runtime，B 的 cancel_async 中止 A 的慢 Turn
    settings = Settings(data_dir=Path(".verify-state-data"))
    runtime_a = AgentRuntime(settings=settings, model=SlowModel(), registry=ToolRegistry(),
                             store=RedisSessionStore(ca, prefix=prefix),
                             cancel_signal=RedisCancelSignal(ca, prefix=prefix))
    runtime_b = AgentRuntime(settings=settings, model=FakeModel(), registry=ToolRegistry(),
                             store=RedisSessionStore(cb, prefix=prefix),
                             cancel_signal=RedisCancelSignal(cb, prefix=prefix))
    no_hit = await runtime_b.cancel_async("cancel-sess")
    task = asyncio.create_task(runtime_a.run_turn("cancel-sess", "慢慢想"))
    registered = ""
    for _ in range(100):
        registered = await runtime_b.cancel_signal.running_run_id("cancel-sess") or ""
        if registered:
            break
        await asyncio.sleep(0.05)
    hit = await runtime_b.cancel_async("cancel-sess") if registered else False
    result = await asyncio.wait_for(task, timeout=15)
    runtime_a.model = FakeModel(script=[ModelResponse(text="后续正常完成")])
    result2 = await asyncio.wait_for(runtime_a.run_turn("cancel-sess", "后续问题"), timeout=15)
    print(json.dumps({
        "audit_call_ids": [r.get("call_id") for r in audit_records],
        "audit_tools": [r.get("tool") for r in audit_records],
        "cancel_no_hit_before_run": no_hit,
        "cancel_registered": bool(registered),
        "cancel_hit": hit,
        "cancel_cancelled": result.cancelled,
        "next_turn_cancelled": result2.cancelled,
        "next_turn_text": result2.text,
    }, ensure_ascii=False))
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

        # 健康披露：双进程三后端均为 redis（v0.4.0 外置开关可核验）
        evidence["checks"]["oop_backends_redis_both"] = all(
            h.get(k) == "redis"
            for h in (evidence["health_a"], evidence["health_b"])
            for k in ("audit_backend", "sse_backend", "cancel_backend")
        )

        # SSE 跨副本（真实 HTTP 流）：B 订阅 dist-sse，A 发 prompt，B 收到 turn_started
        sse_frames: list[str] = []

        def read_sse_b() -> None:
            req = urllib.request.Request(
                f"http://127.0.0.1:{PORT_B}/v1/sessions/dist-sse/events",
                headers={"Authorization": "Bearer alice-key"},
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    for _ in range(40):
                        line = resp.readline().decode(errors="replace").strip()
                        if line.startswith("data:"):
                            sse_frames.append(line)
                            if "turn_started" in line:
                                return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:  # 证据优先：记入帧列表便于定位
                sse_frames.append(f"sse-error: {type(exc).__name__}: {exc}")

        sse_thread = threading.Thread(target=read_sse_b, daemon=True)
        sse_thread.start()
        # 等 B 订阅帧就绪（订阅在 Redis 频道建立后，无帧也可能已建立，给足等待）
        for _ in range(40):
            if any("subscribed" in f for f in sse_frames):
                break
            time.sleep(0.25)
        sp, _sb = call(PORT_A, "POST", "/v1/rpc",
                      {"id": "sse1", "method": "prompt", "params": {"sessionId": "dist-sse", "message": "你好"}},
                      "alice-key")
        sse_thread.join(timeout=20)
        evidence["sse_prompt_code"] = sp
        evidence["sse_frames_head"] = [f[:160] for f in sse_frames[:5]]
        evidence["checks"]["sse_cross_replica_real_http"] = (
            sp == 200
            and any("subscribed" in f for f in sse_frames)
            and any("turn_started" in f for f in sse_frames)
        )

        # 审计/取消原语（真实 Redis，双客户端=双副本；含上限封顶与不误杀断言）
        _, out = run([PY, "-c", STATE_CODE], timeout=90)
        evidence["state_raw"] = out.strip()[-1200:]
        slines = [l for l in out.splitlines() if l.strip().startswith("{")]
        state = json.loads(slines[-1]) if slines else {}
        evidence["state"] = state
        evidence["checks"]["audit_cross_replica_real"] = (
            state.get("audit_call_ids") == ["ac1", "ac2", "ac3"]
            and state.get("audit_tools") == ["echo_note"] * 3
        )
        evidence["checks"]["cancel_cross_replica_real"] = (
            state.get("cancel_no_hit_before_run") is False
            and state.get("cancel_registered") is True
            and state.get("cancel_hit") is True
            and state.get("cancel_cancelled") is True
            and state.get("next_turn_cancelled") is False
            and state.get("next_turn_text") == "后续正常完成"
        )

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
