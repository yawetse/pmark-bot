"""Synthetic consumer contract checks; never import or initialize the bot runtime."""
import __future__
import ast
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any
import unittest

from test_read_scanner_history import reader
from test_verify_scanner_archive import Store, row, DAY

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "backend/app/services/runtime_status_service.py"


def existing_read_functions():
    """Execute only the existing pure serializer and record hydration method.

    The AST extraction avoids importing application configuration, DB clients,
    worker startup, or trading services into the archive-only tests.
    """
    tree = ast.parse(RUNTIME.read_text())
    names = {"_safe_record_payload", "_pipeline_step_records"}
    selected = [node for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name in names]
    limit = next(node.value.value for node in tree.body
                 if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and
                         t.id == "DASHBOARD_PIPELINE_RECORD_ROW_LIMIT" for t in node.targets))
    ns = {"Any": Any, "Decimal": Decimal, "datetime": datetime,
          "Environment": SimpleNamespace,
          "PersistenceUnavailableError": type("Unavailable", (Exception,), {}),
          "DASHBOARD_PIPELINE_RECORD_ROW_LIMIT": limit}
    # Preserve the production module's postponed-annotation semantics when
    # compiling extracted functions without its runtime imports.
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(RUNTIME), "exec",
                 flags=__future__.annotations.compiler_flag, dont_inherit=True), ns)
    return ns


def sql_like(row):
    # PostgreSQL JSONB results are structured values, unlike the archive's
    # exact JSON text representation.
    return {k: json.loads(v) if k in reader.verify.scanner.JSON_COLUMNS else v
            for k, v in row.items()}


class ScannerHistoryConsumerParity(unittest.TestCase):
    def setUp(self):
        self.rows = [row(1), row(2)]
        self.rows[0]["metrics"] = '{"targetWallets":[],"volume":12,"minSideDepth":2,"hoursToResolution":4}'
        self.rows[0]["refusal_reason"] = "synthetic rejection"
        self.rows[1]["liquidity"] = Decimal("123.00000000")
        self.ids = [x["id"] for x in self.rows]
        self.store = Store()
        m = reader.verify.scanner.archive_rows(self.rows, len(self.rows), DAY, self.store, batch_size=1)
        self.pointer = dict(key=m["manifest_key"], version_id=m["manifest_version_id"],
                            sha256=m["manifest_sha256"])
        self.args = dict(environment="production", record_ids=self.ids[::-1],
                         selected_days={str(DAY): self.pointer},
                         archived_ids={x: str(DAY) for x in self.ids},
                         hot_rows=[], fetch=self.store.fetch)
        self.existing = existing_read_functions()

    def hot_details(self, rows, ids):
        calls = []
        def sql_rows(table, *, limit, newest_first, filters, ids):
            calls.append((table, limit, newest_first, filters, ids))
            return [sql_like(r) for r in rows if r["id"] in ids
                    and r["environment"] == filters["environment"]][:limit]
        svc = SimpleNamespace(registry=SimpleNamespace(state=SimpleNamespace(rows=sql_rows)))
        result = self.existing["_pipeline_step_records"](
            svc, environment=SimpleNamespace(value="production"),
            record_ids=ids, tables=(reader.TABLE,))
        self.assertEqual(calls, [(reader.TABLE, reader.MAX_IDS, True,
                                 {"environment": "production"}, set(ids))])
        return result

    def test_actual_sql_serializer_projected_field_parity_and_order(self):
        ids = self.ids[::-1]
        hot = self.hot_details(self.rows, ids)
        cold = reader.lookup(**self.args)
        self.assertEqual([x["id"] for x in cold], ids)
        self.assertEqual(
            [{**x, "record": {k: x["record"][k] for k in reader.FIELDS}} for x in hot],
            [{k: v for k, v in x.items() if k != "source"} for x in cold])
        self.assertEqual(cold[1]["record"]["created_at"], "2000-01-01T00:00:00+00:00")
        self.assertEqual(cold[0]["record"]["liquidity"], "123.00000000")

    def test_raw_linked_record_contract_is_intentionally_not_equivalent(self):
        # Scenario's linked-record JSON viewer and metrics-dependent read
        # presentation need a separately authorized contract. Do not expose
        # the excluded values or claim raw JSON parity.
        hot = self.hot_details(self.rows, self.ids[::-1])
        cold = reader.lookup(**self.args)
        excluded = set(reader.verify.scanner.COLUMNS) - set(reader.FIELDS)
        self.assertEqual(excluded, {"symbol", "market_id", "outcome_id",
                                    "strategy_names", "metrics", "source_payload"})
        self.assertEqual(set(hot[1]["record"]) - set(cold[1]["record"]), excluded)
        self.assertIsInstance(hot[1]["record"]["metrics"], dict)
        self.assertNotIn("metrics", cold[1]["record"])
        self.assertNotIn("source_payload", cold[1]["record"])

    def test_actual_activity_ui_ignores_archived_rejections_preserves_hot_acceptance(self):
        # Existing SQL remains responsible for non-archive rows, including all
        # accepted candidates. The offline adapter must not take those rows.
        accepted = {**row(3), "status": "accepted", "strategy_names": '["fixture"]'}
        ids = [self.ids[1], accepted["id"], self.ids[0]]
        original = self.hot_details([*self.rows, accepted], ids)
        projected = reader.lookup(**self.args)
        # Merge in the original request order, by table and ID.
        merged = [next(x for x in [*projected, original[1]] if x["id"] == i) for i in ids]
        command = ["node", "--experimental-strip-types", str(Path(__file__).with_name("check-scanner-history-ui.mjs"))]
        completed = subprocess.run(command, input=json.dumps({"original": original, "projected": merged}),
                                   text=True, capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("activity UI parity passed", completed.stdout)

    def test_missing_or_wrong_scope_never_looks_like_complete_history(self):
        self.assertRaises(reader.ArchiveError, reader.lookup,
                          **{**self.args, "record_ids": [*self.ids, row(3)["id"]]})
        self.assertRaises(reader.ArchiveError, reader.lookup,
                          **{**self.args, "hot_rows": [{**self.rows[0], "environment": "development"}]})
        self.assertRaises(reader.ArchiveError, reader.lookup,
                          **{**self.args, "hot_rows": [{**self.rows[0], "status": "accepted"}]})

if __name__ == "__main__":
    unittest.main()
