#!/usr/bin/env python3
"""Real PostgreSQL 18 synthetic-tier rehearsal in a newly initialized private cluster.

Uses stand-alone single-user mode: no sockets, external databases, AWS
credentials, operational imports, or production records. Prints aggregates
only. PG18_BIN must be the bin directory of a trusted PostgreSQL 18 install.
"""
from datetime import date, datetime
from decimal import Decimal
import base64
import json
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile

from test_cold_scanner_tier import tier, row, archive


def sql_line(sql):
    return " ".join(x.strip() for x in sql.splitlines() if x.strip() and not x.lstrip().startswith("--"))


class Standalone:
    def __init__(self, directory):
        self.bin = Path(os.environ["PG18_BIN"]).resolve()
        self.data = Path(directory) / "data"
        version = subprocess.check_output([str(self.bin / "postgres"), "--version"], text=True).strip()
        if not re.search(r"PostgreSQL\) 18\.", version): raise RuntimeError("PostgreSQL 18 required")
        self.version = version
        cmd = [str(self.bin / "initdb"), "-D", str(self.data), "--no-locale", "-A", "trust", "--encoding", "UTF8", "--no-instructions"]
        if os.getenv("PG18_SHARE"): cmd += ["-L", os.environ["PG18_SHARE"]]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)

    def execute(self, text, *, expect_error=False):
        p = subprocess.run([str(self.bin / "postgres"), "--single", "-D", str(self.data), "postgres"],
                           input=text + "\n", text=True, capture_output=True, timeout=90)
        combined = p.stdout + p.stderr
        error = p.returncode != 0 or "ERROR:" in combined or "FATAL:" in combined
        if error != expect_error:
            # Never output row values on an error; fixture error class only.
            detail = next((x[:180] for x in p.stderr.splitlines() if "ERROR:" in x or "FATAL:" in x), "")
            raise RuntimeError("Unexpected PostgreSQL rehearsal outcome: " + detail)
        return p.stdout

    def result(self, text):
        out = self.execute(text)
        found = [line.split('result = "', 1)[1].rsplit('"\t(typeid', 1)[0] for line in out.splitlines() if 'result = "' in line]
        if len(found) != 1: raise RuntimeError("Missing unique SQL result")
        return json.loads(found[0])


def pg_type(col):
    if col in tier.scanner.NUMERIC_COLUMNS: return "numeric(18,8)"
    if col in tier.scanner.JSON_COLUMNS: return "jsonb"
    if col == "created_at": return "timestamptz"
    return "varchar"


def full_schema(name):
    nullable = {"symbol", "market_id", "outcome_id", "refusal_reason", *tier.scanner.NUMERIC_COLUMNS}
    fields = [f"{c} {pg_type(c)}" + (" PRIMARY KEY" if c == "id" else "" if c in nullable else " NOT NULL") for c in tier.scanner.COLUMNS]
    return f"CREATE TABLE {name} ({','.join(fields)});\nCREATE INDEX {name}_env_venue_status ON {name}(environment,venue,status);"


def fixture_insert(name, rows):
    statements = []
    cols = tier.scanner.COLUMNS
    for start in range(0, len(rows), 100):
        data = [{col: tier.scanner.base.normalize(r[col]) for col in cols} for r in rows[start:start+100]]
        literal = tier._literal_json(data)
        projection = ",".join(f"r.{c}::jsonb" if c in tier.scanner.JSON_COLUMNS else f"r.{c}" for c in cols)
        fields = ",".join(c+" "+("text" if c in tier.scanner.JSON_COLUMNS else pg_type(c)) for c in cols)
        statements.append(f"INSERT INTO {name}({','.join(cols)}) SELECT {projection} FROM jsonb_to_recordset({literal}) AS r({fields});")
    return "\n".join(statements)


def query_projection(cols):
    return ",".join(f"c.{c}::text AS {c}" if c in (*tier.scanner.JSON_COLUMNS,*tier.scanner.NUMERIC_COLUMNS) else f"c.{c}" for c in cols)


def typed(rows):
    for r in rows:
        for c in tier.scanner.NUMERIC_COLUMNS:
            if r[c] is not None: r[c] = Decimal(r[c])
        r["created_at"] = datetime.fromisoformat(r["created_at"])
    return rows


