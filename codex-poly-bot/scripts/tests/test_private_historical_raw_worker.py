"""Actual signed private transport and immutable archived synthetic rows only."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, NoEncryption, load_pem_private_key
import jwt

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from private_historical_raw_protocol import (AUDIENCE,TOKEN_TYPE,ROLE,PLAN_SCHEMA,UNAVAILABLE,MAX_RESULT_BYTES,
    PrivateGrantVerifier,PrivateRawClient,PrivateRawUnavailable,canonical,digest,parse,validate_plan,native_row,tier)
from private_historical_raw_worker import FileGrantCatalog,PrivateRawWorker,write_private_result
from historical_archive_service import Storage,S3ExactVersionReader
from test_cold_scanner_tier import row,archive

ISSUER='https://fixture.invalid/private-issuer'
TENANT='synthetic-tenant'
SUBJECT='synthetic-linked-subject'


def pem_public(key):return key.public_key().public_bytes(Encoding.PEM,PublicFormat.SubjectPublicKeyInfo)
def pem_private(key):return key.private_bytes(Encoding.PEM,PrivateFormat.PKCS8,NoEncryption())


class PrivateRawWorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.authority=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        cls.response=ed25519.Ed25519PrivateKey.generate()
        cls.other_response=ed25519.Ed25519PrivateKey.generate()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='private-raw-fixture-');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.catalog_path=self.root/'catalog.json'
        self.catalog=FileGrantCatalog(self.catalog_path)
        days=[date(2000,1,1),date(2000,1,2)]
        self.all_rows=[row(i+100*j,day,f'synthetic-body-{j}-{i}') for j,day in enumerate(days) for i in range(1,4)]
        self.selected=[self.all_rows[4]['id'],self.all_rows[1]['id']]
        self.objects={};self.parts=[];self.factory_calls=0;self.fetch_calls=[];self.revoke_on_fetch=False
        for day in days:
            rs=[r for r in self.all_rows if r['created_at'].date()==day]
            store,pointer=archive(rs,day);self.objects.update(store.objects)
            compact=tier.prepare_partition(pointer,store.fetch,[r['id'] for r in rs],rs)
            selected=[i for i in self.selected if i in {r['id'] for r in rs}]
            self.parts.append(dict(pointer=pointer,compact=compact,selected_ids=selected))
        self.plan=dict(schema=PLAN_SCHEMA,scope=dict(request_id=str(uuid4()),subject=SUBJECT,purpose='pipeline-detail',environment='production',run_id='synthetic-run',record_ids=sorted(self.selected+['synthetic-other-table-id']),limit=1000,dataset='scanner_candidates'),tenant=TENANT,grant_id=str(uuid4()),catalog_revision='a'*64,expires_at=int(time.time())+45,selected_ids=self.selected.copy(),partitions=self.parts)
        self.publish(self.plan)
        self.verifier=PrivateGrantVerifier(issuer=ISSUER,public_key=pem_public(self.authority))
        self.worker=PrivateRawWorker(verifier=self.verifier,lookup_plan=self.catalog.lookup,fetch_factory=self.factory,response_key=self.response)

    def publish(self,plan=None):
        data={'schema':'private-raw-grant-catalog/v1','plans':{plan['grant_id']:plan} if plan else {}}
        tmp=self.catalog_path.with_suffix('.tmp');tmp.write_bytes(canonical(data));tmp.replace(self.catalog_path)

    @contextmanager
    def factory(self,deadline):
        self.factory_calls+=1
        def fetch(key,version,bound):
            self.fetch_calls.append((key,version,bound));data=self.objects[(key,version)]
            if self.revoke_on_fetch:self.publish(None)
            return data
        yield fetch

    def claims(self,plan=None):
        p=plan or self.plan;s=p['scope'];now=int(time.time())
        return dict(iss=ISSUER,aud=AUDIENCE,sub=s['subject'],tenant=p['tenant'],iat=now,nbf=now,exp=p['expires_at'],jti=str(uuid4()),role=ROLE,environment=s['environment'],purpose=s['purpose'],request_id=s['request_id'],grant_id=p['grant_id'],catalog_revision=p['catalog_revision'],scope_sha256=digest(s),plan_sha256=digest(p))

    def token(self,plan=None,changes=None,typ=TOKEN_TYPE,key=None):
        claims=self.claims(plan);claims.update(changes or {})
        return jwt.encode(claims,key or self.authority,algorithm='RS256',headers={'typ':typ})

    def grant(self,plan=None):
        p=plan or self.plan;s=p['scope'];scope=SimpleNamespace(**{**s,'environment':SimpleNamespace(value=s['environment']),'record_ids':frozenset(s['record_ids']) if s['record_ids'] is not None else None})
        return SimpleNamespace(scope=scope,catalog_revision=p['catalog_revision'],grant_id=p['grant_id'],expires_at=datetime.fromtimestamp(p['expires_at'],UTC))

    def client(self,transport=None,key=None):
        return PrivateRawClient(response_public_key=pem_public(key or self.response),transport=transport or self.worker.handle)

    def read(self,client=None,plan=None,token=None,ids=None,tenant=TENANT):
        p=plan or self.plan
        return (client or self.client()).read(grant=self.grant(p),tenant=tenant,plan_sha256=digest(p),expected_ids=ids if ids is not None else p['selected_ids'],token=token or self.token(p))

    def assert_deny_before_fetch(self,token):
        counts=(self.factory_calls,len(self.fetch_calls))
        self.assertEqual(self.worker.handle(token),UNAVAILABLE)
        self.assertEqual((self.factory_calls,len(self.fetch_calls)),counts)

    def test_exact_selected_native_rows_and_separate_signed_result(self):
        actual=self.read();expected={r['id']:native_row(r) for r in self.all_rows}
        self.assertEqual(actual,[expected[i] for i in self.selected]);self.assertEqual(len(self.fetch_calls),4)
        wire=self.worker.handle(self.token());self.assertNotEqual(wire,UNAVAILABLE)
        result=parse(wire,MAX_RESULT_BYTES)['payload'];self.assertEqual([r['id'] for r in result['records']],self.selected)
        self.assertNotIn('object_key',wire.decode());self.assertNotIn('source_payload',canonical(self.plan).decode())
        for r in self.all_rows:
            if r['id'] not in self.selected:self.assertNotIn(json.loads(r['source_payload'])['market'],wire.decode())
        self.assertEqual(self.factory_calls,2)

    def test_explorer_exact_bounded_scope(self):
        p=deepcopy(self.plan);p['scope'].update(purpose='explorer',record_ids=None,run_id=None,limit=2);self.publish(p)
        self.assertEqual([r['id'] for r in self.read(plan=p)],self.selected)

    def test_wrong_signature_role_audience_issuer_purpose_subject_tenant_environment_revision_scope(self):
        for changes in ({'aud':'niles-historical-display'}, {'iss':'https://other.invalid'}, {'role':'historical-reader'}, {'purpose':'scenario'}, {'sub':'other'}, {'tenant':'other'}, {'environment':'development'}, {'catalog_revision':'b'*64}, {'scope_sha256':'b'*64}, {'plan_sha256':'b'*64}, {'request_id':str(uuid4())}, {'grant_id':str(uuid4())}, {'jti':'invalid'}, {'unknown':'extra'}):
            with self.subTest(changes=changes):self.assert_deny_before_fetch(self.token(changes=changes))
        self.assert_deny_before_fetch(self.token(typ='JWT'))
        self.assert_deny_before_fetch(self.token(key=rsa.generate_private_key(public_exponent=65537,key_size=2048)))
        self.assert_deny_before_fetch('bad-token')

    def test_expiry_and_not_yet_valid_and_long_ttl(self):
        now=int(time.time())
        for changes in ({'iat':now-2,'nbf':now-2,'exp':now-1},{'iat':now+10,'nbf':now+10,'exp':now+20},{'exp':now+61},{'exp':float(now+45)}):
            with self.subTest(changes=changes):self.assert_deny_before_fetch(self.token(changes=changes))

    def test_plan_missing_or_mutated_before_read(self):
        token=self.token();self.publish(None);self.assert_deny_before_fetch(token)
        p=deepcopy(self.plan);p['selected_ids'].reverse();self.publish(p);self.assert_deny_before_fetch(token)

    def test_signed_invalid_plan_does_not_select_outside_scope(self):
        p=deepcopy(self.plan);p['scope']['record_ids']=[self.selected[0]];self.publish(p);self.assert_deny_before_fetch(self.token(p))
        p=deepcopy(self.plan);p['partitions'][0]['selected_ids']=[self.selected[0]];self.publish(p);self.assert_deny_before_fetch(self.token(p))
        p=deepcopy(self.plan);p['partitions'][0]['compact']['rows'][0]['source_payload']='synthetic extra field';self.publish(p);self.assert_deny_before_fetch(self.token(p))
        p=deepcopy(self.plan);p['scope']['limit']=1001;self.publish(p);self.assert_deny_before_fetch(self.token(p))

    def test_catalog_revoked_during_storage_read_no_partial_response(self):
        self.revoke_on_fetch=True;self.assertEqual(self.worker.handle(self.token()),UNAVAILABLE);self.assertGreater(len(self.fetch_calls),0)

    def test_grant_expires_during_read(self):
        token=self.token();clock=[time.time()]
        @contextmanager
        def factory(deadline):
            def fetch(key,version,bound):
                clock[0]=self.plan['expires_at']+1
                return self.objects[(key,version)]
            yield fetch
        worker=PrivateRawWorker(verifier=self.verifier,lookup_plan=self.catalog.lookup,fetch_factory=factory,response_key=self.response)
        with patch('private_historical_raw_protocol.time',side_effect=lambda:clock[0]):self.assertEqual(worker.handle(token),UNAVAILABLE)

    def test_missing_or_corrupt_object_and_compact_digest_fail_closed(self):
        key=next(k for k in self.objects if k[0].endswith('.parquet'));original=self.objects.pop(key)
        self.assertEqual(self.worker.handle(self.token()),UNAVAILABLE)
        self.objects[key]=b'corrupt synthetic parquet';self.assertEqual(self.worker.handle(self.token()),UNAVAILABLE)
        self.objects[key]=original
        p=deepcopy(self.plan);p['partitions'][0]['compact']['rows'][0]['full_row_sha256']='b'*64;self.publish(p)
        self.assertEqual(self.worker.handle(self.token(p)),UNAVAILABLE)

    def test_wrong_selected_response_or_key_or_tampered_result_denied(self):
        with self.assertRaises(PrivateRawUnavailable):self.read(client=self.client(key=self.other_response))
        with self.assertRaises(PrivateRawUnavailable):self.read(ids=self.selected[::-1])
        with self.assertRaises(PrivateRawUnavailable):self.read(tenant='other-tenant')
        def tamper(token):
            wire=parse(self.worker.handle(token),MAX_RESULT_BYTES);wire['payload']['records'][0]['display_name']='synthetic tampering';return canonical(wire)
        with self.assertRaises(PrivateRawUnavailable):self.read(client=self.client(transport=tamper))
        with self.assertRaises(PrivateRawUnavailable):self.read(client=self.client(transport=lambda _: b'x'*(MAX_RESULT_BYTES+1)))
        with self.assertRaises(PrivateRawUnavailable):self.read(client=self.client(transport=lambda _: UNAVAILABLE))

    def test_cross_grant_replay_and_revocation_after_signing(self):
        original_token=self.token(); original_plan=deepcopy(self.plan)
        other=deepcopy(self.plan);other['scope']['request_id']=str(uuid4());other['grant_id']=str(uuid4());self.publish(other)
        other_wire=self.worker.handle(self.token(other));self.assertNotEqual(other_wire,UNAVAILABLE)
        with self.assertRaises(PrivateRawUnavailable):self.read(client=self.client(transport=lambda _:other_wire),plan=original_plan,token=original_token)
        self.publish(self.plan)
        from private_historical_raw_protocol import signed_result as original_sign
        def sign_then_revoke(*args):
            wire=original_sign(*args);self.publish(None);return wire
        with patch('private_historical_raw_worker.signed_result',side_effect=sign_then_revoke):
            self.assertEqual(self.worker.handle(original_token),UNAVAILABLE)

    def test_actual_sdk_exact_version_owner_and_no_listing(self):
        import boto3
        from botocore.config import Config
        from botocore.response import StreamingBody
        from botocore.stub import Stubber
        storage=Storage('synthetic-fixture-bucket','000000000000','us-east-1')
        client=boto3.client('s3',region_name=storage.region,aws_access_key_id='synthetic-only',aws_secret_access_key='synthetic-only',config=Config(connect_timeout=2,read_timeout=2,retries={'total_max_attempts':1},ignore_configured_endpoint_urls=True,proxies={}))
        with Stubber(client) as stub:
            for part in self.parts:
                p=part['pointer']; manifest=self.objects[p['key'],p['version_id']]
                ordered=[(p['key'],p['version_id'])]+[(r['key'],r['version_id']) for r in json.loads(manifest)['parts']]
                for key,version in ordered:
                    data=self.objects[key,version]
                    args=dict(Bucket=storage.bucket,ExpectedBucketOwner=storage.owner,Key=key,VersionId=version)
                    meta=dict(VersionId=version,ContentLength=len(data),ServerSideEncryption='AES256')
                    stub.add_response('head_object',meta,args)
                    stub.add_response('get_object',dict(meta,Body=StreamingBody(BytesIO(data),len(data))),args)
            @contextmanager
            def factory(deadline):yield S3ExactVersionReader(client,storage,deadline=deadline).fetch
            worker=PrivateRawWorker(verifier=self.verifier,lookup_plan=self.catalog.lookup,fetch_factory=factory,response_key=self.response)
            self.assertEqual([r['id'] for r in self.read(client=self.client(transport=worker.handle))],self.selected)
            stub.assert_no_pending_responses()
        client.close()

    def test_private_result_channel_does_not_allow_stdout_or_stderr(self):
        for fd in (0,1,2):
            with self.subTest(fd=fd),self.assertRaises(PrivateRawUnavailable):write_private_result(fd,b'synthetic')
        with tempfile.TemporaryFile() as out:
            write_private_result(out.fileno(),b'synthetic private result')
            out.seek(0);self.assertEqual(out.read(),b'synthetic private result')

    def test_separate_private_subprocess_signed_wire(self):
        # The subprocess reads only synthetic catalog and fixture files; the
        # issuer private key stays in this process. The real worker entry is
        # never invoked with fake AWS credentials or network.
        (self.root/'issuer.pem').write_bytes(pem_public(self.authority));(self.root/'response.pem').write_bytes(pem_private(self.response))
        values=[]
        for (key,version),data in self.objects.items():
            filename=f'obj-{len(values)}';(self.root/filename).write_bytes(data);values.append(dict(key=key,version=version,file=filename))
        (self.root/'objects.json').write_bytes(canonical(values))
        def transport(token):
            with tempfile.TemporaryFile() as out:
                proc=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--synthetic-worker',str(self.root),str(out.fileno())],input=token.encode('ascii'),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,pass_fds=(out.fileno(),),timeout=12,check=True)
                require_code=proc.returncode==0 and proc.stdout==b''
                out.seek(0);data=out.read(MAX_RESULT_BYTES+1)
                if not require_code or len(data)>MAX_RESULT_BYTES:raise PrivateRawUnavailable()
                return data
        self.assertEqual([r['id'] for r in self.read(client=self.client(transport=transport))],self.selected)


def fixture_server(root,fd):
    root=Path(root);verifier=PrivateGrantVerifier(issuer=ISSUER,public_key=(root/'issuer.pem').read_bytes())
    response=load_pem_private_key((root/'response.pem').read_bytes(),password=None)
    files={(x['key'],x['version']):x['file'] for x in json.loads((root/'objects.json').read_text())}
    @contextmanager
    def fetch_factory(deadline):
        def fetch(key,version,bound):
            with (root/files[key,version]).open('rb') as f:return f.read(bound+1)
        yield fetch
    worker=PrivateRawWorker(verifier=verifier,lookup_plan=FileGrantCatalog(root/'catalog.json').lookup,fetch_factory=fetch_factory,response_key=response)
    write_private_result(int(fd),worker.handle(sys.stdin.buffer.read(16385).decode('ascii')))

if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--synthetic-worker':fixture_server(sys.argv[2],sys.argv[3])
    else:unittest.main()
