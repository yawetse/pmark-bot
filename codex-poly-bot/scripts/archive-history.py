#!/usr/bin/env python3
"""Standalone, operator-invoked, copy-only historical archive. Never starts niles.

The first allowlisted dataset is old shared.stock_bars (public market observations).
All source queries are read-only and use a repeatable-read snapshot. No deletion,
retention migration, trading imports, or automatic runtime/scheduler integration.
"""
from __future__ import annotations

import argparse
import base64
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable, Protocol
from uuid import uuid4

PREFIX = "historical-archive/v1"
TABLE = "shared.stock_bars"
MIN_AGE_DAYS = 90
MAX_ROWS = 1_000_000
MAX_BATCH = 1000
MAX_RAW_BYTES = 32 * 1024
MAX_OBJECT_BYTES = 64 * 1024 * 1024
SCHEMA = [
    ("id", "character varying"), ("environment", "character varying"),
    ("symbol", "character varying"), ("timeframe", "character varying"),
    ("bar_start_at", "timestamp with time zone"),
    ("open_price", "numeric"), ("high_price", "numeric"),
    ("low_price", "numeric"), ("close_price", "numeric"),
    ("volume", "numeric"), ("trade_count", "integer"), ("vwap", "numeric"),
    ("source", "character varying"), ("raw_payload", "jsonb"),
    ("imported_at", "timestamp with time zone"), ("created_at", "timestamp with time zone"),
]
COLUMNS = tuple(name for name, _ in SCHEMA)
# The stock-history importer only passes individual Alpaca market-bar payloads.
# Reject an unexpected schema or a richer/account-shaped payload, rather than
# copying it silently. Add more keys only after a separate classification review.
MARKET_BAR_KEYS = frozenset({"t", "timestamp", "o", "h", "l", "c", "v", "n", "vw"})
PREDICATE = "environment = %s AND bar_start_at >= %s AND bar_start_at < %s"
INVENTORY_SQL = """
SELECT n.nspname AS schema_name, c.relname AS table_name,
       pg_relation_size(c.oid) AS heap_main_bytes,
       pg_table_size(c.oid) AS table_bytes_including_toast,
       pg_indexes_size(c.oid) AS indexes_bytes,
       CASE WHEN c.reltoastrelid = 0 THEN 0
            ELSE pg_total_relation_size(c.reltoastrelid) END AS toast_total_bytes,
       pg_total_relation_size(c.oid) AS total_bytes,
       s.n_live_tup AS estimated_live_rows, s.n_dead_tup AS estimated_dead_rows,
       s.last_autovacuum, s.last_autoanalyze
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname IN ('shared', 'openai', 'claude') AND c.relkind = 'r'
ORDER BY pg_total_relation_size(c.oid) DESC, n.nspname, c.relname
"""

