#!/usr/bin/env python3
"""Signed worker through actual app routes and real PostgreSQL MVCC, synthetic only."""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
import json
import os
import subprocess
import tempfile
from time import time
from uuid import uuid4

import jwt
import psycopg
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from fastapi.testclient import TestClient

from check_historical_query_parity import FixtureSQL, app_fixture, stable, assert_unavailable
from check_cold_tier_postgres import Standalone
from test_private_historical_raw_worker import pem_public
from private_historical_page import AtomicGrantPublisher, SignedHistoricalPage, build_page, revision, snapshot
from private_historical_raw_protocol import AUDIENCE,TOKEN_TYPE,ROLE,PrivateGrantVerifier,PrivateRawClient,PrivateRawUnavailable,canonical,digest
from private_historical_raw_worker import FileGrantCatalog,PrivateRawWorker
from app.main import create_app
from app.services.historical_dashboard_read import HistoricalDashboardBoundary,HistoricalScannerReadGrant,HistoricalScannerReadScope
from app.domain import Environment


def verify():
    with tempfile.TemporaryDirectory(prefix='signed-actual-page-') as tmp:
        root=Path(tmp);pg=Standalone(root);sql=FixtureSQL(pg)
        pg.execute("CREATE SCHEMA shared; CREATE TABLE shared.scanner_candidates AS SELECT * FROM fixture_hot; ALTER TABLE shared.scanner_candidates ADD PRIMARY KEY(id);")
        # Unix socket only, private temporary directory, no TCP/network access.
        sock=root/'sock';sock.mkdir(mode=0o700)
        cmd=[str(pg.bin/'pg_ctl'),'-D',str(pg.data)]
        started=subprocess.run(cmd+['-l',str(root/'pg.log'),'-o',f"-c listen_addresses='' -k {sock} -c unix_socket_permissions=0700 -c max_connections=10",'-w','start'],capture_output=True,text=True,timeout=60)
        if started.returncode:raise RuntimeError('Synthetic PostgreSQL startup failed: '+started.stderr+' '+(root/'pg.log').read_text()[-1800:])
        def connect():return psycopg.connect(host=str(sock),dbname='postgres',connect_timeout=3)
        try:
            return check(sql,root,pg,connect)
        finally:
            subprocess.run(cmd+['-m','immediate','-w','stop'],check=True,capture_output=True,timeout=30)


