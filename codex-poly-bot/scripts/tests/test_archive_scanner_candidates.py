from datetime import date,datetime,UTC
from decimal import Decimal
from importlib.util import module_from_spec,spec_from_file_location
import hashlib,json
from pathlib import Path
from uuid import UUID
import pyarrow.parquet as pq
import pyarrow as pa
import pytest
spec=spec_from_file_location('scanner',Path(__file__).resolve().parents[1]/'archive-scanner-candidates.py');s=module_from_spec(spec);spec.loader.exec_module(s)
DAY=date(2000,1,1)
def row(i=1):
 return dict(id=str(UUID(int=i)),scanner_run_id=str(UUID(int=100)),environment='production',venue='polymarket_us',instrument_id='sample-instrument',display_name='Synthetic public observation',symbol=None,market_id='sample-market',outcome_id='sample-outcome',status='rejected',refusal_reason='synthetic',strategy_names='[]',price=Decimal('0.12345678'),liquidity=Decimal('35.10000000'),spread=None,hours_to_resolution=None,metrics='{"targetWalletOverlap": 0, "targetWallets": []}',source_payload='{"venue": "polymarket_us", "market": "Synthetic public observation", "dataSource": "polymarket_us_market_api"}',created_at=datetime(2000,1,1,tzinfo=UTC))
class Store:
 def __init__(self,corrupt=False):self.objects={};self.corrupt=corrupt
 def put_verified(self,key,data,kind):self.objects[key]=data;return (data+b'x' if self.corrupt else data),'test-version'
 def manifest(self):return any('/manifests/' in k for k in self.objects)
def test_exact_scanner_rows_roundtrip():
 store=Store();m=s.archive_rows([row(1),row(2)],2,DAY,store,batch_size=1);assert m['row_count']==2 and m['source_snapshot_row_count']==2 and m['venue']=='polymarket_us' and m['source_status']=='rejected';assert len(m['parts'])==2;h=hashlib.sha256()
 for part in m['parts']:
  v=store.objects[part['key']]; assert hashlib.sha256(v).hexdigest()==part['object_sha256']; rows=pq.read_table(pa.BufferReader(v)).to_pylist();assert rows[0]['price']==Decimal('0.12345678');h.update(s.row_digest(rows[0],DAY))
 assert m['logical_rows_sha256']==h.hexdigest();assert hashlib.sha256(store.objects[m['manifest_key']]).hexdigest()==m['manifest_sha256']
@pytest.mark.parametrize('changed', [{'venue':'alpaca'},{'status':'accepted'},{'metrics':'{"targetWallets":["wallet"]}'},{'metrics':'{"accountId":"secret"}'},{'source_payload':'{"venue":"polymarket_us","apiKey":"secret"}'},{'strategy_names':'["strategy"]'}])
def test_fail_closed_scanner_classification(changed):
 store=Store();r={**row(),**changed}
 with pytest.raises(s.ArchiveError):s.archive_rows([r],1,DAY,store)
 assert not store.manifest()
@pytest.mark.parametrize('rows,count,corrupt',[([],0,False),([row()],2,False),([row(1),row(1)],2,False),([row()],1,True)])
def test_no_manifest_for_empty_partial_duplicate_or_corrupt(rows,count,corrupt):
 store=Store(corrupt)
 with pytest.raises(s.ArchiveError):s.archive_rows(rows,count,DAY,store)
 assert not store.manifest()


def test_historical_safe_candidate_projection_preserves_only_empty_stock_placeholders():
 r=row();payload=json.loads(r['source_payload']);payload.update({k:None for k in s.HISTORY_NULL_KEYS});payload['historyBarCount']=0;r['source_payload']=json.dumps(payload);store=Store();m=s.archive_rows([r],1,DAY,store);assert m['row_count']==1
 payload['latestClose']='42.00';r['source_payload']=json.dumps(payload)
 with pytest.raises(s.ArchiveError):s.archive_rows([r],1,DAY,Store())
 payload['latestClose']=None;payload['historyBarCount']=1;r['source_payload']=json.dumps(payload)
 with pytest.raises(s.ArchiveError):s.archive_rows([r],1,DAY,Store())