class ArchiveError(Exception):
    """Sanitized error; never propagate credentials, SQL values or payloads."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def normalize(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ArchiveError("Timezone-aware source timestamps required")
        return value.astimezone(UTC).isoformat(timespec="microseconds")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ArchiveError("Non-finite source numeric")
        return format(value, "f")
    return value


def row_bytes(row: dict[str, Any]) -> bytes:
    if set(row) != set(COLUMNS):
        raise ArchiveError("Stock-bar source column set changed; abort and review")
    return json_bytes([normalize(row[col]) for col in COLUMNS]) + b"\n"


def check_row(row: dict[str, Any], environment: str, day: date) -> bytes:
    encoded = row_bytes(row)
    if row["environment"] != environment or not isinstance(row["bar_start_at"], datetime) or row["bar_start_at"].astimezone(UTC).date() != day:
        raise ArchiveError("Source does not match environment and UTC partition")
    if any(not isinstance(row[col], str) or not row[col] or len(row[col].encode("utf-8")) > 512 for col in ("id", "environment", "symbol", "timeframe", "source")):
        raise ArchiveError("Unexpected source identifiers")
    raw = row["raw_payload"]
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_RAW_BYTES:
        raise ArchiveError("Unexpected market-bar payload size")
    try:
        payload = json.loads(raw, parse_float=Decimal)
        if not isinstance(payload, dict) or not set(payload) <= MARKET_BAR_KEYS or not {"o", "h", "l", "c", "v"} <= set(payload) or not ({"t", "timestamp"} & set(payload)):
            raise ValueError
        if any(isinstance(v, (dict, list, bool)) for v in payload.values()):
            raise ValueError
        if any(v is not None and not isinstance(v, (int, Decimal)) for k, v in payload.items() if k not in ("t", "timestamp")):
            raise ValueError
        if any(not isinstance(v, str) or len(v) > 64 for k, v in payload.items() if k in ("t", "timestamp")):
            raise ValueError
        for key in ("t", "timestamp"):
            if key in payload:
                stamp = datetime.fromisoformat(payload[key].replace("Z", "+00:00"))
                if stamp.tzinfo is None or stamp.astimezone(UTC) != row["bar_start_at"].astimezone(UTC):
                    raise ValueError
        if row["source"] != "alpaca market data api" and not (environment == "development" and row["source"] in ("synthetic", "synthetic-fixture") and row["id"].startswith("synthetic-")):
            raise ValueError
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9./_-]{0,31}", row["symbol"]) or not re.fullmatch(r"[0-9]+(?:Min|Hour|Day|Week|Month)", row["timeframe"]):
            raise ValueError
    except (ValueError, TypeError):
        raise ArchiveError("Unexpected market-bar JSON fields; classify before copying") from None
    return encoded


def arrow_schema():
    import pyarrow as pa
    stamp = pa.timestamp("us", tz="UTC")
    decimal = pa.decimal128(18, 8)
    return pa.schema([
        pa.field("id", pa.string(), nullable=False), pa.field("environment", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False), pa.field("timeframe", pa.string(), nullable=False),
        pa.field("bar_start_at", stamp, nullable=False),
        *[pa.field(name, decimal, nullable=False) for name in ("open_price", "high_price", "low_price", "close_price")],
        pa.field("volume", pa.decimal128(24, 8), nullable=False), pa.field("trade_count", pa.int32()),
        pa.field("vwap", decimal), pa.field("source", pa.string(), nullable=False),
        pa.field("raw_payload", pa.string(), nullable=False), pa.field("imported_at", stamp, nullable=False),
        pa.field("created_at", stamp, nullable=False),
    ])


def parquet_payload(rows: list[dict], environment: str, day: date) -> tuple[bytes, str]:
    import pyarrow as pa
    import pyarrow.parquet as pq
    digest = hashlib.sha256()
    for row in rows:
        digest.update(check_row(row, environment, day))
    sink = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows, schema=arrow_schema()), sink, compression="zstd", version="2.6")
    data = sink.getvalue().to_pybytes()
    if not data or len(data) > MAX_OBJECT_BYTES:
        raise ArchiveError("Parquet object exceeds byte limit")
    verify_parquet(data, len(rows), digest.hexdigest(), environment, day)
    return data, digest.hexdigest()


def verify_parquet(data: bytes, rows: int, expected_digest: str, environment: str, day: date) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    table = pq.ParquetFile(pa.BufferReader(data)).read()
    if table.schema != arrow_schema() or table.num_rows != rows:
        raise ArchiveError("Parquet schema or row count mismatch")
    digest = hashlib.sha256()
    for row in table.to_pylist():
        digest.update(check_row(row, environment, day))
    if digest.hexdigest() != expected_digest:
        raise ArchiveError("Parquet logical row digest mismatch")


class Store(Protocol):
    def put_verified(self, key: str, payload: bytes, content_type: str) -> tuple[bytes, str]: ...


class S3Store:
    """Immutable per-run objects, verified by exact version GET and SHA-256."""
    def __init__(self, client: Any, bucket: str, owner: str):
        self.client, self.bucket, self.owner = client, bucket, owner

    def preflight(self) -> None:
        # Read only: confirm bucket ownership, versioning, encryption, public block,
        # and retention separation before permitting a copy. Missing read permission
        # is a blocker, not a reason to relax the preflight.
        params = dict(Bucket=self.bucket, ExpectedBucketOwner=self.owner)
        if self.client.get_bucket_versioning(**params).get("Status") != "Enabled":
            raise ArchiveError("Archive requires bucket versioning enabled")
        blocks = self.client.get_public_access_block(**params)["PublicAccessBlockConfiguration"]
        if not all(blocks.get(name) is True for name in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")):
            raise ArchiveError("Archive requires all four public access blocks")
        alg = {r.get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm") for r in self.client.get_bucket_encryption(**params)["ServerSideEncryptionConfiguration"]["Rules"]}
        if alg != {"AES256"}:
            raise ArchiveError("Expected existing SSE-S3 AES256 bucket; review differing encryption")
        try:
            rules = self.client.get_bucket_lifecycle_configuration(**params).get("Rules", [])
        except self.client.exceptions.ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchLifecycleConfiguration":
                raise
            rules = []
        for rule in rules:
            if rule.get("Status") != "Enabled":
                continue
            fil = rule.get("Filter", {})
            rule_prefix = rule.get("Prefix", fil.get("Prefix", fil.get("And", {}).get("Prefix", ""))) or ""
            if not rule_prefix or (PREFIX + "/").startswith(rule_prefix) or rule_prefix.startswith(PREFIX + "/"):
                raise ArchiveError("Archive prefix overlaps a lifecycle rule; review retention before copying")

    def put_verified(self, key: str, payload: bytes, content_type: str) -> tuple[bytes, str]:
        checksum = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")
        params = dict(Bucket=self.bucket, Key=key, ExpectedBucketOwner=self.owner)
        result = self.client.put_object(**params, Body=payload, ContentType=content_type,
                                        IfNoneMatch="*", ServerSideEncryption="AES256",
                                        ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum)
        version = result.get("VersionId")
        if not version or version == "null":
            raise ArchiveError("Archive object has no immutable version")
        stored = self.client.get_object(**params, VersionId=version, ChecksumMode="ENABLED")
        stream = stored["Body"]
        try:
            if stored.get("ContentLength") != len(payload) or stored.get("VersionId") != version or stored.get("ServerSideEncryption") != "AES256" or stored.get("ChecksumSHA256") != checksum:
                raise ArchiveError("S3 object metadata, encryption, version or checksum mismatch")
            content = stream.read(len(payload) + 1)
        finally:
            stream.close()
        if content != payload:
            raise ArchiveError("S3 object read-back mismatch")
        return content, version


class LocalDemoStore:
    """Synthetic fixtures only: the same immutable publish/read-back contract."""
    def __init__(self, directory: Path):
        self.directory = directory

    def put_verified(self, key: str, payload: bytes, content_type: str) -> tuple[bytes, str]:
        path = self.directory / key
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(payload)
        stored = path.read_bytes()
        if stored != payload:
            raise ArchiveError("Local fixture read-back mismatch")
        return stored, sha256(stored)


def archive_rows(rows: Iterable[dict], expected_count: int, environment: str, day: date,
                 store: Store, batch_size: int = MAX_BATCH) -> dict:
    if environment not in ("production", "development") or not 0 <= expected_count <= MAX_ROWS or not 1 <= batch_size <= MAX_BATCH:
        raise ArchiveError("Run exceeds row or batch limit; review partition")
    run = str(uuid4())
    partition = f"environment={environment}/table=stock_bars/dt={day.isoformat()}/run={run}"
    data_prefix = f"{PREFIX}/data/{partition}/"
    manifest_key = f"{PREFIX}/manifests/{partition}/manifest.json"
    parts, batch = [], []
    digest = hashlib.sha256()
    previous_id, count = None, 0

    def flush() -> None:
        if not batch:
            return
        payload, rows_sha = parquet_payload(batch, environment, day)
        object_sha = sha256(payload)
        key = f"{data_prefix}part-{len(parts):06d}-{object_sha}.parquet"
        stored, version = store.put_verified(key, payload, "application/vnd.apache.parquet")
        if sha256(stored) != object_sha:
            raise ArchiveError("Read-back object digest mismatch")
        verify_parquet(stored, len(batch), rows_sha, environment, day)
        parts.append(dict(key=key, version_id=version, rows=len(batch), bytes=len(payload),
                          object_sha256=object_sha, logical_rows_sha256=rows_sha))
        batch.clear()

    for row in rows:
        encoded = check_row(row, environment, day)
        if previous_id is not None and row["id"] <= previous_id:
            raise ArchiveError("Duplicate or out-of-order source IDs")
        previous_id = row["id"]
        count += 1
        if count > expected_count:
            raise ArchiveError("Source row count exceeded snapshot count")
        digest.update(encoded)
        batch.append(row)
        if len(batch) == batch_size:
            flush()
    flush()
    if count != expected_count or sum(p["rows"] for p in parts) != count:
        raise ArchiveError("Source and verified Parquet row counts differ; no manifest published")
    manifest = dict(format_version=1, dataset=TABLE, environment=environment, utc_date=day.isoformat(),
                    run_id=run, data_prefix=data_prefix, row_count=count, source_snapshot_row_count=expected_count,
                    logical_rows_sha256=digest.hexdigest(), columns=list(COLUMNS), parquet_schema=str(arrow_schema()),
                    compression="zstd", parts=parts, created_at=datetime.now(UTC).isoformat(), status="verified-copy-only")
    encoded = json_bytes(manifest)
    stored, version = store.put_verified(manifest_key, encoded, "application/json")
    if stored != encoded:
        raise ArchiveError("Manifest read-back mismatch")
    return dict(manifest_key=manifest_key, manifest_version_id=version, manifest_sha256=sha256(encoded), **manifest)


def read_connection():
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row
    dsn = os.environ.get("NILES_ARCHIVE_DATABASE_URL")
    if not dsn:
        raise ArchiveError("NILES_ARCHIVE_DATABASE_URL must name an explicitly approved read-only database role")
    try:
        if conninfo_to_dict(dsn).get("sslmode") != "verify-full":
            raise ArchiveError("Source DSN must explicitly verify the PostgreSQL TLS server identity")
    except psycopg.Error:
        raise ArchiveError("Invalid read-only source DSN") from None
    conn = psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row)
    conn.read_only = True
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    return conn


def read_session(conn: Any) -> None:
    conn.execute("SET LOCAL statement_timeout = '120s'")
    conn.execute("SET LOCAL idle_in_transaction_session_timeout = '120s'")
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "on":
        raise ArchiveError("Database transaction is not read-only")
    if conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"] != "repeatable read":
        raise ArchiveError("Database transaction is not repeatable-read")


def inventory() -> list[dict]:
    with read_connection() as conn:
        read_session(conn)
        return [{k: normalize(v) for k, v in row.items()} for row in conn.execute(INVENTORY_SQL).fetchall()]


def archive_database(environment: str, day: date, store: Store) -> dict:
    start = datetime.combine(day, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    args = (environment, start, end)
    with read_connection() as conn:
        read_session(conn)
        actual = conn.execute("""SELECT column_name, data_type, numeric_precision, numeric_scale
            FROM information_schema.columns WHERE table_schema = 'shared' AND table_name = 'stock_bars'
            ORDER BY ordinal_position""").fetchall()
        if [(r["column_name"], r["data_type"]) for r in actual] != SCHEMA:
            raise ArchiveError("Source stock-bar columns differ from reviewed schema")
        if any(r["numeric_scale"] != 8 or r["numeric_precision"] != (24 if r["column_name"] == "volume" else 18) for r in actual if r["data_type"] == "numeric"):
            raise ArchiveError("Source stock-bar numeric precision changed")
        stats = conn.execute(f"SELECT count(*) AS row_count, coalesce(max(octet_length(raw_payload::text)), 0) AS max_raw_bytes FROM shared.stock_bars WHERE {PREDICATE}", args).fetchone()
        if stats["row_count"] > MAX_ROWS or stats["max_raw_bytes"] > MAX_RAW_BYTES:
            raise ArchiveError("Source partition exceeds reviewed limits")
        # Named server cursor bounds memory. Select JSONB as exact PostgreSQL text
        # (not a Python float-decoding round trip). SQL identifiers are static.
        projection = ", ".join("raw_payload::text AS raw_payload" if c == "raw_payload" else c for c in COLUMNS)
        with conn.cursor(name="niles_archive_stock_bars") as cursor:
            cursor.itersize = MAX_BATCH
            cursor.execute(f'SELECT {projection} FROM shared.stock_bars WHERE {PREDICATE} ORDER BY id COLLATE "C"', args)
            return archive_rows(cursor, stats["row_count"], environment, day, store)


def plan() -> dict:
    return {"archive_allowlist": [TABLE], "minimum_age_days": MIN_AGE_DAYS,
            "max_rows_per_utc_day": MAX_ROWS,
            "candidate_inventory_only": ["shared.dashboard_market_data_pulls", "shared.scanner_candidates", "shared.reasoning_outputs",
                                         "shared.pipeline_steps", "shared.tick_summaries", "shared.ai_usage_events", "shared.polymarket_gamma_markets",
                                         "shared.polymarket_chain_fill_events", "shared.venue_portfolio_snapshots", "shared.alpaca_broker_account_snapshots"],
            "retained_in_postgres": ["all source records", "orders", "fills", "positions", "trade/reconciliation history", "audit", "configuration", "checkpoint state"],
            "delete_enabled": False, "automatic_execution": False, "source_query_mode": "read-only repeatable-read"}


def demo(output: Path) -> dict:
    ts = datetime(2000, 1, 1, tzinfo=UTC)
    d = Decimal("123.45678901")
    rows = [dict(id=f"synthetic-{i}", environment="development", symbol="DEMO", timeframe="1Day", bar_start_at=ts,
                 open_price=d, high_price=d, low_price=d, close_price=d, volume=Decimal("1234567890123456.12345678"),
                 trade_count=None, vwap=d, source="synthetic-fixture", raw_payload='{"t":"2000-01-01T00:00:00Z","o":123.45678901,"h":123.45678901,"l":123.45678901,"c":123.45678901,"v":123}', imported_at=ts, created_at=ts) for i in range(3)]
    return archive_rows(rows, len(rows), "development", ts.date(), LocalDemoStore(output), batch_size=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("plan", help="Print allowlist and safety boundaries; no connections")
    subs.add_parser("inventory", help="Metadata-only PostgreSQL relation sizes; no S3")
    sample = subs.add_parser("demo", help="Synthetic local Parquet test; no network")
    sample.add_argument("--output-dir", type=Path, required=True)
    archive = subs.add_parser("archive-day", help="Explicit copy-only one-day market-bar export")
    archive.add_argument("--environment", choices=("production", "development"), required=True)
    archive.add_argument("--date", type=date.fromisoformat, required=True)
    archive.add_argument("--bucket", required=True)
    archive.add_argument("--expected-owner", required=True)
    archive.add_argument("--confirm-archive", action="store_true", help="Confirm reviewed data class, destination, read-only role and storage rights")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            result = plan()
        elif args.command == "demo":
            result = demo(args.output_dir)
        elif args.command == "inventory":
            result = inventory()
        else:
            if not args.confirm_archive or not re.fullmatch(r"[0-9]{12}", args.expected_owner):
                raise ArchiveError("Explicit archive confirmation and 12-digit expected owner required")
            if args.date + timedelta(days=1) > datetime.now(UTC).date() - timedelta(days=MIN_AGE_DAYS):
                raise ArchiveError("Archive must cover a complete UTC day at least 90 days old")
            if args.bucket != f"codex-poly-bot-{args.environment}-snapshots-{args.expected_owner}":
                raise ArchiveError("Bucket name differs from approved environment snapshot bucket")
            if not os.environ.get("NILES_ARCHIVE_DATABASE_URL"):
                raise ArchiveError("Explicit read-only source role required")
            import boto3
            from botocore.config import Config
            store = S3Store(boto3.client("s3", region_name="us-east-1", config=Config(connect_timeout=5, read_timeout=45, retries={"max_attempts": 2, "mode": "standard"})), args.bucket, args.expected_owner)
            store.preflight()
            result = archive_database(args.environment, args.date, store)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except ArchiveError as exc:
        print(f"Archive stopped: {exc}. No source deletion performed.", file=sys.stderr)
        return 1
    except Exception:
        # Library exceptions may include endpoint, credentials, query values or
        # source content. Deliberately omit raw exception output and traceback.
        print("Archive stopped: dependency, connection, storage or verification failure. No source deletion performed. Review authorized service diagnostics; incomplete runs must not be used.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