def check(sql,root,pg,connect):
    app,state,service,client,headers=app_fixture(sql)
    original=state.rows
    # Baseline reads actual PostgreSQL using the same native shape; single-user
    # fixture cannot run alongside the server, so use a dedicated SQL connection.
    from private_historical_page import _projection
    from historical_scanner_read_compat import native_row,tier
    from psycopg.rows import dict_row
    def baseline(table_name,*,limit=None,before=None,newest_first=False,filters=None,ids=None):
        if table_name==service.SCANNER_CANDIDATES_TABLE and filters=={'environment':'production'} and newest_first and limit is not None:
            where=['environment=%s'];args=['production']
            if ids is not None:where.append('id=ANY(%s)');args.append(sorted(ids))
            if before is not None:where.append('(created_at,id)<(%s,%s)');args.extend(before)
            with connect() as conn,conn.cursor(row_factory=dict_row) as c:
                c.execute('SELECT '+_projection(tier.scanner.COLUMNS)+' FROM fixture_full WHERE '+' AND '.join(where)+' ORDER BY created_at DESC,id DESC LIMIT %s',(*args,limit))
                return [native_row(r) for r in c.fetchall()]
        return original(table_name,limit=limit,before=before,newest_first=newest_first,filters=filters,ids=ids)
    cases=[('/api/operations/runs/synthetic-run',None),('/api/operations/runs/synthetic-run',{'activity_stage':'promising'}),('/api/scenario/analyze',{'run_id':'synthetic-run','step_key':'scanner','prompt':'synthetic'}),('/api/data/query',{'query':'select * from scanner_candidates limit 5'}),('/api/data/query',{'query':"select id, display_name, source_payload.market, metrics.midpoint from scanner_candidates where status = 'rejected' order by created_at desc limit 12"}),('/api/data/query',{'query':'select sc.id, sc.source_payload.market, ro.id from scanner_candidates sc join reasoning_outputs ro on sc.id = ro.scanner_candidate_id limit 50'}),('/api/data/query',{'query':'select id from scanner_candidates order by created_at desc limit 1'})]
    state.rows=baseline
    expected=[stable(client.get(p,params=q,headers=headers)) for p,q in cases]
    state.rows=original
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048);response=ed25519.Ed25519PrivateKey.generate()
    tenant='synthetic-tenant';issuer='https://fixture.invalid/signed-page'
    path=root/'catalog.json';publisher=AtomicGrantPublisher(path);catalog=FileGrantCatalog(path)
    objects={};fetches=[];issued=[];flags={'denied':False,'revoked':False,'corrupt':False,'wrong_tenant':False,'stale':False,'missing_plan':False}
    for store,pointer in sql.stores.values():objects.update(store.objects)
    @contextmanager
    def factory(deadline):
        def fetch(k,v,bound):
            fetches.append((k,v))
            if flags['revoked']:publisher.revoke(issued[-1])
            data=objects[(k,v)]
            return b'corrupt' if flags['corrupt'] and k.endswith('.parquet') else data
        yield fetch
    worker=PrivateRawWorker(verifier=PrivateGrantVerifier(issuer=issuer,public_key=pem_public(key)),lookup_plan=catalog.lookup,fetch_factory=factory,response_key=response)
    def mint(plan):
        issued.append(plan['grant_id']);s=plan['scope'];now=int(time())
        assert 'source_payload' not in canonical(plan).decode()
        assert catalog.lookup(plan['grant_id'])==canonical(plan)
        if flags['missing_plan']:publisher.revoke(plan['grant_id'])
        return jwt.encode(dict(iss=issuer,aud=AUDIENCE,sub=s['subject'],tenant=plan['tenant'],iat=now,nbf=now,exp=plan['expires_at'],jti=str(uuid4()),role=ROLE,environment=s['environment'],purpose=s['purpose'],request_id=s['request_id'],grant_id=plan['grant_id'],catalog_revision=plan['catalog_revision'],scope_sha256=digest(s),plan_sha256=digest(plan)),key,algorithm='RS256',headers={'typ':TOKEN_TYPE})
    signed_client=PrivateRawClient(response_public_key=pem_public(response),transport=worker.handle)
    def issue(scope):
        assert scope.subject=='fixture' and scope.environment is Environment.PRODUCTION
        with snapshot(connect) as c:rev=revision(c)
        return HistoricalScannerReadGrant(scope,'0'*64 if flags['stale'] else rev,str(uuid4()),datetime.now(UTC).replace(microsecond=0)+timedelta(seconds=45))
    def policy(grant,ids):
        if flags['denied']:return False
        with snapshot(connect) as c:return revision(c)==grant.catalog_revision
    tenant_calls=[]
    def tenant_for(grant):
        tenant_calls.append(grant.grant_id)
        return ('synthetic-other-tenant' if flags['wrong_tenant'] and tenant_calls.count(grant.grant_id)>1 else tenant)
    adapter=SignedHistoricalPage(connect=connect,authorize=policy,tenant_for=tenant_for,publisher=publisher,mint=mint,client=signed_client)
    boundary=HistoricalDashboardBoundary(issue=issue,revalidate=policy,read_page=adapter.read)
    mixed=create_app(app.state.settings,services=app.state.services,historical_read_boundary=boundary)
    client=TestClient(mixed,raise_server_exceptions=False)
    # The last explorer query selects exactly one newest record, which is
    # hot-only (the two hot-only rows are newer than all archived rows).
    # It must not mint a private cold grant or fetch storage. All six other
    # GETs and both POSTs must exercise the actual signed worker.
    actual=[]
    for index,(p,q) in enumerate(cases):
        before=len(issued),len(fetches)
        actual.append(stable(client.get(p,params=q,headers=headers)))
        if index==6:
            assert (len(issued),len(fetches))==before, 'hot-only page touched private storage'
        else:
            assert len(issued)==before[0]+1 and len(fetches)>before[1], f'GET fixture {index} did not use one signed cold grant'
    assert actual==expected
    before=len(issued),len(fetches)
    assert stable(client.post('/api/data/query',json={'query':cases[4][1]['query']},headers=headers))==expected[4]
    assert len(issued)==before[0]+1 and len(fetches)>before[1]
    before=len(issued),len(fetches)
    assert stable(client.post('/api/scenario/analyze',json={'runId':'synthetic-run','stepKey':'scanner','prompt':'synthetic'},headers=headers))==expected[2]
    assert len(issued)==before[0]+1 and len(fetches)>before[1]
    assert len(issued)==8 and len(set(issued))==len(issued) and fetches
    assert publisher._load()=={}
    for gid in issued:
        try:catalog.lookup(gid)
        except PrivateRawUnavailable:pass
        else:raise AssertionError('completed plan still accessible')
    # Current auth denies before SQL/private transport, and nonprod bypasses.
    n=len(fetches)
    assert client.get('/api/data/query',headers={'X-Environment':'production'}).status_code==401
    assert stable(client.get('/api/data/query',params={'query':'select id from scanner_candidates limit 5'},headers={**headers,'X-Environment':'development'}))['rowCount']==1
    assert len(fetches)==n
    for flag in flags:
        flags[flag]=True
        count=len(fetches)
        assert_unavailable(client.get('/api/data/query',params={'query':'select * from scanner_candidates limit 5'},headers=headers))
        flags[flag]=False
        if flag in ('denied','wrong_tenant','stale','missing_plan'):assert len(fetches)==count
        assert publisher._load()=={}
    # Actual repeatable read: concurrent writer changes hot after first MVCC
    # read; the page sees old row, a fresh snapshot sees new row. No remote DB.
    scope=HistoricalScannerReadScope(str(uuid4()),'fixture','explorer',Environment.PRODUCTION,None,None,500)
    grant=issue(scope)
    with snapshot(connect) as c:
        selected,hot,plan=build_page(c,grant,tenant);top=selected[0]
        with connect() as writer:writer.execute('UPDATE shared.scanner_candidates SET display_name=%s WHERE id=%s',('synthetic updated',top))
        selected2,hot2,plan2=build_page(c,grant,tenant)
        assert selected2==selected and hot2==hot and plan2==plan
    with snapshot(connect) as c:
        _,newhot,_=build_page(c,grant,tenant)
        assert newhot[top]['display_name']=='synthetic updated'
    try:
        with snapshot(connect) as c:c.execute('DELETE FROM shared.scanner_candidates')
    except psycopg.errors.ReadOnlySqlTransaction:pass
    else:raise AssertionError('snapshot permits mutation')
    # Overlap payload conflict must be denied before publication or S3 fetch.
    with connect() as writer:writer.execute("UPDATE shared.scanner_candidates SET source_payload=jsonb_set(source_payload,'{market}',to_jsonb(%s::text)) WHERE id=%s",('synthetic conflict',sql.overlap))
    count=len(fetches);assert_unavailable(client.get('/api/data/query',params={'query':'select * from scanner_candidates limit 5'},headers=headers));assert len(fetches)==count and publisher._load()=={}
    # Concurrent publication must not overwrite existing grants.
    with connect() as writer:writer.execute('UPDATE shared.scanner_candidates h SET source_payload=f.source_payload FROM fixture_full f WHERE h.id=f.id AND h.id=%s',(sql.overlap,))
    with snapshot(connect) as c:_,_,p1=build_page(c,issue(scope),tenant)
    with snapshot(connect) as c:_,_,p2=build_page(c,issue(scope),tenant)
    publisher.publish(p1);publisher.publish(p2)
    assert catalog.lookup(p1['grant_id'])==canonical(p1) and catalog.lookup(p2['grant_id'])==canonical(p2)
    try:publisher.publish(p1)
    except PrivateRawUnavailable:pass
    else:raise AssertionError('grant overwrite accepted')
    publisher.revoke(p1['grant_id']);assert catalog.lookup(p2['grant_id'])==canonical(p2)
    publisher.revoke(p2['grant_id']);assert not publisher._load()
    return dict(synthetic_only=True,postgres=pg.version,matched_http_cases=len(cases)+2,signed_cold_http_cases=8,hot_only_storage_bypass=True,actual_mvcc=True,read_only_sql=True,signed_transport=True,private_plan_revoked=True,policy_and_storage_denials=len(flags),conflicting_overlap_denial=True,immutable_publication=True,production_wiring=False)

if __name__=='__main__':
    print('PRIVATE_SIGNED_HISTORICAL_PAGE '+json.dumps(verify(),separators=(',',':')))