def bench(pg, label, day, payload_size, start_id, count=2000):
    full, restored = "fixture_full_"+label, "fixture_restore_"+label
    generator = random.Random(41)
    fixture = [row(start_id+i, day, base64.b64encode(generator.randbytes(payload_size)).decode()) for i in range(count)]
    pg.execute(full_schema(full) + "\n" + fixture_insert(full, fixture))
    # Use actual PostgreSQL JSONB text, numeric scale, timestamp precision for archive.
    hot = typed(pg.result(f"SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT {query_projection(tier.scanner.COLUMNS)} FROM {full} c) q;"))
    store, pointer = archive(hot, day)
    ids = [x["id"] for x in hot]
    compact = tier.prepare_partition(pointer, store.fetch, ids, hot)
    ddl = Path(tier.__file__).with_name("cold-scanner-tier-schema.sql").read_text()
    pg.execute(sql_line(ddl) + "\n" + tier.stage_insert_sql(compact,pointer,store.fetch,ids))
    # A repeated insert is intentionally conflicting; whole transaction must roll back.
    pg.execute(tier.stage_insert_sql(compact,pointer,store.fetch,ids), expect_error=True)
    manifest = pg.result("SELECT json_build_object('archive_day',archive_day,'object_key',object_key,'object_version',object_version,'manifest_sha256',encode(manifest_sha256,'hex'),'logical_rows_sha256',encode(logical_rows_sha256,'hex'),'row_count',row_count)::text AS result FROM scanner_history_archive.manifests;")
    actual = typed(pg.result("SELECT jsonb_agg(q ORDER BY id)::text AS result FROM (SELECT "+query_projection(tier.RETAINED)+",encode(full_row_sha256,'hex') AS full_row_sha256 FROM scanner_history_archive.scanner_candidates c) q;"))
    readback = tier.canonical_compact_readback(manifest, actual)
    assert readback == compact
    recovered = tier.reconstruct_partition(readback,pointer,store.fetch,ids)
    pg.execute(full_schema(restored) + "\n" + fixture_insert(restored,recovered))
    parity = pg.result(
        f"SELECT json_build_object('original',(SELECT count(*) FROM {full}),'compact',(SELECT count(*) FROM scanner_history_archive.scanner_candidates),"
        f"'restored',(SELECT count(*) FROM {restored}),'missing_or_changed',(SELECT count(*) FROM ((SELECT * FROM {full} EXCEPT ALL SELECT * FROM {restored}) UNION ALL (SELECT * FROM {restored} EXCEPT ALL SELECT * FROM {full})) x),"
        f"'retained_mismatch',(SELECT count(*) FROM {full} f JOIN scanner_history_archive.scanner_candidates c USING(id) WHERE ROW({','.join('f.'+k for k in tier.RETAINED)}) IS DISTINCT FROM ROW({','.join('c.'+k for k in tier.RETAINED)})))::text AS result;"
    )
    assert parity == {"original":count,"compact":count,"restored":count,"missing_or_changed":0,"retained_mismatch":0}
    sizes = pg.result(
        f"SELECT json_build_object('full_total',pg_total_relation_size('{full}'),'full_heap',pg_relation_size('{full}'),'full_index',pg_indexes_size('{full}'),"
        "'compact_candidates_total',pg_total_relation_size('scanner_history_archive.scanner_candidates'),"
        "'compact_heap',pg_relation_size('scanner_history_archive.scanner_candidates'),"
        "'compact_index',pg_indexes_size('scanner_history_archive.scanner_candidates'),"
        "'manifest_total',pg_total_relation_size('scanner_history_archive.manifests'),"
        f"'source_column_avg',(SELECT round(avg(pg_column_size(source_payload)),2) FROM {full}))::text AS result;"
    )
    full_plan = pg.execute(f"EXPLAIN SELECT id,display_name,status FROM {full} WHERE id='{ids[count//2]}';")
    compact_plan = pg.execute(f"EXPLAIN SELECT id,display_name,status FROM scanner_history_archive.scanner_candidates WHERE id='{ids[count//2]}';")
    assert "Index Scan" in full_plan and "Index Scan" in compact_plan
    pg.execute(f"ALTER SCHEMA scanner_history_archive RENAME TO fixture_archive_{label};")
    cold_total=sizes["compact_candidates_total"]+sizes["manifest_total"]
    return {"profile":label,"rows":count,"full_total_bytes":sizes["full_total"],"compact_total_bytes_including_manifest":cold_total,
            "full_heap_bytes":sizes["full_heap"],"full_index_bytes":sizes["full_index"],"compact_heap_bytes":sizes["compact_heap"],
            "compact_index_bytes":sizes["compact_index"],"manifest_total_bytes":sizes["manifest_total"],
            "source_column_avg_bytes":sizes["source_column_avg"],"full_allocated_bytes_per_row":round(sizes["full_total"]/count,1),
            "compact_allocated_bytes_per_row":round(cold_total/count,1),"relative_savings_percent":round(100*(1-cold_total/sizes["full_total"]),1),
            "both_primary_key_index_plans":True,"exact_typed_restore_rows":parity["restored"],"mismatch":0}


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="cold-tier-pg18-fixture-") as d:
        pg=Standalone(d)
        result=[bench(pg,"small",date(2000,1,1),48,1),
                bench(pg,"medium",date(2000,1,2),400,5000),
                bench(pg,"large",date(2000,1,3),1400,10000)]
        print(json.dumps({"postgres":pg.version,"synthetic_only":True,"profiles":result}))
