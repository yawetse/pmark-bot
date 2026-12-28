"""Synthetic-only display contract tests. No application or cloud connections."""
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from test_verify_scanner_archive import Store, row, DAY

HERE = Path(__file__).resolve().parent
spec = spec_from_file_location("linked_display", HERE.parent / "read-scanner-linked-display.py")
display = module_from_spec(spec)
spec.loader.exec_module(display)


def fixture(count=2):
    store = Store()
    rows = [row(i + 1) for i in range(count)]
    ids = [r["id"] for r in rows]
    m = display.reader.verify.scanner.archive_rows(rows, count, DAY, store, batch_size=10)
    pointer = dict(key=m["manifest_key"], version_id=m["manifest_version_id"], sha256=m["manifest_sha256"])
    args = dict(
        scope=dict(purpose=display.PURPOSE, environment="production",
                   table=display.reader.TABLE, record_ids=ids[::-1]),
        record_ids=ids[::-1], selected_days={str(DAY): pointer},
        archived_ids={i: str(DAY) for i in ids}, hot_rows=[rows[0]], fetch=store.fetch,
    )
    return args, store


class LinkedDisplay(unittest.TestCase):
    def test_exact_scope_and_minimum_fields(self):
        args, _ = fixture()
        result = display.read_display(**args)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["recordCount"], 2)
        self.assertEqual(result["displayedCount"], 2)
        self.assertEqual(result["omittedCount"], 0)
        self.assertEqual([r["id"] for r in result["records"]], args["record_ids"])
        self.assertEqual([r["source"] for r in result["records"]], ["verified_archive", "hot+verified_archive"])
        for r in result["records"]:
            self.assertEqual(set(r["record"]), set(display.DISPLAY_FIELDS))
            self.assertNotIn("price", r["record"])
            self.assertNotIn("metrics", r["record"])
            self.assertNotIn("source_payload", r["record"])

    def test_limit_explicit_and_count_before_limit(self):
        args, _ = fixture(26)
        r = display.read_display(**args)
        self.assertEqual((r["status"], r["recordCount"], r["displayedCount"], r["omittedCount"]),
                         ("partial", 26, 25, 1))
        self.assertEqual([x["id"] for x in r["records"]], args["record_ids"][:25])
        # A missing final row must not look like a valid truncated response.
        extra = row(999)["id"]
        ids = [*args["record_ids"], extra]
        result = display.read_display(**{**args, "record_ids": ids,
                                        "scope": {**args["scope"], "record_ids": ids}})
        self.assertEqual(result, display.unavailable())

    def test_denied_scope_never_fetches(self):
        args, _ = fixture()
        calls = []
        def fetch(*a):
            calls.append(a)
            raise AssertionError("not authorized")
        for scope, ids in (
            ({**args["scope"], "environment": "development"}, args["record_ids"]),
            ({**args["scope"], "purpose": "simulation"}, args["record_ids"]),
            ({**args["scope"], "table": "shared.other"}, args["record_ids"]),
            (args["scope"], args["record_ids"][:1]),
            (args["scope"], args["record_ids"][::-1]),
            (args["scope"], [*args["record_ids"], row(999)["id"]]),
            (None, args["record_ids"]),
            (args["scope"], ["not-a-canonical-id"]),
        ):
            with self.subTest(scope=scope, ids=ids):
                self.assertEqual(display.read_display(**{**args, "scope": scope, "record_ids": ids, "fetch": fetch}),
                                 display.unavailable())
        self.assertEqual(calls, [])

    def test_corrupt_conflict_and_missing_never_return_partial(self):
        args, store = fixture()
        bad = {str(DAY): {**args["selected_days"][str(DAY)], "sha256": "0" * 64}}
        for changes in ({"selected_days": bad},
                        {"hot_rows": [{**row(1), "display_name": "conflict"}]},
                        {"archived_ids": {}}):
            self.assertEqual(display.read_display(**{**args, **changes}), display.unavailable())
        store.objects.clear()
        self.assertEqual(display.read_display(**args), display.unavailable())

    def test_empty_explicit_scope(self):
        r = display.read_display(scope=dict(purpose=display.PURPOSE, environment="production",
                                             table=display.reader.TABLE, record_ids=[]),
                                 record_ids=[], selected_days={}, archived_ids={}, hot_rows=[],
                                 fetch=lambda *a: self.fail("unexpected fetch"))
        self.assertEqual((r["status"], r["recordCount"], r["records"]), ("complete", 0, []))


# Bounded synthetic mock only. The test's trusted child uses no external I/O,
# starts with a small allowlisted environment, and sets OS limits before
# importing any archive code. No production worker or storage adapter is added.
def run_mock(mode, timeout=15):
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ}
    env.update({"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
                "ARROW_NUM_THREADS": "1", "PYTHONUNBUFFERED": "1"})
    try:
        p = subprocess.run([sys.executable, str(HERE / "scanner-display-worker-fixture.py"), mode],
                           capture_output=True, text=True, timeout=timeout, env=env)
        if p.returncode != 0:
            return display.unavailable(), ("exit", p.returncode)
        return json.loads(p.stdout), ("exit", 0)
    except subprocess.TimeoutExpired:
        return display.unavailable(), ("deadline", None)
    except ValueError:
        return display.unavailable(), ("invalid_output", None)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux OS resource-bound mock")
class WorkerBounds(unittest.TestCase):
    def test_verified_lookup_in_bounded_subprocess(self):
        result, outcome = run_mock("normal")
        self.assertEqual(outcome, ("exit", 0))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["displayedCount"], 2)

    def test_wall_deadline_kills_mock_and_returns_no_rows(self):
        self.assertEqual(run_mock("timeout", timeout=0.5), (display.unavailable(), ("deadline", None)))

    def test_address_space_exhaustion_returns_no_rows(self):
        self.assertEqual(run_mock("memory"), (display.unavailable(), ("exit", 42)))


if __name__ == "__main__":
    unittest.main()
