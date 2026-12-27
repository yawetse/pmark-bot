#!/usr/bin/env python3
"""Copy-only pilot for an exact day of old rejected Polymarket US scanner observations.

Run against a temporary server-owned filtered view with least-privilege SELECT.
No bot/runtime imports, provider calls, data deletion or retention policy changes.
"""
from __future__ import annotations
import argparse
from datetime import UTC,date,datetime,timedelta
from decimal import Decimal
import hashlib
from importlib.util import module_from_spec,spec_from_file_location
import json
from pathlib import Path
import re
import sys
from uuid import UUID,uuid4

spec=spec_from_file_location('archive_history',Path(__file__).with_name('archive-history.py'))
base=module_from_spec(spec);spec.loader.exec_module(base)
ArchiveError=base.ArchiveError
TABLE='scanner_candidates'; VENUE='polymarket_us'; STATUS='rejected'; MAX_ROWS=20_000; MAX_BATCH=500; MAX_JSON=32*1024
STRING_COLUMNS=('id','scanner_run_id','environment','venue','instrument_id','display_name','symbol','market_id','outcome_id','status','refusal_reason')
NUMERIC_COLUMNS=('price','liquidity','spread','hours_to_resolution'); JSON_COLUMNS=('strategy_names','metrics','source_payload')
COLUMNS=(*STRING_COLUMNS,'strategy_names',*NUMERIC_COLUMNS,'metrics','source_payload','created_at')
SCHEMA=[(c,'character varying') for c in STRING_COLUMNS]+[('strategy_names','jsonb')]+[(c,'numeric') for c in NUMERIC_COLUMNS]+[('metrics','jsonb'),('source_payload','jsonb'),('created_at','timestamp with time zone')]
SOURCE_KEYS=frozenset('id venue market marketId marketSlug price midpoint bestBid bestAsk bidDepth askDepth liquidity spread state pulledAt tokenId outcome category endDate volume active closed dataSource'.split())
# Historical shared runtime_status_service._safe_candidate_payload emits stock-only placeholders for every venue.
HISTORY_NULL_KEYS=frozenset('symbol previousClose latestOpen latestHigh latestLow latestClose latestVolume averageVolume historyStart historyEnd'.split())
SOURCE_KEYS=SOURCE_KEYS | HISTORY_NULL_KEYS | {'historyBarCount'}
METRIC_KEYS=frozenset('midpoint bestBid bestAsk bidDepth askDepth minSideDepth volume category hoursToResolution targetWalletOverlap targetWallets'.split())
VIEW=re.compile(r'poly_archive_[0-9a-f]{10}\.scanner_candidates\Z')

def schema():
 import pyarrow as pa
 fields=[pa.field(c,pa.string(),nullable=c in ('symbol','market_id','outcome_id','refusal_reason')) for c in STRING_COLUMNS]
 fields.append(pa.field('strategy_names',pa.string(),nullable=False))
 fields += [pa.field(c,pa.decimal128(18,8)) for c in NUMERIC_COLUMNS]
 fields.extend([pa.field('metrics',pa.string(),nullable=False),pa.field('source_payload',pa.string(),nullable=False),pa.field('created_at',pa.timestamp('us',tz='UTC'),nullable=False)])
 return pa.schema(fields)

