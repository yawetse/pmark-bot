#!/usr/bin/env python3
"""Private, isolated PostgreSQL 18 archive sizing; only aggregates leave the task.

The staged SQL database is reconstructed from an already verified archive, not
from an operational DB. This does not establish current source parity or consent
for retention, deletion or deployment. Real config is supplied at runtime only.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from datetime import date

from check_cold_tier_postgres import Standalone, tier, fixture_insert, full_schema, typed, sql_line, query_projection
from test_cold_scanner_tier import row, archive


def benchmark(pg, pointer, fetch, count, expected_logical):
    manifest, rows = tier.verify.verify_run(pointer, fetch)
    assert len(rows) == count and manifest['logical_rows_sha256'] == expected_logical
    ids = [x['id'] for x in rows]  # exact verified archive membership, no live DB query
    pg.execute(full_schema('fixture_full') + '\n' + fixture_insert('fixture_full', rows))
    hot = typed(pg.result(f"SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT {query_projection(tier.scanner.COLUMNS)} FROM fixture_full c) q;"))
    compact = tier.prepare_partition(pointer, fetch, ids, hot)
    ddl = Path(tier.__file__).with_name('cold-scanner-tier-schema.sql').read_text()
    pg.execute(sql_line(ddl) + '\n' + tier.stage_insert_sql(compact,pointer,fetch,ids))
    pg.execute(tier.stage_insert_sql(compact,pointer,fetch,ids), expect_error=True)
    metadata = pg.result("SELECT json_build_object('archive_day',archive_day,'object_key',object_key,'object_version',object_version,'manifest_sha256',encode(manifest_sha256,'hex'),'logical_rows_sha256',encode(logical_rows_sha256,'hex'),'row_count',row_count)::text AS result FROM scanner_history_archive.manifests;")
    actual = typed(pg.result("SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT "+query_projection(tier.RETAINED)+",encode(full_row_sha256,'hex') AS full_row_sha256 FROM scanner_history_archive.scanner_candidates c) q;"))
    readback = tier.canonical_compact_readback(metadata, actual)
    assert readback == compact
    recovered = tier.reconstruct_partition(readback,pointer,fetch,ids)
    pg.execute(full_schema('fixture_restore') + '\n' + fixture_insert('fixture_restore',recovered))
    parity = pg.result("SELECT json_build_object('original',(SELECT count(*) FROM fixture_full),'compact',(SELECT count(*) FROM scanner_history_archive.scanner_candidates),'restored',(SELECT count(*) FROM fixture_restore),'missing_or_changed',(SELECT count(*) FROM ((SELECT * FROM fixture_full EXCEPT ALL SELECT * FROM fixture_restore) UNION ALL (SELECT * FROM fixture_restore EXCEPT ALL SELECT * FROM fixture_full)) x),'retained_mismatch',(SELECT count(*) FROM fixture_full f JOIN scanner_history_archive.scanner_candidates c USING(id) WHERE ROW("+','.join('f.'+k for k in tier.RETAINED)+") IS DISTINCT FROM ROW("+','.join('c.'+k for k in tier.RETAINED)+")))::text AS result;")
    assert parity == {'original':count,'compact':count,'restored':count,'missing_or_changed':0,'retained_mismatch':0}
    sizes=pg.result("SELECT json_build_object('full_total',pg_total_relation_size('fixture_full'),'full_heap',pg_relation_size('fixture_full'),'full_index',pg_indexes_size('fixture_full'),'compact_candidates_total',pg_total_relation_size('scanner_history_archive.scanner_candidates'),'compact_heap',pg_relation_size('scanner_history_archive.scanner_candidates'),'compact_index',pg_indexes_size('scanner_history_archive.scanner_candidates'),'manifest_total',pg_total_relation_size('scanner_history_archive.manifests'),'source_column_avg',(SELECT round(avg(pg_column_size(source_payload)),2) FROM fixture_full),'source_column_sum',(SELECT sum(pg_column_size(source_payload)) FROM fixture_full))::text AS result;")
    compact_total=sizes['compact_candidates_total']+sizes['manifest_total']
    # Only aggregates; no keys, identifiers, SQL, exception details, or row contents.
    return {'postgres_version':pg.version,'rows':count,'parity':parity,'sizes':sizes,'compact_total_including_manifest':compact_total,'relative_savings_percent':round(100*(1-compact_total/sizes['full_total']),2),'archive_bytes':sum(x['bytes'] for x in manifest['parts']),'source_parity_rechecked':False}


def exact_fetch(config):
    import boto3
    from botocore.config import Config
    assert os.environ.get('AWS_CONTAINER_CREDENTIALS_RELATIVE_URI','').startswith('/v2/credentials/')
    assert not any(k in os.environ for k in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','AWS_SESSION_TOKEN','AWS_PROFILE','AWS_WEB_IDENTITY_TOKEN_FILE','AWS_CONTAINER_CREDENTIALS_FULL_URI'))
    assert os.environ.get('AWS_EC2_METADATA_DISABLED') == 'true'
    assert os.getuid() != 0
    allowed = {(config['pointer']['key'],config['pointer']['version_id']):None,
               (config['part']['key'],config['part']['version_id']):config['part']['size']}
    assert len(allowed)==2 and 0<config['part']['size']<=512*1024 and 0<config['count']<=500
    session=boto3.Session(region_name=config['region'])
    assert session.get_credentials().method=='container-role'
    client=session.client('s3',config=Config(connect_timeout=3,read_timeout=4,retries={'total_max_attempts':1},ignore_configured_endpoint_urls=True,proxies={}))
    cache={}
    def fetch(key, version, bound):
        assert (key,version) in allowed
        if (key,version) not in cache:
            args=dict(Bucket=config['bucket'],ExpectedBucketOwner=config['owner'],Key=key,VersionId=version)
            head=client.head_object(**args)
            length=head['ContentLength']; expected=allowed[key,version]
            assert head['VersionId']==version and head['ServerSideEncryption']=='AES256' and 0<length<=bound and (expected is None or length==expected)
            obj=client.get_object(**args)
            assert obj['VersionId']==version and obj['ServerSideEncryption']=='AES256' and obj['ContentLength']==length
            with obj['Body'] as body: data=body.read(length+1)
            assert len(data)==length
            if expected is not None: assert hashlib.sha256(data).hexdigest()==config['part']['sha256']
            cache[key,version]=data
        data=cache[key,version]
        assert len(data)<=bound
        return data
    return fetch, client


def main():
    stage='init'
    try:
        with tempfile.TemporaryDirectory(prefix='isolated-cold-tier-') as directory:
            pg=Standalone(directory)
            stage='archive'
            if os.environ.get('COLD_ARCHIVE_MODE') == 'synthetic':
                # Canonicalize fixture JSONB in actual PostgreSQL before archiving.
                pg.execute(full_schema('seed')+'\n'+fixture_insert('seed',[row(i,date(2000,1,1),'fixture') for i in range(1,31)]))
                seed=typed(pg.result(f"SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT {query_projection(tier.scanner.COLUMNS)} FROM seed c) q;"))
                store,pointer=archive(seed,date(2000,1,1)); manifest,_=tier.verify.verify_run(pointer,store.fetch)
                report=benchmark(pg,pointer,store.fetch,len(seed),manifest['logical_rows_sha256']);report['synthetic_only']=True
            else:
                config=json.loads(os.environ['COLD_ARCHIVE_CONFIG'])
                fetch,client=exact_fetch(config)
                try:
                    report=benchmark(pg,config['pointer'],fetch,config['count'],config['logical_rows_sha256']);report['synthetic_only']=False
                finally: client.close()
        print('COLD_TIER_AGGREGATES '+json.dumps(report,separators=(',',':')),flush=True)
        return 0
    except BaseException as exc:
        # PostgreSQL errors, traceback, AWS exception text and SQL may contain rows.
        # Return only a fixed phase and exception type; never log exception details.
        print('COLD_TIER_FAILED '+stage+' '+type(exc).__name__,flush=True)
        return 1

if __name__=='__main__':
    raise SystemExit(main())
