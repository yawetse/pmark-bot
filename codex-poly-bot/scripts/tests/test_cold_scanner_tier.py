from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import unittest
from uuid import UUID

_spec = spec_from_file_location("cold_tier", Path(__file__).resolve().parents[1] / "cold_scanner_tier.py")
tier = module_from_spec(_spec)
_spec.loader.exec_module(tier)
DAY = date(2000, 1, 1)


def row(i, day=DAY, payload="fixture"):
    return dict(id=str(UUID(int=i)), scanner_run_id=str(UUID(int=100000)),
                environment="production", venue="polymarket_us", instrument_id="synthetic",
                display_name="Synthetic fixture", symbol=None, market_id="fixture",
                outcome_id="fixture", status="rejected", refusal_reason="synthetic",
                strategy_names="[]", price=Decimal("0.12345678"), liquidity=None,
                spread=None, hours_to_resolution=None, metrics='{"targetWallets": []}',
                source_payload=json.dumps({"venue": "polymarket_us", "market": payload}),
                created_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC))


class Store:
    def __init__(self): self.objects = {}
    def put_verified(self, key, data, kind):
        ver = hashlib.sha256(data).hexdigest()
        self.objects[key, ver] = data
        return data, ver
    def fetch(self, key, version, bound):
        data = self.objects[key, version]
        if len(data) > bound: raise ValueError("bound")
        return data


def archive(rows, day=DAY):
    store = Store()
    m = tier.scanner.archive_rows(rows, len(rows), day, store, batch_size=min(100, len(rows)))
    return store, dict(key=m["manifest_key"], version_id=m["manifest_version_id"], sha256=m["manifest_sha256"])


class ColdTierTest(unittest.TestCase):
    def setUp(self):
        self.rows = [row(1), row(2)]
        self.store, self.pointer = archive(self.rows)
        self.ids = [r["id"] for r in self.rows]

    def prepare(self):
        return tier.prepare_partition(self.pointer, self.store.fetch, self.ids, self.rows)

    def test_full_exact_retained_shape_and_restoration(self):
        p = self.prepare()
        self.assertEqual(len(p["rows"]), 2)
        self.assertEqual(set(p["rows"][0]), set(tier.STAGED_COLUMNS))
        self.assertNotIn("source_payload", p["rows"][0])
        self.assertEqual(tier.reconstruct_partition(p, self.pointer, self.store.fetch, self.ids), self.rows)

    def test_missing_or_duplicate_reviewed_id(self):
        for ids in (self.ids[:1], [self.ids[0], self.ids[0]], self.ids + [str(UUID(int=3))]):
            with self.subTest(ids=ids), self.assertRaises(tier.ArchiveError):
                tier.prepare_partition(self.pointer, self.store.fetch, ids, self.rows)

    def test_recent_day_is_not_eligible(self):
        today = datetime.now(UTC).date()
        recent = [row(1,today)]
        store, pointer = archive(recent,today)
        with self.assertRaisesRegex(tier.ArchiveError, "older than 90 days"):
            tier.prepare_partition(pointer,store.fetch,[recent[0]["id"]],recent)

    def test_missing_or_changed_hot_row(self):
        for hot in (self.rows[:1], [{**self.rows[0], "source_payload": '{"venue":"polymarket_us"}'}, self.rows[1]]):
            with self.subTest(), self.assertRaises(tier.ArchiveError):
                tier.prepare_partition(self.pointer, self.store.fetch, self.ids, hot)

    def test_retained_fields_digest_manifest_and_order_fail_closed(self):
        for change in ("price", "metrics", "full_row_sha256", "manifest", "order", "missing", "raw"):
            p = self.prepare()
            if change == "manifest": p["manifest"]["object_version"] = "other"
            elif change == "order": p["rows"].reverse()
            elif change == "missing": p["rows"].pop()
            elif change == "raw": p["rows"][0]["source_payload"] = "{}"
            else: p["rows"][0][change] = "bad"
            with self.subTest(change=change), self.assertRaises(tier.ArchiveError):
                tier.reconstruct_partition(p, self.pointer, self.store.fetch, self.ids)

    def test_corrupt_archive_rejected_after_prepare(self):
        p = self.prepare()
        manifest = json.loads(self.store.fetch(self.pointer["key"], self.pointer["version_id"], tier.verify.MAX_MANIFEST))
        part = manifest["parts"][0]
        self.store.objects[part["key"], part["version_id"]] = b"bad"
        with self.assertRaises(tier.ArchiveError):
            tier.reconstruct_partition(p, self.pointer, self.store.fetch, self.ids)

    def test_copy_sql_only_separate_catalog_and_no_raw_payload(self):
        p = self.prepare()
        sql = tier.stage_insert_sql(p, self.pointer, self.store.fetch, self.ids)
        self.assertIn("BEGIN;", sql)
        self.assertIn("COMMIT;", sql)
        self.assertNotIn("source_payload", sql)
        self.assertNotIn("shared.scanner_candidates", sql)
        self.assertNotIn("DELETE ", sql)
        self.assertNotIn("UPDATE ", sql)
        self.assertIn("INSERT INTO scanner_history_archive.scanner_candidates", sql)
        schema = Path(tier.__file__).with_name("cold-scanner-tier-schema.sql").read_text()
        self.assertNotIn("source_payload", schema)
        self.assertNotIn("shared.", schema)
        self.assertIn("REFERENCES scanner_history_archive.manifests", schema)


if __name__ == "__main__":
    unittest.main()
