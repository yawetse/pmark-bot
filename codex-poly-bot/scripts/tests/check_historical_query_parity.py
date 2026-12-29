#!/usr/bin/env python3
"""Exercise existing read-only FastAPI endpoints over hot and compact SQL rows.

Synthetic-only and no production database, storage credentials, browser, or
provider calls. PostgreSQL is standalone, no network listener. The adapter is
installed only in this fixture app and deliberately not in deployed routes.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
import json
import os
import sys
import tempfile

from check_cold_tier_postgres import Standalone, fixture_insert, full_schema, query_projection, sql_line, typed
from test_cold_scanner_tier import row, archive

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from historical_scanner_read_compat import HistoricalScannerReadCompat, HistoricalReadUnavailable, isolated_dashboard_rows, native_row, tier

from fastapi.testclient import TestClient
from app.main import AppSettings, create_app
from app.domain import Environment


class FixtureSQL:
    def __init__(self, pg):
        self.pg = pg
        self.stores = {}
        self.loads = []
        self.reads = []
        self.corrupt = False
        self.conflict = False
        self.missing_partition = False
        self.days = [date(2000,1,1), date(2000,1,2)]
        old = [row(100*d+i, day, f"synthetic observation {d}/{i}") for d,day in enumerate(self.days,1) for i in range(1,9)]
        # Exercise timestamp ties, real JSON scalar numbers, nulls, and cross-schema IDs.
        for i,r in enumerate(old):
            r['created_at'] += timedelta(seconds=i%3)
            r['metrics']='{"targetWallets": [], "volume": 12.5, "midpoint": 0.32}'
            r['refusal_reason'] = 'spread' if i%2 else 'liquidity'
        accepted = row(500, date(2000,1,3), 'synthetic recent'); accepted['status']='accepted'; accepted['strategy_names']='["fixture"]'
        other = row(501, date(2000,1,3), 'synthetic other venue'); other['venue']='alpaca'; other['status']='rejected'
        self.seed = sorted(old+[accepted,other],key=lambda r:r['id'])
        pg.execute(full_schema('fixture_full')+'\n'+fixture_insert('fixture_full',self.seed))
        self.full = self.full_rows('fixture_full',environment='production',ids=None,before=None,limit=1000, native=False)
        self.old = [r for r in self.full if r['status']=='rejected' and r['venue']=='polymarket_us']
        # Canonical serialized PostgreSQL JSONB/decimal/UTC for the verified cold tier.
        pg.execute(sql_line(Path(tier.__file__).with_name('cold-scanner-tier-schema.sql').read_text()))
        for day in self.days:
            raw=sorted([r for r in self.old if r['created_at'].astimezone(UTC).date()==day],key=lambda r:r['id'])
            store,pointer=archive(raw,day)
            ids=[r['id'] for r in raw]
            compact=tier.prepare_partition(pointer,store.fetch,ids,raw)
            pg.execute(tier.stage_insert_sql(compact,pointer,store.fetch,ids))
            manifest_id=pg.result(f"SELECT to_json(id)::text AS result FROM scanner_history_archive.manifests WHERE archive_day='{day}';")
            self.stores[manifest_id]=(store,pointer)
        self.overlap=self.old[0]['id']
        remaining=[r for r in self.full if r['id']==self.overlap or r not in self.old]
        pg.execute(full_schema('fixture_hot')+'\n'+fixture_insert('fixture_hot',remaining))
        # Explicit test-only indexes, absent from the current real sizing claim.
        pg.execute('CREATE INDEX fixture_compact_recency ON scanner_history_archive.scanner_candidates(environment,created_at DESC,id DESC);\nCREATE INDEX fixture_compact_manifest ON scanner_history_archive.scanner_candidates(manifest_id,id);')

    @staticmethod
    def where(*,environment,ids,before,limit):
        assert environment=='production' and type(limit) is int and 1 <= limit <= 1000
        tests=["environment='production'"]
        if ids is not None:
            tests.append('id IN (SELECT jsonb_array_elements_text('+tier._literal_json(sorted(ids))+'))')
        if before is not None:
            literal=tier._literal_json([before[0].isoformat(),before[1]])
            tests.append(f"(created_at,id)<(({literal}->>0)::timestamptz, {literal}->>1)")
        return ' WHERE '+' AND '.join(tests)+' ORDER BY created_at DESC,id DESC LIMIT '+str(limit)

    def full_rows(self, table, *, environment, ids, before, limit, native=True):
        assert table in {'fixture_full','fixture_hot'}
        where=self.where(environment=environment,ids=ids,before=before,limit=limit)
        query=f"SELECT coalesce(jsonb_agg(q ORDER BY created_at DESC,id DESC),'[]'::jsonb)::text AS result FROM (SELECT {query_projection(tier.scanner.COLUMNS)} FROM {table} c{where}) q;"
        result=typed(self.pg.result(query))
        for item in result: item['created_at']=item['created_at'].astimezone(UTC)
        return [native_row(x) for x in result] if native else result

    def hot(self, **scope):
        self.reads.append(('hot',scope['limit'],None if scope['ids'] is None else len(scope['ids'])))
        result=self.full_rows('fixture_hot',**scope)
        if self.conflict:
            for r in result:
                if r['id']==self.overlap:
                    r['source_payload']={'venue':'polymarket_us','market':'synthetic conflict'}
        return result

    def compact(self, **scope):
        self.reads.append(('compact',scope['limit'],None if scope['ids'] is None else len(scope['ids'])))
        where=self.where(**scope)
        result=self.pg.result("SELECT coalesce(jsonb_agg(q ORDER BY created_at DESC,id DESC),'[]'::jsonb)::text AS result FROM (SELECT id,environment,created_at,manifest_id,encode(full_row_sha256,'hex') AS full_row_sha256 FROM scanner_history_archive.scanner_candidates"+where+") q;")
        for item in result:
            item['created_at']=datetime.fromisoformat(item['created_at']).astimezone(UTC)
        return result

    def partition(self, mid):
        self.loads.append(mid)
        if self.missing_partition: raise RuntimeError('synthetic missing partition')
        assert type(mid) is int and mid in self.stores  # independently pinned server-owned registry
        store,pointer=self.stores[mid]
        metadata=self.pg.result("SELECT json_build_object('archive_day',archive_day,'object_key',object_key,'object_version',object_version,'manifest_sha256',encode(manifest_sha256,'hex'),'logical_rows_sha256',encode(logical_rows_sha256,'hex'),'row_count',row_count)::text AS result FROM scanner_history_archive.manifests WHERE id="+str(mid)+';')
        actual=typed(self.pg.result("SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT "+query_projection(tier.RETAINED)+",encode(full_row_sha256,'hex') AS full_row_sha256 FROM scanner_history_archive.scanner_candidates c WHERE manifest_id="+str(mid)+") q;"))
        for item in actual: item['created_at']=item['created_at'].astimezone(UTC)
        compact=tier.canonical_compact_readback(metadata,actual)
        def fetch(key,version,bound):
            data=store.fetch(key,version,bound)
            return (b'corrupt synthetic data' if self.corrupt and key.endswith('.parquet') else data)
        return pointer,fetch,compact


def app_fixture(sql):
    # Explicit test-only settings, no database URL or live providers/background worker.
    settings=AppSettings(environment=Environment.DEVELOPMENT,allowed_usernames=('fixture',),signing_secret='synthetic-query-parity',database_url='',runtime_env={},live_enabled=False,background_worker_enabled=False)
    app=create_app(settings)
    state=app.state.services.registry.state
    service=app.state.services.runtime_status
    now=datetime(2000,1,3,tzinfo=UTC)
    p='production'
    rid='synthetic-run'
    state.insert(service.PIPELINE_RUNS_TABLE,dict(id=rid,environment=p,trigger='scheduled',status='accepted',started_at=now,completed_at=now,metadata={},created_at=now))
    ids=[sql.old[-1]['id'],sql.full[0]['id'],sql.overlap,sql.old[3]['id'],sql.old[-1]['id']]
    for i,(key,records) in enumerate((('scanner',ids),('brain',['synthetic-reasoning',sql.old[1]['id']]))):
        state.insert(service.PIPELINE_STEPS_TABLE,dict(id=f'synthetic-step-{i}',run_id=rid,environment=p,step_key=key,step_order=i+2,label=key,status='accepted',started_at=now,completed_at=now,message='synthetic',metrics={},record_ids=records,created_at=now))
    state.insert(service.REASONING_OUTPUTS_TABLE,dict(id='synthetic-reasoning',environment=p,scanner_candidate_id=sql.old[1]['id'],venue='polymarket_us',status='accepted',created_at=now,output={'signal':'synthetic'}))
    # Separate synthetic nonproduction row must not access archive callbacks.
    local=native_row(row(777,date(2000,1,4),'development fixture'));local['environment']='development';state.insert(service.SCANNER_CANDIDATES_TABLE,local)
    auth=app.state.services.auth
    token=auth.create_session_token(username='fixture')
    return app,state,service,TestClient(app,raise_server_exceptions=False), {'Authorization':f'Bearer {token}','X-Environment':'production'}


def stable(response):
    assert response.status_code==200, f'fixture endpoint returned HTTP {response.status_code}'
    result=response.json();result.pop('generatedAt',None);return result


def verify_bounds():
    day=datetime(2000,1,1,tzinfo=UTC)
    raw=native_row(row(1,day.date(),'synthetic bound fixture'))
    header=dict(id=raw['id'],environment='production',created_at=day,manifest_id=1,full_row_sha256='0'*64)
    def page(rows,**scope):
        ids=scope['ids'];before=scope['before'];lim=scope['limit']
        return sorted([r for r in rows if (ids is None or r['id'] in ids) and (before is None or (r['created_at'],r['id'])<before)],key=lambda r:(r['created_at'],r['id']),reverse=True)[:lim]
    calls=[]
    def should_not_load(mid):calls.append(mid);raise AssertionError('unexpected fixture archive load')
    late={**raw,'created_at':day+timedelta(days=2)}
    # Exact counterpart lookup must detect a timestamp conflict even if the
    # hot row falls outside the cursor and the cold row appears in its page.
    tests=[
        (HistoricalScannerReadCompat(hot_page=lambda **s:page([late],**s),compact_page=lambda **s:page([header],**s),partition=should_not_load),dict(environment='production',limit=1,before=(day+timedelta(days=1),'z'))),
        (HistoricalScannerReadCompat(hot_page=lambda **s:[],compact_page=lambda **s:page([{**header,'full_row_sha256':'bad'}],**s),partition=should_not_load),dict(environment='production',limit=1)),
        (HistoricalScannerReadCompat(hot_page=lambda **s:[],compact_page=lambda **s:page([{**header,'id':f'fixture-{i}','manifest_id':i} for i in range(1,10)],**s),partition=should_not_load),dict(environment='production',limit=9)),
        (HistoricalScannerReadCompat(hot_page=lambda **s:[],compact_page=lambda **s:[],partition=should_not_load),dict(environment='production',limit=1,ids={f'fixture-{i}' for i in range(10001)})),
    ]
    for reader,scope in tests:
        try:reader.rows(**scope)
        except HistoricalReadUnavailable:pass
        else:raise AssertionError('expected rejection before archive fetch')
    assert not calls
    return len(tests)


def verify():
    prefetch_denials=verify_bounds()
    with tempfile.TemporaryDirectory(prefix='historical-query-parity-') as tmp:
        pg=Standalone(tmp);sql=FixtureSQL(pg)
        compat=HistoricalScannerReadCompat(hot_page=sql.hot,compact_page=sql.compact,partition=sql.partition)
        app,state,service,client,headers=app_fixture(sql)
        original=state.rows
        def baseline(table_name,*,limit=None,before=None,newest_first=False,filters=None,ids=None):
            if table_name==service.SCANNER_CANDIDATES_TABLE and filters=={'environment':'production'} and newest_first and limit is not None:
                return sql.full_rows('fixture_full',environment='production',limit=limit,ids=ids,before=before)
            return original(table_name,limit=limit,before=before,newest_first=newest_first,filters=filters,ids=ids)
        cases=[('/api/operations/runs/synthetic-run',None),('/api/operations/runs/synthetic-run',{'activity_stage':'promising'}),('/api/scenario/analyze',{'run_id':'synthetic-run','step_key':'scanner','prompt':'explain synthetic scan'}),('/api/data/query',{'query':'select * from scanner_candidates limit 5'}),('/api/data/query',{'query':"select id, display_name, source_payload.market, metrics.midpoint from scanner_candidates where status = 'rejected' order by created_at desc limit 12"}),('/api/data/query',{'query':'select sc.id, sc.source_payload.market, ro.id from scanner_candidates sc join reasoning_outputs ro on sc.id = ro.scanner_candidate_id limit 50'}),('/api/data/query',{'query':'select id from scanner_candidates order by created_at desc limit 1'})]
        state.rows=baseline
        expected=[stable(client.get(path,params=params,headers=headers)) for path,params in cases]
        assert expected[0]['records'][0]['items'] and expected[1]['records'][0]['items']
        assert expected[2]['records'] and expected[3]['rowCount']==5 and expected[4]['rows'] and expected[5]['rowCount']==1
        state.rows=isolated_dashboard_rows(original,compat)
        actual=[stable(client.get(path,params=params,headers=headers)) for path,params in cases]
        assert actual==expected
        post=stable(client.post('/api/data/query',json={'query':cases[4][1]['query']},headers=headers));assert post==expected[4]
        # Explicit global ordering, tie-breaking, cursor semantics, and cross-page duplicates.
        cursor=None; actual_ids=[]
        for _ in range(20):
            got=compat.rows(environment='production',limit=3,before=cursor)
            exp=sql.full_rows('fixture_full',environment='production',ids=None,before=cursor,limit=3)
            assert got==exp
            if not got:break
            actual_ids.extend(r['id'] for r in got);cursor=(got[-1]['created_at'],got[-1]['id'])
        assert len(actual_ids)==len(set(actual_ids))==len(sql.full)
        # Unauthorized requests never reach cold query or archive fetch. Nonprod stays on original state.
        n=(len(sql.reads),len(sql.loads))
        assert client.get('/api/operations/runs/synthetic-run',headers={'X-Environment':'production'}).status_code==401
        assert client.get('/api/data/query',headers={'Authorization':'Bearer invalid','X-Environment':'production'}).status_code==401
        forbidden=app.state.services.auth.create_session_token(username='not-allowlisted-fixture')
        assert client.get('/api/data/query',headers={'Authorization':f'Bearer {forbidden}','X-Environment':'production'}).status_code==403
        assert client.get('/api/operations/runs/missing-fixture',headers=headers).status_code==404
        stable(client.get('/api/operations/runs/synthetic-run',params={'activity_stage':'scanned'},headers=headers))
        assert stable(client.get('/api/scenario/analyze',headers=headers))['records']==[]
        dev=stable(client.get('/api/data/query',params={'query':'select id from scanner_candidates limit 5'},headers={**headers,'X-Environment':'development'}));assert dev['rowCount']==1
        assert n==(len(sql.reads),len(sql.loads))
        # Corruption, missing immutable manifest, and overlapping payload changes are errors, never partial success.
        for flag in ('corrupt','missing_partition','conflict'):
            setattr(sql,flag,True)
            try:
                compat.rows(environment='production',limit=50)
            except HistoricalReadUnavailable as e:
                assert str(e)=='Historical scanner records unavailable'
            else:raise AssertionError('expected fail-closed archive read')
            failure=client.get('/api/data/query',params={'query':'select * from scanner_candidates limit 50'},headers=headers)
            assert failure.status_code==500 and 'synthetic conflict' not in failure.text and 'parquet' not in failure.text
            for path,params in cases[:3]:
                failed=client.get(path,params=params,headers=headers);assert failed.status_code==500 and 'synthetic' not in failed.text
            setattr(sql,flag,False)
        # Existing environment scoping/limits and index-backed lookup are checked explicitly.
        plan=pg.execute("SET enable_seqscan=off;\nEXPLAIN SELECT id FROM scanner_history_archive.scanner_candidates WHERE environment='production' ORDER BY created_at DESC,id DESC LIMIT 5;")
        assert 'fixture_compact_recency' in plan
        assert compat.rows(environment='production',limit=5,ids=set())==[]
        for kwargs in (dict(environment='development',limit=5),dict(environment='production',limit=1001)):
            try:compat.rows(**kwargs)
            except HistoricalReadUnavailable:pass
            else:raise AssertionError('invalid scope/limit was accepted')
        return {'synthetic_only':True,'postgres':pg.version,'full_rows':len(sql.full),'cold_only_and_overlap_rows':len(sql.old),'matched_http_cases':len(cases)+1,'cursor_unique_rows':len(actual_ids),'auth_denials':3,'nonprod_archive_calls':0,'corruption_missing_conflict_denials':3,'prefetch_scope_bound_denials':prefetch_denials,'recency_index_plan':True,'production_wiring':False}

if __name__=='__main__':
    print('HISTORICAL_QUERY_PARITY '+json.dumps(verify(),separators=(',',':')))
