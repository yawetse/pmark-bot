"""Verified copy-only compact scanner history preparation and reconstruction.

The catalog is additive and separate from the operational database tables.
No database/venue/S3 client or write-to-source entry point is provided. Fetch
is supplied exclusively by an independently authorized exact-version adapter.
Do not expose reconstructed raw rows to the public archive viewer.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from typing import Callable, Iterable

_spec = spec_from_file_location("verify_cold_scanner", Path(__file__).with_name("verify-scanner-archive.py"))
verify = module_from_spec(_spec)
_spec.loader.exec_module(verify)
scanner = verify.scanner
ArchiveError = verify.ArchiveError
RETAINED = tuple(column for column in scanner.COLUMNS if column != "source_payload")
STAGED_COLUMNS = (*RETAINED, "full_row_sha256")


def _canonical_retained(row: dict) -> dict:
    return {key: scanner.base.normalize(row[key]) for key in RETAINED}


def _digest(row: dict, day: date) -> str:
    return hashlib.sha256(scanner.row_digest(row, day)).hexdigest()


def _exact_ids(rows: list[dict], trusted_ids: Iterable[str]) -> None:
    expected = list(trusted_ids)
    actual = [row["id"] for row in rows]
    if len(expected) != len(actual) or any(not isinstance(i, str) for i in expected) or len(set(expected)) != len(expected) or sorted(expected) != actual:
        raise ArchiveError("Reviewed scope differs from complete pinned archive")


def prepare_partition(pointer: dict, fetch: Callable, trusted_ids: Iterable[str], hot_rows: list[dict]) -> dict:
    """Verify exact full archive, independently reviewed IDs and full hot overlap.

    A cold locator is not deletion approval. Omitted or conflicting rows fail
    before any compact result is produced; output contains no source_payload.
    """
    manifest, rows = verify.verify_run(pointer, fetch)
    _exact_ids(rows, trusted_ids)
    if len(hot_rows) != len(rows):
        raise ArchiveError("Full hot/cold overlap required")
    parity = verify.review_overlap(rows, hot_rows)
    if parity != {"cold_only": 0, "hot_only": 0, "exact_overlap": len(rows), "unique_rows": len(rows)}:
        raise ArchiveError("Full hot/cold overlap required")
    day = date.fromisoformat(manifest["date"])
    if day + timedelta(days=1) > datetime.now(UTC).date() - timedelta(days=90):
        raise ArchiveError("Only a complete historical day older than 90 days can be staged")
    return {
        "format": "scanner-compact/v1",
        "manifest": {
            "archive_day": manifest["date"],
            "object_key": pointer["key"],
            "object_version": pointer["version_id"],
            "manifest_sha256": pointer["sha256"],
            "logical_rows_sha256": manifest["logical_rows_sha256"],
            "row_count": len(rows),
        },
        "rows": [
            {**_canonical_retained(row), "full_row_sha256": _digest(row, day)}
            for row in rows
        ],
    }


def _validated_compact(partition: dict, pointer: dict, manifest: dict, rows: list[dict]) -> None:
    expected_manifest = {
        "archive_day": manifest["date"], "object_key": pointer["key"],
        "object_version": pointer["version_id"], "manifest_sha256": pointer["sha256"],
        "logical_rows_sha256": manifest["logical_rows_sha256"], "row_count": len(rows),
    }
    if set(partition) != {"format", "manifest", "rows"} or partition["format"] != "scanner-compact/v1" or partition["manifest"] != expected_manifest:
        raise ArchiveError("Compact catalog manifest mismatch")
    compact = partition["rows"]
    if not isinstance(compact, list) or len(compact) != len(rows):
        raise ArchiveError("Incomplete compact snapshot")
    day = date.fromisoformat(manifest["date"])
    for staged, original in zip(compact, rows, strict=True):
        if not isinstance(staged, dict) or set(staged) != set(STAGED_COLUMNS):
            raise ArchiveError("Unexpected compact row shape")
        # PostgreSQL readback must use the canonical JSONB text and UTC timestamp
        # representation supplied by the scanner archive serializer.
        expected = {**_canonical_retained(original), "full_row_sha256": _digest(original, day)}
        if staged != expected:
            raise ArchiveError("Compact retained-field or full-row digest mismatch")


def reconstruct_partition(partition: dict, pointer: dict, fetch: Callable, trusted_ids: Iterable[str]) -> list[dict]:
    """Rehydrate only after full exact pinned part, ID, retained-field and hash verification.

    Returns the original typed records for private, separately authorized
    migration/restore verification only (not a public API or live bot path).
    """
    manifest, rows = verify.verify_run(pointer, fetch)
    _exact_ids(rows, trusted_ids)
    day = date.fromisoformat(manifest["date"])
    if day + timedelta(days=1) > datetime.now(UTC).date() - timedelta(days=90):
        raise ArchiveError("Only a complete historical day older than 90 days can be staged")
    _validated_compact(partition, pointer, manifest, rows)
    return rows


def canonical_compact_readback(manifest: dict, rows: list[dict]) -> dict:
    """Normalize the exact SQL catalog projection without raw source bodies."""
    if set(manifest) != {"archive_day", "object_key", "object_version", "manifest_sha256", "logical_rows_sha256", "row_count"}:
        raise ArchiveError("Unexpected SQL manifest projection")
    converted = dict(manifest)
    if isinstance(converted["archive_day"], date):
        converted["archive_day"] = converted["archive_day"].isoformat()
    for col in ("manifest_sha256", "logical_rows_sha256"):
        if isinstance(converted[col], (bytes, memoryview)):
            converted[col] = bytes(converted[col]).hex()
    compact = []
    for row in rows:
        if set(row) != set(STAGED_COLUMNS):
            raise ArchiveError("Unexpected SQL column projection")
        value = dict(row)
        if isinstance(value["full_row_sha256"], (bytes, memoryview)):
            value["full_row_sha256"] = bytes(value["full_row_sha256"]).hex()
        compact.append({**_canonical_retained(value), "full_row_sha256": value["full_row_sha256"]})
    return {"format":"scanner-compact/v1", "manifest": converted, "rows": compact}


def _literal_json(value: object) -> str:
    """Hex-encode the validated data for a single-user staging rehearsal.

    Only safe ASCII hex enters the generated literal. Output is private,
    never committed. The production integration should use bound parameters.
    """
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return "convert_from(decode('" + data.hex() + "','hex'),'UTF8')::jsonb"


def stage_insert_sql(partition: dict, pointer: dict, fetch: Callable, trusted_ids: Iterable[str]) -> str:
    """Prepare a bounded additive PostgreSQL transaction for isolated staging.

    Reverify the complete pinned archive and compact output independently.
    It inserts only into the separate catalog, never modifies source rows.
    Any duplicate/constraint error rolls back the entire transaction.
    No source payload is included in generated SQL.
    """
    reconstruct_partition(partition, pointer, fetch, trusted_ids)
    man = _literal_json(partition["manifest"])
    sql = [
        "BEGIN;",
        "SET LOCAL lock_timeout = '1s';",
        "SET LOCAL statement_timeout = '30s';",
        "INSERT INTO scanner_history_archive.manifests (archive_day,object_key,object_version,manifest_sha256,logical_rows_sha256,row_count) "
        f"SELECT archive_day,object_key,object_version,decode(manifest_sha256,'hex'),decode(logical_rows_sha256,'hex'),row_count FROM jsonb_to_record({man}) AS m(archive_day date,object_key text,object_version text,manifest_sha256 text,logical_rows_sha256 text,row_count integer);",
    ]
    manifest_sha = partition["manifest"]["manifest_sha256"]
    rows = partition["rows"]
    for start in range(0, len(rows), 100):
        data = _literal_json(rows[start:start + 100])
        sql.append(
            "INSERT INTO scanner_history_archive.scanner_candidates (" + ",".join(RETAINED) + ",manifest_id,full_row_sha256) "
            "SELECT " + ",".join(f"r.{col}::jsonb" if col in ("strategy_names","metrics") else f"r.{col}" for col in RETAINED)
            + ",m.id,decode(r.full_row_sha256,'hex') "
            f"FROM jsonb_to_recordset({data}) AS r("
            + ",".join(f"{col} " + ("numeric(18,8)" if col in scanner.NUMERIC_COLUMNS else "timestamptz" if col == "created_at" else "text") for col in STAGED_COLUMNS)
            + ") CROSS JOIN scanner_history_archive.manifests m WHERE m.manifest_sha256=decode('" + manifest_sha + "','hex');"
        )
    sql.append(
        "DO $check$ BEGIN IF (SELECT count(*) FROM scanner_history_archive.scanner_candidates c "
        "JOIN scanner_history_archive.manifests m ON m.id=c.manifest_id "
        "WHERE m.manifest_sha256=decode('" + manifest_sha + "','hex')) <> "
        + str(len(rows)) + " THEN RAISE EXCEPTION 'Compact row count mismatch'; END IF; END $check$;"
    )
    sql.append("COMMIT;")
    return "\n".join(sql) + "\n"
