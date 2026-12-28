"""Test the actual Next Activity archive pages against the real reader service.
Only synthetic local fixtures, ephemeral credentials and loopback TLS.
"""
import base64
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from playwright.sync_api import sync_playwright
import uvicorn

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import historical_catalog_publisher as publisher
import historical_archive_service as service
from test_historical_archive_service import group_fixture, use_reader, STORAGE, ISSUER, AUDIENCE

ROOT = HERE.parents[1]


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def cookie(user, key):
    body = b64(json.dumps({"username":user,"issuedAt":int(time.time())}).encode())
    return body + "." + b64(hmac.new(key.encode(),body.encode(),hashlib.sha256).digest())


def main(output):
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="synthetic-actual-history-") as temp:
        t = Path(temp)
        group, stub = group_fixture(26)
        ids = group["record_ids"]
        inventory = {d: {"pointer":p,"verified_record_ids":[i for i in ids if group["archived_ids"][i] == d]}
                     for d,p in group["selected_days"].items()}
        pipeline = []
        labels = []
        for count, suffix in [(2, 1), (26, 2), (1, 3)]:
            run = f"11111111-1111-4111-8111-{suffix:012d}"
            step = f"22222222-2222-4222-8222-{suffix:012d}"
            pipeline.append({"run":{"id":run,"environment":"production","completedAt":"2026-01-01T00:00:00+00:00",
                                    "steps":[{"id":step,"key":"scanner","recordIds":ids[:count]}]},
                             "records":[{"stepKey":"scanner","recordIds":ids[:count],"recordCount":count}],
                             "reviewed_rejected_ids":ids[:count],"grants":group["grants"]})
            labels.append("run-"+run+"-scanner")
        catalog,index,_ = publisher.publish(pipelines=pipeline,inventory=inventory,now=datetime(2030,1,1,tzinfo=UTC))
        catalog_path, index_path = t/"catalog.json",t/"index.json"
        catalog_path.write_bytes(service.canonical(catalog))
        index_path.write_bytes(service.canonical(index))
        signing = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        key_path = t/"archive-only.pem"
        key_path.write_bytes(signing.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        calls=[]
        def worker(g, storage):
            calls.append(len(g.ids))
            if len(g.ids)==1:
                broken=deepcopy(stub)
                part=next(k for k in broken.objects if k[0].endswith(".parquet"))
                broken.objects[part]=bytes(len(broken.objects[part]))
                return use_reader(g,broken)
            return use_reader(g,stub)
        app=service.create_app(service.Service(service.CatalogFile(catalog_path),
            service.JwtAuthorizer(signing.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo), ISSUER,AUDIENCE),
            STORAGE,worker=worker))
        tls_key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,"localhost")])
        now=datetime.now(UTC)
        import ipaddress
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls_key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=2))
              .not_valid_after(now+timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
              .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),critical=False)
              .sign(tls_key,hashes.SHA256()))
        cert_path,tls_path=t/"tls-cert.pem",t/"tls-key.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        tls_path.write_bytes(tls_key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        reader_port, frontend_port = port(),port()
        server=uvicorn.Server(uvicorn.Config(app, host="127.0.0.1",port=reader_port,ssl_certfile=str(cert_path),ssl_keyfile=str(tls_path),access_log=False,log_level="error"))
        thread=threading.Thread(target=server.run,daemon=True);thread.start()
        session_key=secrets.token_hex(32)
        env={"PATH":os.environ["PATH"],"HOME":str(t),"NEXT_TELEMETRY_DISABLED":"1",
             "DASHBOARD_SESSION_SECRET":session_key,"DASHBOARD_ALLOWED_USERS":"fixture-owner,fixture-other",
             "NEXTAUTH_URL":f"http://127.0.0.1:{frontend_port}",
             "HISTORICAL_ARCHIVE_DISPLAY_ENABLED":"true","HISTORICAL_ARCHIVE_INDEX_FILE":str(index_path),
             "HISTORICAL_ARCHIVE_SIGNING_KEY_FILE":str(key_path),"HISTORICAL_ARCHIVE_READER_ORIGIN":f"https://127.0.0.1:{reader_port}/",
             "HISTORICAL_ARCHIVE_ISSUER":ISSUER,"HISTORICAL_ARCHIVE_AUDIENCE":AUDIENCE,
             "NODE_EXTRA_CA_CERTS":str(cert_path)}
        log=t/"next.log"
        with log.open("w+") as next_log:
            proc=subprocess.Popen(["node","node_modules/next/dist/bin/next","dev","--hostname","127.0.0.1","--port",str(frontend_port)],
                                  cwd=ROOT/"frontend",env=env,stdout=next_log,stderr=subprocess.STDOUT)
            try:
                deadline=time.monotonic()+90
                while time.monotonic()<deadline:
                    if proc.poll() is not None: raise RuntimeError("Next exited")
                    try:
                        with socket.create_connection(("127.0.0.1",frontend_port),timeout=.5): break
                    except OSError: time.sleep(.2)
                else: raise RuntimeError("Next did not listen")
                base=f"http://127.0.0.1:{frontend_port}"
                if os.environ.get("HISTORY_TEST_HTTP_ONLY") == "1":
                    import urllib.request
                    def get(path, user):
                        request=urllib.request.Request(base+path, headers={"Cookie":"codex_poly_bot_session="+cookie(user,session_key)})
                        with urllib.request.urlopen(request,timeout=90) as response:
                            return response.read().decode()
                    path="/dashboard/activity/archive"
                    assert "Archived scanner history" in get(path,"fixture-owner")
                    for label,status in zip(labels,["Complete","Partial display","Archived history unavailable"]):
                        assert status in get(path+"/"+label,"fixture-owner")
                    assert calls == [2,26,1], calls
                    assert "Archived history unavailable" in get(path+"/"+labels[0],"fixture-other")
                    assert calls == [2,26,1], calls
                    print("Actual Next rendered HTTP pages and TLS reader verified. Browser screenshots not checked.")
                    return
                with sync_playwright() as pw:
                    executable=os.environ.get("HISTORY_TEST_CHROMIUM_EXECUTABLE")
                    browser=pw.chromium.launch(executable_path=executable,headless=True,args=["--no-sandbox"])
                    context=browser.new_context(viewport={"width":1360,"height":800})
                    context.route("**/*",lambda r: r.continue_() if r.request.url.startswith(base+"/") else r.abort())
                    context.add_cookies([{"name":"codex_poly_bot_session","value":cookie("fixture-owner",session_key),"url":base}])
                    page=context.new_page()
                    prefix=base+"/dashboard/activity/archive"
                    page.goto(prefix,timeout=90000)
                    page.get_by_role("heading",name="Archived scanner history").wait_for()
                    assert page.get_by_role("link",name="Scanner run",exact=False).count()==3
                    for label,status,rows,screenshot in zip(labels,["Complete: verified 2","Partial display: verified 26","Archived history unavailable"],[2,25,0],["complete","partial","unavailable"]):
                        page.goto(prefix+"/"+label,timeout=90000)
                        page.get_by_text(status,exact=False).wait_for(timeout=30000)
                        assert page.locator("tbody tr").count()==rows
                        assert "verified_archive" not in page.locator("body").inner_text()
                        page.screenshot(path=str(output/f"actual-history-{screenshot}.png"),full_page=True)
                    assert calls == [2,26,1], calls
                    context.clear_cookies()
                    context.add_cookies([{"name":"codex_poly_bot_session","value":cookie("fixture-other",session_key),"url":base}])
                    page.goto(prefix+"/"+labels[0])
                    page.get_by_text("Archived history unavailable",exact=False).wait_for()
                    assert calls == [2,26,1], calls
                    browser.close()
                    print("Actual Next archive page: complete 2, partial 25/26, corrupt unavailable; unauthorized made no reader call.")
            except Exception:
                next_log.flush(); next_log.seek(0); print(next_log.read()[-8000:],file=sys.stderr)
                raise
            finally:
                proc.terminate()
                try: proc.wait(timeout=10)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                server.should_exit=True;thread.join(timeout=5)


if __name__=="__main__":
    main(Path(sys.argv[1]))
