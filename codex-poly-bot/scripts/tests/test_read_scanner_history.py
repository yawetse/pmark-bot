from datetime import date
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest
from unittest.mock import patch

from test_verify_scanner_archive import Store, row, DAY

spec = spec_from_file_location("read_scanner_history", Path(__file__).resolve().parents[1] / "read-scanner-history.py")
reader = module_from_spec(spec)
spec.loader.exec_module(reader)


class ReadHistory(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.rows = [row(1), row(2)]
        self.ids = [r["id"] for r in self.rows]
        self.pointer = self.archive(self.rows, DAY)
        self.args = dict(environment="production", record_ids=self.ids[:],
                         selected_days={str(DAY): self.pointer},
                         archived_ids={i: str(DAY) for i in self.ids},
                         hot_rows=[], fetch=self.store.fetch)

    def archive(self, rows, day):
        m = reader.verify.scanner.archive_rows(rows, len(rows), day, self.store, batch_size=1)
        return dict(key=m["manifest_key"], version_id=m["manifest_version_id"], sha256=m["manifest_sha256"])

    def query(self, **kwargs):
        return reader.lookup(**{**self.args, **kwargs})

    def test_verified_historical_lookup_and_projection(self):
        result = self.query(record_ids=[self.ids[1], self.ids[0], self.ids[1]],
                            hot_rows=[row(1)])
        self.assertEqual([r["id"] for r in result], self.ids[::-1])
        self.assertEqual([r["source"] for r in result], ["verified_archive", "hot+verified_archive"])
        self.assertEqual(result[0]["record"]["price"], "0.12345678")
        self.assertEqual(result[0]["table"], "shared.scanner_candidates")
        self.assertEqual(set(result[0]["record"]), set(reader.FIELDS))
        self.assertNotIn("source_payload", result[0]["record"])

    def test_mixed_hot_only_and_cold(self):
        third = row(3)
        result = self.query(record_ids=[third["id"], *self.ids], hot_rows=[third])
        self.assertEqual(result[0]["source"], "hot")
        self.assertEqual(len(result), 3)

    def test_empty_and_hot_only(self):
        self.assertEqual(self.query(record_ids=[], archived_ids={}, selected_days={}), [])
        self.assertEqual(self.query(record_ids=[self.ids[0]], archived_ids={},
                                    selected_days={}, hot_rows=[row(1)])[0]["source"], "hot")

    def test_unavailable_and_catalog_mismatch(self):
        missing = row(3)["id"]
        for changes in (dict(record_ids=[*self.ids, missing]),
                        dict(record_ids=[*self.ids, missing], archived_ids={**self.args["archived_ids"], missing: str(DAY)}),
                        dict(archived_ids={self.ids[0]: str(DAY)}),
                        dict(selected_days={})):
            with self.subTest(changes=changes), self.assertRaises(reader.ArchiveError):
                self.query(**changes)

    def test_wrong_scope_and_conflicted_overlap(self):
        for changes in (dict(environment="development"),
                        dict(hot_rows=[{**row(1), "status": "accepted"}]),
                        dict(hot_rows=[{**row(1), "price": Decimal("0.20000000")}]),
                        dict(hot_rows=[row(1), row(1)])):
            with self.subTest(changes=changes), self.assertRaises(reader.ArchiveError):
                self.query(**changes)

    def test_corrupt_or_missing_archive_never_hides_behind_hot(self):
        for pointer in ({**self.pointer, "sha256": "0" * 64},
                        {**self.pointer, "version_id": "missing"}):
            with self.assertRaises(reader.ArchiveError):
                self.query(selected_days={str(DAY): pointer}, hot_rows=self.rows)

    def test_cross_day_duplicate_id_fails(self):
        day2 = date(2000, 1, 2)
        third = row(3, day2)
        pointer2 = self.archive([row(1, day2), third], day2)
        with self.assertRaises(reader.ArchiveError):
            self.query(record_ids=[*self.ids, third["id"]],
                       selected_days={str(DAY): self.pointer, str(day2): pointer2},
                       archived_ids={**self.args["archived_ids"], third["id"]: str(day2)})

    def test_bounded_fetch_and_request(self):
        with patch.object(reader, "MAX_FETCH_BYTES", 1), self.assertRaises(reader.ArchiveError):
            self.query()
        with patch.object(reader, "MAX_IDS", 1), self.assertRaises(reader.ArchiveError):
            self.query()
        with patch.object(reader, "MAX_TOTAL_LOGICAL_BYTES", 1), self.assertRaises(reader.ArchiveError):
            self.query()
        with patch.object(reader, "MAX_DAYS", 0), self.assertRaises(reader.ArchiveError):
            self.query()


if __name__ == "__main__":
    unittest.main()
