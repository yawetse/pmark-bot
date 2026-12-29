#!/usr/bin/env python3
"""Offline, exact-ID historical scanner detail adapter. No runtime integration.

The trusted catalog comes from the reviewed archive inventory, not from an
HTTP request or an object listing. Call only for explicitly archived IDs.
"""
from datetime import UTC, date
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Callable
from uuid import UUID

spec = spec_from_file_location("verify_scanner", Path(__file__).with_name("verify-scanner-archive.py"))
verify = module_from_spec(spec)
spec.loader.exec_module(verify)
ArchiveError = verify.ArchiveError

MAX_IDS = 1000  # existing pipeline detail per-table limit
MAX_DAYS = 4
MAX_FETCH_BYTES = 128 * 1024 * 1024
MAX_TOTAL_LOGICAL_BYTES = 128 * 1024 * 1024
TABLE = "shared.scanner_candidates"
# Existing report columns plus environment: no raw JSON, wallet data or payloads.
FIELDS = ("id", "scanner_run_id", "environment", "venue", "instrument_id",
          "display_name", "status", "refusal_reason", "price", "liquidity",
          "spread", "hours_to_resolution", "created_at")


def _id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ArchiveError("Expected canonical candidate UUID")
    return value


def _project(row, source):
    # Match the existing SQL detail serializer on reviewed UTC timestamp and
    # fixed-scale numeric columns. Archive hashing remains canonical and unchanged.
    record = {k: verify.scanner.base.normalize(row[k]) for k in FIELDS}
    record["created_at"] = row["created_at"].astimezone(UTC).isoformat()
    return {"table": TABLE, "id": row["id"], "record": record, "source": source}


def lookup(*, environment: str, record_ids: list[str], selected_days: dict,
           archived_ids: dict[str, str], hot_rows: list[dict],
           fetch: Callable[[str, str, int], bytes]) -> list[dict]:
    """Resolve one scoped request, or raise without returning partial records.

    selected_days: trusted UTC day -> independently pinned manifest pointer.
    archived_ids: trusted subset of the requested IDs -> expected archive day.
    hot_rows: typed source-column rows for requested IDs from one scoped SQL
    snapshot (JSONB exact text, Decimal numerics, aware timestamps). This is
    *not* a general SQL adapter: accepted/other-venue rows stay on the original
    SQL path. Missing IDs, hot/cold conflicts, or incomplete archives fail closed.
    Output order follows request order, with one record per ID.
    """
    try:
        if environment != "production":
            raise ArchiveError("Unsupported environment for reviewed archive")
        if not isinstance(record_ids, list) or len(record_ids) > MAX_IDS:
            raise ArchiveError("Candidate request exceeds bound")
        if not isinstance(hot_rows, list) or len(hot_rows) > MAX_IDS:
            raise ArchiveError("Hot snapshot exceeds bound")
        wanted = list(dict.fromkeys(_id(x) for x in record_ids))
        if not isinstance(selected_days, dict) or len(selected_days) > MAX_DAYS or not isinstance(archived_ids, dict) or len(archived_ids) > MAX_IDS:
            raise ArchiveError("Archive selection exceeds bound")
        if not set(archived_ids) <= set(wanted):
            raise ArchiveError("Archive ID catalog outside requested IDs")
        days = set(archived_ids.values())
        if days != set(selected_days):
            raise ArchiveError("Select exactly the reviewed days for requested archive IDs")
        for day in days:
            if str(date.fromisoformat(day)) != day:
                raise ArchiveError("Expected canonical UTC day")
        hot = {}
        for row in hot_rows:
            ident = _id(row["id"])
            if ident not in wanted or ident in hot:
                raise ArchiveError("Unexpected or duplicate hot ID")
            day = row["created_at"].astimezone(UTC).date()
            verify.scanner.row_digest(row, day)
            hot[ident] = row

        remaining = MAX_FETCH_BYTES
        def bounded_fetch(key, version, bound):
            nonlocal remaining
            if bound > remaining:
                raise ArchiveError("Archive request fetch budget exceeded")
            data = fetch(key, version, bound)
            if not isinstance(data, bytes) or len(data) > bound:
                raise ArchiveError("Archive fetch contract violated")
            remaining -= len(data)
            return data

        seen = set()
        cold = {}
        total_logical = 0
        for day in sorted(days):
            m, rows = verify.verify_run(selected_days[day], bounded_fetch)
            if m["date"] != day:
                raise ArchiveError("Manifest does not match selected UTC day")
            for row in rows:
                ident = _id(row["id"])
                if ident in seen:
                    raise ArchiveError("Duplicate ID across selected days")
                seen.add(ident)
                total_logical += len(verify.scanner.row_digest(row, date.fromisoformat(day)))
                if total_logical > MAX_TOTAL_LOGICAL_BYTES:
                    raise ArchiveError("Archive request logical budget exceeded")
                if ident not in wanted:
                    continue
                if archived_ids.get(ident) != day:
                    raise ArchiveError("Requested ID disagrees with trusted archive inventory")
                cold[ident] = row
            if not {i for i, d in archived_ids.items() if d == day} <= cold.keys():
                raise ArchiveError("Cataloged candidate missing from verified archive")

        verify.review_overlap(list(cold.values()), list(hot.values()))
        if not set(wanted) <= hot.keys() | cold.keys():
            raise ArchiveError("Historical candidate unavailable")
        return [_project(hot[i] if i in hot else cold[i],
                         "hot+verified_archive" if i in hot and i in cold
                         else "hot" if i in hot else "verified_archive")
                for i in wanted]
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError("Historical candidate lookup failed") from exc
