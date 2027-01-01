# scripts/verify_redis_real.py
"""真实 Redis 跨进程验证（U1）：Docker redis:7-alpine + 两进程读写同一会话。
写入进程 append 事件后退出，新进程读取并 events_to_messages 恢复配对历史。
证据落盘 docs/evidence/redis-real.json（无密钥）。"""
import json
import os
import subprocess
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
REDIS_PORT = 16379
WRITE_CODE = r'''
import asyncio, sys
sys.path.insert(0, ".")
from agent_harness.config import Settings
from agent_harness.model import FakeModel, ModelResponse
from agent_harness.server import build_registry
from agent_harness.runtime import AgentRuntime
from agent_harness.storage import RedisSessionStore
from agent_harness.messages import ToolCall
async def main():
    store = RedisSessionStore.from_url("redis://127.0.0.1:16379/0", prefix="verify-redis")
    s = Settings(max_rounds=4)
    model = FakeModel([ModelResponse(text="", tool_calls=[ToolCall("c1","get_current_time",{})]), ModelResponse(text="已记住：小明")])
    rt = AgentRuntime(settings=s, model=model, registry=build_registry(s), store=store)
    await rt.run_turn("redis-real-1", "我叫小明，请记住，并调用工具确认时间")
    print("WRITE_OK")
asyncio.run(main())
'''
READ_CODE = r'''
import asyncio, sys, json
sys.path.insert(0, ".")
from agent_harness.storage import RedisSessionStore
from agent_harness.session import events_to_messages
from agent_harness.messages import validate_pairing
async def main():
    store = RedisSessionStore.from_url("redis://127.0.0.1:16379/0", prefix="verify-redis")
    events = await store.read_events("redis-real-1")
    msgs, incomplete = events_to_messages(events)
    sessions = await store.list_sessions()
    print(json.dumps({"events":[e.type for e in events],"sessions":sessions,"messages":[{"role":m.role,"content":m.content[:80]} for m in msgs],"unpaired":validate_pairing(msgs),"incomplete":incomplete}, ensure_ascii=False))
asyncio.run(main())
'''
def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
    return r.returncode, (r.stdout or "") + (r.stderr or "")
def main():
    evidence = {"checks": {}}
    subprocess.run(["docker","rm","-f","ah-redis-verify"], capture_output=True, check=False)
    _code, out = run(["docker","run","-d","--rm","--name","ah-redis-verify","-p",f"{REDIS_PORT}:6379","redis:7-alpine"])
    evidence["docker_run"] = out.strip()[-120:]
    try:
        time.sleep(2)
        _code, out = run([PY,"-c",WRITE_CODE])
        evidence["write"] = out.strip()[-300:]
        evidence["checks"]["write_ok"] = "WRITE_OK" in out
        _code, out = run([PY,"-c",READ_CODE])
        evidence["read_raw"] = out.strip()[-500:]
        lines = [l for l in out.splitlines() if l.strip().startswith("{")]
        data = json.loads(lines[-1]) if lines else {}
        evidence["read"] = data
        evidence["checks"]["cross_process_read"] = "redis-real-1" in data.get("sessions",[])
        evidence["checks"]["events_complete"] = all(t in data.get("events",[]) for t in ["turn_started","user_message","assistant_message","tool_result","turn_completed"])
        evidence["checks"]["pairing_ok"] = data.get("unpaired")==[]
        evidence["checks"]["memory_content_recovered"] = any("小明" in m.get("content","") for m in data.get("messages",[]))
        evidence["all_passed"] = all(evidence["checks"].values())
        outdir=os.path.join(ROOT,"docs","evidence"); os.makedirs(outdir,exist_ok=True)
        with open(os.path.join(outdir,"redis-real.json"),"w",encoding="utf-8") as fh: json.dump(evidence,fh,ensure_ascii=False,indent=2)
        print(json.dumps(evidence,ensure_ascii=False,indent=2))
        assert evidence["all_passed"], evidence["checks"]
        print("REDIS REAL PASS")
    finally:
        subprocess.run(["docker","rm","-f","ah-redis-verify"], capture_output=True, check=False)
if __name__=="__main__": main()