def row_digest(row,day):
 if set(row)!=set(COLUMNS) or row['environment']!='production' or row['venue']!=VENUE or row['status']!=STATUS:raise ArchiveError('Unexpected scanner source partition')
 if not isinstance(row['created_at'],datetime) or row['created_at'].tzinfo is None or row['created_at'].astimezone(UTC).date()!=day:raise ArchiveError('Unexpected scanner source timestamp')
 try:
  UUID(row['id']);UUID(row['scanner_run_id'])
  for c in STRING_COLUMNS:
   v=row[c]
   if v is None and c in ('symbol','market_id','outcome_id','refusal_reason'):continue
   if not isinstance(v,str) or not v or len(v.encode())>4096:raise ValueError
  for c in NUMERIC_COLUMNS:
   if row[c] is not None and (not isinstance(row[c],Decimal) or not row[c].is_finite()):raise ValueError
  parsed={}
  for c in JSON_COLUMNS:
   s=row[c]
   if not isinstance(s,str) or len(s.encode())>MAX_JSON:raise ValueError
   parsed[c]=json.loads(s,parse_float=Decimal)
  if parsed['strategy_names']!=[]:raise ValueError
  m,p=parsed['metrics'],parsed['source_payload']
  if not isinstance(m,dict) or not isinstance(p,dict) or not set(m)<=METRIC_KEYS or not set(p)<=SOURCE_KEYS:raise ValueError
  if p.get('venue')!=VENUE or p.get('dataSource','polymarket_us_market_api')!='polymarket_us_market_api':raise ValueError
  # Accept only null/zero stock-history placeholders, never actual Alpaca-derived content.
  if any(p.get(k) is not None for k in HISTORY_NULL_KEYS) or p.get('historyBarCount',0)!=0:raise ValueError
  if m.get('targetWallets',[])!=[] or m.get('targetWalletOverlap',0)!=0:raise ValueError
  for x in [p,{k:v for k,v in m.items() if k!='targetWallets'}]:
   if any(isinstance(v,(dict,list)) or (isinstance(v,str) and len(v.encode())>4096) for v in x.values()):raise ValueError
 except (ValueError,TypeError,AttributeError,KeyError):raise ArchiveError('Scanner payload differs from reviewed public-market observation shape, contains target-wallet overlap, or exceeds bound') from None
 return base.json_bytes([base.normalize(row[c]) for c in COLUMNS])+b'\n'

def archive_rows(rows,count,day,store,batch_size=MAX_BATCH):
 import pyarrow as pa, pyarrow.parquet as pq
 if not 0<count<=MAX_ROWS or not 1<=batch_size<=MAX_BATCH:raise ArchiveError('Scanner pilot requires a nonempty bounded exact partition')
 run=str(uuid4()); partition=f'environment=production/table={TABLE}/venue={VENUE}/status={STATUS}/wallet_overlap=none/dt={day}/run={run}'
 data_prefix=f'{base.PREFIX}/data/{partition}/'; manifest_key=f'{base.PREFIX}/manifests/{partition}/manifest.json'
 parts=[]; batch=[]; digest=hashlib.sha256(); previous=None; seen=0
 def flush():
  if not batch:return
  h=hashlib.sha256();[h.update(row_digest(r,day)) for r in batch]
  stream=pa.BufferOutputStream();pq.write_table(pa.Table.from_pylist(batch,schema=schema()),stream,compression='zstd',version='2.6');payload=stream.getvalue().to_pybytes()
  if not payload or len(payload)>base.MAX_OBJECT_BYTES:raise ArchiveError('Scanner part exceeded reviewed bounds')
  def verify(data):
   read=pq.ParquetFile(pa.BufferReader(data));actual=read.read();d=hashlib.sha256()
   if not actual.schema.equals(schema()) or len(actual)!=len(batch) or read.metadata.row_group(0).column(0).compression!='ZSTD':raise ArchiveError('Scanner Parquet schema/count/compression mismatch')
   for r in actual.to_pylist():d.update(row_digest(r,day))
   if d.digest()!=h.digest():raise ArchiveError('Scanner logical row digest mismatch')
  verify(payload);sh=base.sha256(payload);key=f'{data_prefix}part-{len(parts):06d}-{sh}.parquet';stored,version=store.put_verified(key,payload,'application/vnd.apache.parquet')
  if base.sha256(stored)!=sh:raise ArchiveError('Scanner object digest mismatch')
  verify(stored);parts.append(dict(key=key,version_id=version,rows=len(batch),bytes=len(payload),object_sha256=sh,logical_rows_sha256=h.hexdigest()));batch.clear()
 for r in rows:
  b=row_digest(r,day)
  if previous is not None and r['id']<=previous:raise ArchiveError('Duplicate or out-of-order scanner row')
  previous=r['id'];seen+=1
  if seen>count:raise ArchiveError('Scanner count exceeds snapshot')
  digest.update(b);batch.append(r)
  if len(batch)==batch_size:flush()
 flush()
 if seen!=count or sum(p['rows'] for p in parts)!=count:raise ArchiveError('Incomplete scanner snapshot')
 manifest=dict(format='niles-historical-archive/v1',dataset=TABLE,environment='production',venue=VENUE,source_status=STATUS,source_scope='complete rejected Polymarket US public-observation subset with no target-wallet overlap',date=str(day),run_id=run,data_prefix=data_prefix,row_count=seen,source_snapshot_row_count=count,logical_rows_sha256=digest.hexdigest(),columns=list(COLUMNS),parquet_schema=str(schema()),compression='zstd',parts=parts,created_at=datetime.now(UTC).isoformat(),status='verified-copy-only')
 encoded=base.json_bytes(manifest);stored,ver=store.put_verified(manifest_key,encoded,'application/json')
 if encoded!=stored:raise ArchiveError('Scanner manifest read-back mismatch')
 return dict(manifest_key=manifest_key,manifest_version_id=ver,manifest_sha256=base.sha256(encoded),**manifest)

