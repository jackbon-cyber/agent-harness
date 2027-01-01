# scripts/load_test.py
"""阶梯压测基线（E3）：Fake 模型本地服务，并发梯度 5/20/50 打 /v1/rpc health + /health，
产出 docs/evidence/load-test.json（QPS、p95/p99、错误率、样本数）。"""
import concurrent.futures
import json
import os
import statistics
import subprocess
import time
import urllib.request

ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY=os.path.join(ROOT,".venv","Scripts","python.exe"); PORT=18094; BASE=f"http://127.0.0.1:{PORT}"
def one(i):
    t0=time.time()
    try:
        data=json.dumps({"id":str(i),"method":"health","params":{}}).encode()
        req=urllib.request.Request(BASE+"/v1/rpc",data=data,headers={"Content-Type":"application/json"},method="POST")
        with urllib.request.urlopen(req,timeout=30) as r: r.read()
        return (time.time()-t0)*1000, True
    except (OSError, urllib.error.URLError):
        return (time.time()-t0)*1000, False
def pct(xs,p): 
    xs=sorted(xs); return round(xs[min(len(xs)-1,int(len(xs)*p))],2) if xs else 0
def main():
    env=dict(os.environ); env.update({"AGENT_HARNESS_PORT":str(PORT),"AGENT_HARNESS_DATA_DIR":os.path.join(ROOT,".load-data"),"AGENT_RATE_LIMIT_PER_MINUTE":"100000"})
    proc=subprocess.Popen([PY,"-m","agent_harness.server"],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    levels=[]
    try:
        for _ in range(60):
            try:
                with urllib.request.urlopen(BASE+"/health",timeout=3) as r:
                    if r.status==200: break
            except (OSError, urllib.error.URLError): time.sleep(0.5)
        for conc,total in [(5,60),(20,200),(50,500)]:
            t0=time.time()
            with concurrent.futures.ThreadPoolExecutor(max_workers=conc) as ex:
                results=list(ex.map(one,range(total)))
            elapsed=time.time()-t0; lat=[x[0] for x in results]; oks=sum(1 for x in results if x[1])
            levels.append({"concurrency":conc,"requests":total,"elapsed_sec":round(elapsed,3),"qps":round(total/elapsed,2),"ok":oks,"errors":total-oks,"error_rate":round((total-oks)/total,4),"p50_ms":pct(lat,0.5),"p95_ms":pct(lat,0.95),"p99_ms":pct(lat,0.99),"max_ms":round(max(lat),2),"avg_ms":round(statistics.mean(lat),2)})
            print(levels[-1])
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill()
    ev={"generated_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"note":"FakeModel 本地基线（无 LLM 网络延时）；真实模型 QPS 受上游限流另测","levels":levels,"all_passed":all(l["errors"]==0 and l["requests"]>0 for l in levels)}
    out=os.path.join(ROOT,"docs","evidence","load-test.json"); os.makedirs(os.path.dirname(out),exist_ok=True)
    with open(out,"w",encoding="utf-8") as fh:
        fh.write(json.dumps(ev,ensure_ascii=False,indent=2))
    assert ev["all_passed"]; print("LOAD TEST PASS",out)
if __name__=="__main__": main()
