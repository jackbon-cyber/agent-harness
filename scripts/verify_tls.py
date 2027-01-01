# scripts/verify_tls.py
"""原生 HTTPS 验证（E4）：cryptography 生成自签证书，uvicorn TLS 启动，httpx verify=False 握手 /health。证据 docs/evidence/tls.json"""
import json
import os
import subprocess
import time

ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY=os.path.join(ROOT,".venv","Scripts","python.exe")
def gen_cert(cert,key):
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    k=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,"localhost")])
    certb=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
      .serial_number(x509.random_serial_number())
      .not_valid_before(datetime.datetime.now(datetime.UTC)-datetime.timedelta(days=1))
      .not_valid_after(datetime.datetime.now(datetime.UTC)+datetime.timedelta(days=365))
      .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),x509.IPAddress(__import__("ipaddress").IPv4Address("127.0.0.1"))]),critical=False)
      .sign(k,hashes.SHA256()))
    with open(key,"wb") as fh:
        fh.write(k.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.TraditionalOpenSSL,serialization.NoEncryption()))
    with open(cert,"wb") as fh:
        fh.write(certb.public_bytes(serialization.Encoding.PEM))
def main():
    import httpx
    d=os.path.join(ROOT,".verify-tls"); os.makedirs(d,exist_ok=True)
    cert=os.path.join(d,"cert.pem"); key=os.path.join(d,"key.pem"); gen_cert(cert,key)
    env=dict(os.environ); env.update({"AGENT_HARNESS_PORT":"18093","AGENT_HARNESS_DATA_DIR":os.path.join(ROOT,".verify-tls-data"),"AGENT_TLS_CERT_FILE":cert,"AGENT_TLS_KEY_FILE":key,"AGENT_HARNESS_API_TOKEN":"tls-token"})
    proc=subprocess.Popen([PY,"-m","agent_harness.server"],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
    ev={"checks":{}}
    try:
        ok=False
        for _ in range(60):
            try:
                with httpx.Client(verify=False,timeout=3) as c:
                    r=c.get("https://127.0.0.1:18093/health")
                if r.status_code==200: ok=True; break
            except Exception: time.sleep(0.5)  # noqa: BLE001 - 就绪轮询，失败即重试
        assert ok,"https server not ready"
        with httpx.Client(verify=False,timeout=10) as c:
            r=c.get("https://127.0.0.1:18093/health"); body=r.json()
            r401=c.post("https://127.0.0.1:18093/v1/rpc",json={"id":"1","method":"health","params":{}})
            rm=c.get("https://127.0.0.1:18093/v1/me",headers={"Authorization":"Bearer tls-token"})
        ev["health"]=body; ev["checks"]["tls_handshake_200"]=r.status_code==200
        ev["checks"]["tls_enabled_disclosed"]=body.get("tls_enabled") is True
        ev["checks"]["auth_over_tls_401"]=r401.status_code==401
        ev["checks"]["me_over_tls"]=rm.status_code==200
        ev["all_passed"]=all(ev["checks"].values())
        out=os.path.join(ROOT,"docs","evidence","tls.json"); os.makedirs(os.path.dirname(out),exist_ok=True)
        with open(out,"w",encoding="utf-8") as fh:
            fh.write(json.dumps(ev,ensure_ascii=False,indent=2))
        print(json.dumps(ev,ensure_ascii=False,indent=2)); assert ev["all_passed"]; print("TLS PASS")
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill()
if __name__=="__main__": main()
