"""Real reader/service tests against strictly local versioned S3 SDK stubs."""
from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic, sleep, time
import unittest
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import historical_archive_service as service
from test_scanner_linked_display import fixture

STORAGE = service.Storage("synthetic-archive-test", "000000000000", "us-east-1")
ISSUER = "https://synthetic.invalid/identity"
AUDIENCE = "synthetic-history-display"
LABEL = "synthetic-group"


class Body(BytesIO):
    def __init__(self, payload, oversized=False):
        super().__init__(payload)
        self.oversized = oversized
    def read(self, n=-1):
        return super().read(n+1 if self.oversized and n >= 0 else n)


class S3Stub:
    """No SDK or network; the real adapter must issue only exact HEAD/GET."""
    def __init__(self, objects):
        self.objects = objects
        self.calls = []
        self.bodies = []
        self.head_overrides = {}
        self.get_overrides = {}
        self.payload_override = None
        self.oversized = False

    def args(self, op, kwargs):
        assert set(kwargs) == {"Bucket", "ExpectedBucketOwner", "Key", "VersionId"}
        assert kwargs["Bucket"] == STORAGE.bucket and kwargs["ExpectedBucketOwner"] == STORAGE.owner
        assert service.ARCHIVE_KEY.fullmatch(kwargs["Key"])
        self.calls.append((op, kwargs))
        return self.objects[(kwargs["Key"], kwargs["VersionId"])]

    def head_object(self, **kwargs):
        b = self.args("HEAD", kwargs)
        return dict(VersionId=kwargs["VersionId"], ContentLength=len(b),
                    ServerSideEncryption="AES256", **{}) | self.head_overrides

    def get_object(self, **kwargs):
        b = self.args("GET", kwargs)
        body = Body(b if self.payload_override is None else self.payload_override,
                    oversized=self.oversized)
        self.bodies.append(body)
        return dict(VersionId=kwargs["VersionId"], ContentLength=len(b),
                    ServerSideEncryption="AES256", Body=body) | self.get_overrides


def group_fixture(count=2):
    args, store = fixture(count)
    group = dict(environment="production", grants=[{"subject":"fixture-owner","role":service.ROLE}],
                 record_ids=args["record_ids"], selected_days=args["selected_days"],
                 archived_ids=args["archived_ids"])
    return group, S3Stub(store.objects)


def use_reader(group, stub):
    reader = service.S3ExactVersionReader(stub, STORAGE, deadline=monotonic()+5)
    return service.read_archive_only(group.worker_payload(), reader.fetch)


class StorageAdapter(unittest.TestCase):
    def setUp(self):
        self.raw, self.stub = group_fixture()
        pointer = next(iter(self.raw["selected_days"].values()))
        self.key, self.version = pointer["key"], pointer["version_id"]
        self.data = self.stub.objects[(self.key, self.version)]

    def reader(self):
        return service.S3ExactVersionReader(self.stub, STORAGE, deadline=monotonic()+5)

    def test_exact_version_head_get_and_close(self):
        self.assertEqual(self.reader().fetch(self.key,self.version,len(self.data)), self.data)
        self.assertEqual([x[0] for x in self.stub.calls], ["HEAD", "GET"])
        for _, call in self.stub.calls:
            self.assertEqual(call["VersionId"], self.version)
        self.assertTrue(all(b.closed for b in self.stub.bodies))

    def test_denies_key_version_bound_before_fetch(self):
        for key, version, bound in [
            ("other/private.json",self.version,123), (self.key,"null",123),
            (self.key,"",123), (self.key,self.version,True),
            (self.key,self.version,service.MAX_OBJECT+1),
        ]:
            with self.subTest(key=key,version=version,bound=bound), self.assertRaises(service.Unavailable):
                self.reader().fetch(key,version,bound)
        self.assertEqual(self.stub.calls, [])

    def test_head_mismatch_or_oversize_never_gets(self):
        for override in [{"VersionId":"other"}, {"DeleteMarker":True},
                         {"ServerSideEncryption":"aws:kms"}, {"ContentLength":len(self.data)+1}]:
            self.stub.calls.clear()
            self.stub.head_overrides=override
            with self.subTest(override=override), self.assertRaises(service.Unavailable):
                self.reader().fetch(self.key,self.version,len(self.data))
            self.assertEqual([op for op,_ in self.stub.calls], ["HEAD"])

    def test_get_mismatch_short_or_extra_closes_and_fails(self):
        for overrides, payload, oversized in [
            ({"VersionId":"other"},None,False),
            ({"ContentLength":True},None,False),
            ({"ServerSideEncryption":None},None,False),
            ({},self.data[:-1],False), ({},self.data+b"more",False),
            ({},self.data+b"more",True),
        ]:
            self.stub.get_overrides, self.stub.payload_override, self.stub.oversized=overrides,payload,oversized
            with self.subTest(overrides=overrides), self.assertRaises(service.Unavailable):
                self.reader().fetch(self.key,self.version,len(self.data))
            self.assertTrue(self.stub.bodies[-1].closed)

    def test_deadline_before_head_between_head_and_get(self):
        with self.assertRaises(service.Unavailable):
            service.S3ExactVersionReader(self.stub,STORAGE,deadline=0,clock=lambda:1).fetch(self.key,self.version,len(self.data))
        self.assertFalse(self.stub.calls)
        ticks=iter([0,2])
        with self.assertRaises(service.Unavailable):
            service.S3ExactVersionReader(self.stub,STORAGE,deadline=1,clock=lambda:next(ticks)).fetch(self.key,self.version,len(self.data))
        self.assertEqual([op for op,_ in self.stub.calls],["HEAD"])

    def test_full_real_archive_adapter_minimizes_and_verifies_all(self):
        raw, stub=group_fixture(26)
        g=service.read_group(raw)
        r=service.validate_projection(use_reader(g,stub),g)
        self.assertEqual((r["status"],r["recordCount"],r["displayedCount"],r["omittedCount"]),("partial",26,25,1))
        self.assertEqual([x["id"] for x in r["records"]],raw["record_ids"][:25])
        self.assertTrue(all(x["source"]=="verified_archive" and set(x["record"])==set(service.display.DISPLAY_FIELDS) for x in r["records"]))
        self.assertTrue(all(x.closed for x in stub.bodies))
        part=next(k for k in stub.objects if k[0].endswith(".parquet"))
        stub.objects[part]=bytes(len(stub.objects[part]))
        self.assertEqual(use_reader(g,stub),service.display.unavailable())

    def test_catalog_id_and_pointer_mismatch_denied(self):
        raw, _=group_fixture()
        for bad in [dict(raw,record_ids=raw["record_ids"]*2),
                    dict(raw,archived_ids={}),
                    dict(raw,selected_days={}),
                    dict(raw,environment="development"),
                    dict(raw,grants=[{"role":"execute","subject":"fixture-owner"}])]:
            with self.subTest(),self.assertRaises(service.Unavailable):
                service.read_group(bad)


class Boundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        pub = cls.private.public_key().public_bytes(Encoding.PEM,PublicFormat.SubjectPublicKeyInfo)
        cls.auth=service.JwtAuthorizer(pub, ISSUER, AUDIENCE)

    def setUp(self):
        self.raw,self.stub=group_fixture()
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"catalog.json"
        self.write(self.raw)
        self.catalog=service.CatalogFile(self.path)
        self.g=self.catalog.group(LABEL)
        self.calls=[]
        def worker(group, storage):
            self.calls.append(group.revision)
            self.assertEqual(storage,STORAGE)
            return use_reader(group,self.stub)
        self.worker=worker
        self.api=service.Service(self.catalog,self.auth,STORAGE,worker=worker)
        self.http=TestClient(service.create_app(self.api))

    def tearDown(self):
        self.http.close()
        self.tmp.cleanup()

    def write(self, group):
        new=self.path.with_suffix(".new")
        new.write_bytes(service.canonical({"schema":"archive-display-catalog/v1","groups":{LABEL:group}}))
        new.replace(self.path)

    def token(self, **overrides):
        now=int(time())
        claims=dict(iss=ISSUER,aud=AUDIENCE,sub="fixture-owner",iat=now,nbf=now,exp=now+60,
                    jti="synthetic-unique-id",role=service.ROLE,environment="production",
                    purpose=service.PURPOSE)
        claims.update(overrides)
        return jwt.encode(claims,self.private,algorithm="RS256")

    def request(self, token=None, *, env="production", label=LABEL, revision=None, query=""):
        h={} if token=="" else {"Authorization":"Bearer "+(token or self.token())}
        return self.http.get(f"/history/{env}/{label}/{revision or self.g.revision}{query}",headers=h)

    def test_signed_real_http_complete_and_no_other_routes(self):
        response=self.request()
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers["cache-control"],"no-store")
        self.assertEqual(response.json()["status"],"complete")
        self.assertEqual(response.json()["records"][0]["id"],self.g.ids[0])
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.http.post(f"/history/production/{LABEL}/{self.g.revision}").status_code,405)
        self.assertEqual(self.http.get("/docs").status_code,404)

    def test_no_worker_for_invalid_auth_or_scope(self):
        now=int(time())
        for token in ("", "bad", self.token(sub="other"),self.token(role="execute"),
                      self.token(environment="development"),self.token(purpose="scenario"),
                      self.token(aud="other"),self.token(iss="https://other.invalid"),
                      self.token(iat=now-60,nbf=now-60,exp=now-1),
                      self.token(exp=now+3600)):
            with self.subTest(token=token[:10]):
                self.assertEqual(self.request(token).status_code,403)
        for kwargs in [{"env":"development"}, {"label":"other"}, {"revision":"0"*64},
                       {"query":"?object=private&record_ids=other"}]:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.request(**kwargs).status_code,403)
        self.assertEqual(self.calls,[])
        self.assertEqual(self.stub.calls,[])

    def test_catalog_replaced_and_token_expired_after_worker(self):
        def revoked(g, s):
            v=use_reader(g,self.stub)
            self.write(dict(self.raw,grants=[{"subject":"other","role":service.ROLE}]))
            return v
        self.api.worker=revoked
        r=self.request()
        self.assertEqual(r.status_code,403)
        self.assertEqual(r.json(),service.display.unavailable())
        self.write(self.raw)
        def expires(g,s):
            v=use_reader(g,self.stub)
            sleep(2)
            return v
        self.api.worker=expires
        now=int(time())
        r=self.request(self.token(iat=now,nbf=now,exp=now+2))
        self.assertEqual(r.status_code,403)
        self.assertEqual(r.json(),service.display.unavailable())

    def test_concurrency_gate(self):
        started,release=Event(),Event()
        ret=[]
        token=self.token()
        def slow(g,s):
            started.set()
            self.assertTrue(release.wait(5))
            return self.worker(g,s)
        self.api.worker=slow
        t=Thread(target=lambda:ret.append(self.api.read(token,"production",LABEL,self.g.revision)))
        t.start()
        self.assertTrue(started.wait(2))
        try:
            self.assertEqual(self.api.read(token,"production",LABEL,self.g.revision),
                             (200,service.display.unavailable()))
        finally:
            release.set()
            t.join(5)
        self.assertEqual(ret[0][1]["status"],"complete")
        self.assertEqual(len(self.calls),1)

    def test_worker_output_must_match_minimum_contract(self):
        valid=use_reader(self.g,self.stub)
        for field, val in [("source","hot"),("id",self.g.ids[-1]),
                           ("record",dict(valid["records"][0]["record"],metrics={}))]:
            value=deepcopy(valid);value["records"][0][field]=val
            with self.subTest(field=field):
                self.api.worker=lambda g,s:value
                self.assertEqual(self.request().json(),service.display.unavailable())
        value=deepcopy(valid);value["records"][0]["record"]["created_at"]="not-a-date"
        self.api.worker=lambda g,s:value
        self.assertEqual(self.request().json(),service.display.unavailable())

    def test_duplicate_catalog_keys_and_grant_change_fail_closed(self):
        self.path.write_text('{"schema":"archive-display-catalog/v1","schema":"other","groups":{}}')
        self.assertEqual(self.request().status_code,403)
        self.assertEqual(self.calls,[])


