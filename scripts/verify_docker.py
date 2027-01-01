# scripts/verify_docker.py
"""Docker 构建冒烟实测：build 镜像（含 redis/otel extras）→ run → /health + / + /metrics 直方图。证据 docs/evidence/docker-smoke.json"""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def run(cmd,timeout=600):
    r=subprocess.run(cmd,cwd=ROOT,capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=timeout,check=False)
    return r.returncode,(r.stdout or "")+(r.stderr or "")
def main():
    ev={"checks":{}}
    pip_index=os.environ.get("PIP_INDEX_URL","https://pypi.org/simple")
    code,out=run(["docker","build","-t","agent-harness:0.4.0","--build-arg",f"PIP_INDEX_URL={pip_index}","."],timeout=900)
    ev["build_exit"]=code; ev["build_tail"]=out.strip().splitlines()[-5:]
    ev["checks"]["build_ok"]=code==0
    assert code==0,out[-2000:]
    code,img=run(["docker","inspect","--format","{{.Id}}","agent-harness:0.4.0"])
    ev["image_id"]=img.strip(); ev["checks"]["image_present"]=bool(ev["image_id"])
    subprocess.run(["docker","rm","-f","ah-smoke"],capture_output=True,check=False)
    code,out=run(["docker","run","-d","--rm","--name","ah-smoke","-e","AGENT_HARNESS_API_TOKEN=docker-token","-p","18092:8090","agent-harness:0.4.0"])
    try:
        health=None
        for _ in range(60):
            try:
                with urllib.request.urlopen("http://127.0.0.1:18092/health",timeout=3) as r: health=json.loads(r.read().decode()); break
            except (OSError, urllib.error.URLError): time.sleep(1)
        ev["health"]=health; ev["checks"]["health_ok"]=bool(health and health.get("status")=="ok")
        ev["checks"]["auth_mode"]=health.get("auth_mode") if health else None
        with urllib.request.urlopen("http://127.0.0.1:18092/",timeout=10) as r: idx=r.read().decode()
        ev["checks"]["frontend_ok"]="Agent Harness" in idx
        req=urllib.request.Request("http://127.0.0.1:18092/metrics",headers={"Authorization":"Bearer docker-token"})
        with urllib.request.urlopen(req,timeout=10) as r: metrics=r.read().decode()
        ev["checks"]["metrics_ok"]="agent_harness" in metrics
        # 容器内 redis/otel extras 可导入
        code,out=run(["docker","exec","ah-smoke","python","-c","import redis; from opentelemetry import trace; print('extras-ok')"])
        ev["checks"]["extras_in_image"]="extras-ok" in out; ev["extras_out"]=out.strip()[-200:]
        ev["all_passed"]=all(v is True for k,v in ev["checks"].items() if isinstance(v,bool))
        outp=os.path.join(ROOT,"docs","evidence","docker-smoke.json"); os.makedirs(os.path.dirname(outp),exist_ok=True)
        with open(outp,"w",encoding="utf-8") as fh:
            fh.write(json.dumps(ev,ensure_ascii=False,indent=2))
        print(json.dumps({"checks":ev["checks"],"image_id":ev["image_id"],"health":health},ensure_ascii=False,indent=2))
        assert ev["all_passed"],ev["checks"]; print("DOCKER SMOKE PASS")
    finally:
        subprocess.run(["docker","rm","-f","ah-smoke"],capture_output=True,check=False)
if __name__=="__main__": main()