def archive_db(view,day,store):
 if not VIEW.fullmatch(view):raise ArchiveError('Use an explicitly scoped temporary scanner-candidate view')
 view_schema,view_name=view.split('.')
 with base.read_connection() as conn:
  base.read_session(conn);conn.execute("SET LOCAL statement_timeout = '300s'");conn.execute("SET LOCAL enable_indexscan = off");conn.execute("SET LOCAL enable_bitmapscan = off")
  actual=conn.execute('SELECT column_name,data_type,numeric_precision,numeric_scale FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position',(view_schema,view_name)).fetchall()
  if [(r['column_name'],r['data_type']) for r in actual]!=SCHEMA or any(r['numeric_precision']!=18 or r['numeric_scale']!=8 for r in actual if r['data_type']=='numeric'):raise ArchiveError('Scanner view schema differs from reviewed source')
  # Row count over the entire filtered server-owned view is obtained in the same ordered, repeatable-read snapshot. No partial sample or LIMIT can become an archive manifest.
  from psycopg import sql
  ident=sql.Identifier(view_schema,view_name)
  projection=sql.SQL(', ').join(sql.SQL('{}::text AS {}').format(sql.Identifier(c),sql.Identifier(c)) if c in JSON_COLUMNS else sql.Identifier(c) for c in COLUMNS)
  with conn.cursor(name='scanner_archive_pilot') as cursor:
   cursor.itersize=MAX_BATCH
   cursor.execute(sql.SQL('SELECT {},count(*) OVER () AS snapshot_count FROM {} ORDER BY id COLLATE "C"').format(projection,ident))
   first=cursor.fetchone()
   if first is None:raise ArchiveError('No rows in the selected scanner partition')
   n=first['snapshot_count']
   def rows():
    for r in (first,):
     yield {c:r[c] for c in COLUMNS}
    for r in cursor:
     if r['snapshot_count']!=n:raise ArchiveError('Scanner snapshot count changed')
     yield {c:r[c] for c in COLUMNS}
   return archive_rows(rows(),n,day,store)

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source-view',required=True);p.add_argument('--date',type=date.fromisoformat,required=True);p.add_argument('--bucket',required=True);p.add_argument('--expected-owner',required=True);p.add_argument('--confirm-archive',action='store_true');a=p.parse_args()
 try:
  if not a.confirm_archive or not re.fullmatch(r'[0-9]{12}',a.expected_owner) or a.bucket!=f'codex-poly-bot-production-snapshots-{a.expected_owner}' or a.date+timedelta(days=1)>datetime.now(UTC).date()-timedelta(days=90):raise ArchiveError('Explicit approval, private production bucket and complete day older than 90 days required')
  import boto3
  from botocore.config import Config
  store=base.S3Store(boto3.client('s3',region_name='us-east-1',config=Config(connect_timeout=5,read_timeout=45,retries={'max_attempts':2,'mode':'standard'})),a.bucket,a.expected_owner);store.preflight()
  print(json.dumps(archive_db(a.source_view,a.date,store),indent=2));return 0
 except ArchiveError as e:print(f'Scanner archive stopped: {e}. No deletion performed.',file=sys.stderr);return 1
 except Exception:print('Scanner archive stopped: dependency, connection, storage or validation failure. No deletion performed.',file=sys.stderr);return 1
if __name__=='__main__':raise SystemExit(main())
