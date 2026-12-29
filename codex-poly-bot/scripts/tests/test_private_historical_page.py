"""Local planner and publication tests, no network or actual database sockets."""
from contextlib import contextmanager
from datetime import UTC,datetime,timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from private_historical_page import AtomicGrantPublisher, SignedHistoricalPage, build_page
from private_historical_raw_protocol import PrivateRawUnavailable, canonical, native_row, tier
from private_historical_raw_worker import FileGrantCatalog
from test_private_historical_raw_worker import PrivateRawWorkerTest, TENANT


class PlannerTests(unittest.TestCase):
    def setUp(self):
        # Reuse exact independently signed synthetic archive setup.
        self.fixture=PrivateRawWorkerTest(methodName='test_exact_selected_native_rows_and_separate_signed_result')
        PrivateRawWorkerTest.setUpClass();self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.grant=self.fixture.grant()
        self.grant.scope.record_ids=frozenset(r['id'] for r in self.fixture.all_rows)
        self.hot=[self.fixture.all_rows[0], self.fixture.all_rows[-1]]
        self.cold=[]
        for mid,p in enumerate(self.fixture.parts,1):
            for r in p['compact']['rows']:
                self.cold.append(dict(id=r['id'],environment='production',created_at=datetime.fromisoformat(r['created_at']),manifest_id=mid,full_row_sha256=r['full_row_sha256']))
        self.publisher=AtomicGrantPublisher(self.fixture.root/'new-catalog.json')
        self.fixture.worker.lookup_plan=FileGrantCatalog(self.publisher.path).lookup
    def page(self,cursor,*,environment,ids,limit,header,before=None):
        rows=self.cold if header else self.hot
        subset=[r for r in rows if ids is None or r['id'] in ids]
        return {r['id']:r for r in sorted(subset,key=lambda r:(r['created_at'],r['id']),reverse=True)[:limit]}
    def partition(self,cursor,mid,remaining):
        p=self.fixture.parts[mid-1]
        return p['pointer'],p['compact']
    @contextmanager
    def patched(self):
        @contextmanager
        def fake_snapshot(connect):yield object()
        with patch('private_historical_page.snapshot',fake_snapshot),patch('private_historical_page.revision',return_value='a'*64),patch('private_historical_page._page',self.page),patch('private_historical_page._partition',self.partition):
            yield
    def adapter(self):
        return SignedHistoricalPage(connect=lambda:None,authorize=lambda g,ids:True,tenant_for=lambda g:TENANT,publisher=self.publisher,mint=self.fixture.token,client=self.fixture.client())
    def test_signed_merge_only_selected_and_revokes(self):
        self.grant.scope.limit=2
        with self.patched():
            selected,hot,plan=build_page(None,self.grant,TENANT)
            self.assertEqual(len(selected),2)
            self.assertEqual(plan['selected_ids'],selected)
            got=self.adapter().read(self.grant)
        self.assertEqual(got,[native_row(r) for r in sorted(self.fixture.all_rows,key=lambda r:(r['created_at'],r['id']),reverse=True)[:2]])
        self.assertEqual(self.publisher._load(),{})
    def test_conflicting_hot_digest_fails_before_fetch(self):
        self.hot[0]={**self.hot[0],'source_payload':'{"venue":"polymarket_us","market":"different"}'}
        with self.patched(),self.assertRaises(PrivateRawUnavailable):self.adapter().read(self.grant)
        self.assertFalse(self.fixture.fetch_calls)
    def test_revision_and_tenant_denial_before_fetch(self):
        self.grant.catalog_revision='b'*64
        with self.patched(),self.assertRaises(PrivateRawUnavailable):self.adapter().read(self.grant)
        self.assertFalse(self.fixture.fetch_calls)
    def test_atomic_publication_no_overwrite_and_revocation(self):
        with self.patched():
            _,_,a=build_page(None,self.grant,TENANT)
            self.grant.grant_id=str(uuid4())
            _,_,b=build_page(None,self.grant,TENANT)
        self.publisher.publish(a);self.publisher.publish(b)
        c=FileGrantCatalog(self.publisher.path)
        self.assertEqual(c.lookup(a['grant_id']),canonical(a));self.assertEqual(c.lookup(b['grant_id']),canonical(b))
        with self.assertRaises(PrivateRawUnavailable):self.publisher.publish(a)
        self.publisher.revoke(a['grant_id']);self.assertEqual(c.lookup(b['grant_id']),canonical(b))
        self.publisher.revoke(b['grant_id']);self.assertEqual(self.publisher._load(),{})


if __name__=='__main__':unittest.main()
