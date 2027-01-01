# scripts/e2e_http.py
"""真实 HTTP 端到端：拉起 uvicorn 子进程，走 /health、/v1/rpc、/ 前端。"""
import json
import os
import subprocess
import time
import urllib.request

PORT = 18090
BASE = f"http://127.0.0.1:{PORT}"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.status, resp.read().decode()


def main():
    env = dict(os.environ)
    env["AGENT_HARNESS_PORT"] = str(PORT)
    env["AGENT_HARNESS_DATA_DIR"] = os.path.join(ROOT, ".e2e-data")
    py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    proc = subprocess.Popen([py, "-m", "agent_harness.server"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        ok = False
        for _ in range(40):
            try:
                s, b = req("GET", "/health")
                if s == 200:
                    print("HEALTH", b)
                    ok = True
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.5)
        assert ok, "server did not become healthy"
        s, b = req("POST", "/v1/rpc", {"id": "e1", "method": "prompt",
                                       "params": {"sessionId": "e2e-1", "message": "你好"}})
        print("RPC", s, b)
        assert s == 200 and "result" in b
        _, b2 = req("GET", "/v1/sessions")
        print("SESSIONS", b2)
        assert "e2e-1" in b2
        s3, b3 = req("GET", "/")
        assert s3 == 200 and "Agent Harness" in b3
        print("FRONTEND ok")
        print("E2E PASS")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
