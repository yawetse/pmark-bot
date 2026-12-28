from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID

spec = spec_from_file_location("verify_scanner", Path(__file__).resolve().parents[1] / "verify-scanner-archive.py")
v = module_from_spec(spec)
spec.loader.exec_module(v)
DAY = date(2000, 1, 1)


def row(i, day=DAY):
    return dict(id=str(UUID(int=i)), scanner_run_id=str(UUID(int=100)),
                environment="production", venue="polymarket_us", instrument_id="fixture",
                display_name="Synthetic fixture", symbol=None, market_id="fixture",
                outcome_id="fixture", status="rejected", refusal_reason="synthetic",
                strategy_names="[]", price=Decimal("0.12345678"), liquidity=None,
                spread=None, hours_to_resolution=None, metrics='{"targetWallets":[]}',
                source_payload='{"venue":"polymarket_us"}',
                created_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC))


class Store:
    def __init__(self):
        self.objects = {}
    def put_verified(self, key, data, kind):
        version = hashlib.sha256(data).hexdigest()
        self.objects[(key, version)] = data
        return data, version
    def fetch(self, key, version, bound):
        data = self.objects[(key, version)]
        if len(data) > bound:
            raise ValueError("bound")
        return data


class VerifyScanner(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.rows = [row(1), row(2)]
        self.m = v.scanner.archive_rows(self.rows, 2, DAY, self.store, batch_size=1)
        self.pointer = dict(key=self.m["manifest_key"], version_id=self.m["manifest_version_id"], sha256=self.m["manifest_sha256"])
    def run_verify(self):
        return v.verify_run(self.pointer, self.store.fetch)
    def replace_manifest(self, **overrides):
        original = json.loads(self.store.fetch(self.pointer["key"], self.pointer["version_id"], v.MAX_MANIFEST))
        original.update(overrides)
        data = v.scanner.base.json_bytes(original)
        _, version = self.store.put_verified(self.pointer["key"], data, "application/json")
        self.pointer.update(version_id=version, sha256=version)
    def test_complete_exact_restore_and_overlap(self):
        m, rows = self.run_verify()
        self.assertEqual(rows, self.rows)
        self.assertEqual(v.review_selection([(m, rows)]), {"selected_days": 1, "unique_rows": 2})
        self.assertEqual(v.review_overlap(rows, [row(2), row(3)]), {"cold_only": 1, "hot_only": 1, "exact_overlap": 1, "unique_rows": 3})
    def test_duplicate_partition_and_mismatched_overlap(self):
        run = self.run_verify()
        with self.assertRaises(v.ArchiveError):
            v.review_selection([run, run])
        with self.assertRaises(v.ArchiveError):
            v.review_overlap(run[1], [{**row(1), "price": Decimal("0.20000000")}])
    def test_wrong_pointer_digest(self):
        self.pointer["sha256"] = "0" * 64
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_wrong_version(self):
        # A real adapter must enforce version; nonexistent version is rejected.
        self.pointer["version_id"] = "absent"
        with self.assertRaises(Exception): self.run_verify()
    def test_corrupt_part(self):
        p = self.m["parts"][0]
        self.store.objects[(p["key"], p["version_id"])] = b"x" * p["bytes"]
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_scope_mismatch(self):
        self.replace_manifest(venue="alpaca")
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_missing_part(self):
        self.replace_manifest(parts=self.m["parts"][:1])
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_path_escape(self):
        parts = [dict(p) for p in self.m["parts"]]
        parts[0]["key"] = "../outside.parquet"
        self.replace_manifest(parts=parts)
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_reordered_parts(self):
        self.replace_manifest(parts=self.m["parts"][::-1])
        with self.assertRaises(v.ArchiveError): self.run_verify()
    def test_uncompressed_metadata_budget_and_small_batches(self):
        with patch.object(v, "MAX_PARQUET_UNCOMPRESSED_BYTES", 1):
            with self.assertRaisesRegex(v.ArchiveError, "uncompressed byte budget"):
                self.run_verify()
        m = v.scanner.archive_rows(self.rows, len(self.rows), DAY, self.store, batch_size=2)
        pointer = dict(key=m["manifest_key"], version_id=m["manifest_version_id"],
                       sha256=m["manifest_sha256"])
        self.assertEqual(len(m["parts"]), 1)
        with patch.object(v, "DECODE_BATCH_ROWS", 1):
            self.assertEqual(v.verify_run(pointer, self.store.fetch)[1], self.rows)

    def test_logical_digest_mismatch(self):
        self.replace_manifest(logical_rows_sha256="0"*64)
        with self.assertRaises(v.ArchiveError): self.run_verify()


if __name__ == "__main__":
    unittest.main()