class WorkerBoundary(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"),"Linux OS-bounded worker")
    def test_actual_worker_rejects_invalid_inventory_before_sdk(self):
        env={"PATH":"/usr/bin:/bin","AWS_EC2_METADATA_DISABLED":"true",
             "AWS_CONFIG_FILE":"/dev/null","AWS_SHARED_CREDENTIALS_FILE":"/dev/null"}
        r=subprocess.run([sys.executable,str(HERE.parent/"historical_archive_worker.py")],
                         input=b'{"inventory":{}}',capture_output=True,env=env,timeout=4)
        self.assertEqual(r.returncode,0)
        self.assertEqual(json.loads(r.stdout),service.display.unavailable())

    @unittest.skipUnless(sys.platform.startswith("linux"),"Linux OS-bounded worker")
    def test_valid_archive_request_without_task_identity_fails_closed(self):
        g=service.read_group(group_fixture()[0])
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(service.bounded_worker(g,STORAGE),service.display.unavailable())

    def test_bounded_worker_excludes_secrets_and_endpoint_override(self):
        group=service.read_group(group_fixture()[0])
        seen={}
        def run(args,**kw):
            seen.update(kw)
            self.assertIn("historical_archive_worker.py",args[-1])
            kw["stdout"].write(service.canonical(service.display.unavailable()))
            return subprocess.CompletedProcess(args,0)
        with patch.dict(os.environ,{"AWS_ACCESS_KEY_ID":"synthetic-private",
                                    "AWS_SECRET_ACCESS_KEY":"synthetic-private",
                                    "AWS_ENDPOINT_URL":"https://synthetic.invalid",
                                    "OPENAI_API_KEY":"synthetic-private"},clear=True), patch.object(service.subprocess,"run",run):
            self.assertEqual(service.bounded_worker(group,STORAGE),service.display.unavailable())
        self.assertNotIn("AWS_ACCESS_KEY_ID",seen["env"])
        self.assertNotIn("AWS_SECRET_ACCESS_KEY",seen["env"])
        self.assertNotIn("AWS_ENDPOINT_URL",seen["env"])
        self.assertNotIn("OPENAI_API_KEY",seen["env"])
        self.assertEqual(seen["timeout"],service.MAX_SECONDS)
        self.assertNotIn(b"fixture-owner",seen["input"])


if __name__=="__main__":
    unittest.main()
