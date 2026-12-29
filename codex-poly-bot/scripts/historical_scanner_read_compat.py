"""Staging-only compatibility reader for existing historical dashboard queries.

Not registered in the app or its persistence layer. All inputs are controlled by
an independently scoped read-only adapter; no live DB/S3 client or route is
provided here. Never connect this to operational scanner/strategy/order paths.
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
import json
import re
from pathlib import Path
from typing import Callable

_spec = spec_from_file_location("cold_scanner_read_tier", Path(__file__).with_name("cold_scanner_tier.py"))
tier = module_from_spec(_spec)
_spec.loader.exec_module(tier)
TABLE = "shared.scanner_candidates"
MAX_LIMIT = 1000
MAX_LINK_IDS = 10000
MAX_PARTITIONS = 8
MAX_ARCHIVE_ROWS = 20000


class HistoricalReadUnavailable(RuntimeError):
    """A selected historical read cannot be completed safely; not an empty result."""


def _unavailable():
    return HistoricalReadUnavailable("Historical scanner records unavailable")


def order_key(row):
    created = row.get("created_at")
    ident = row.get("id")
    if not isinstance(created, datetime) or created.tzinfo is None or not isinstance(ident, str) or not ident:
        raise _unavailable()
    return created.astimezone(UTC), ident


def native_row(raw):
    """Restore the existing SQLAlchemy row shape, not archive storage JSON text."""
    if set(raw) != set(tier.scanner.COLUMNS):
        raise _unavailable()
    out = {key: raw[key] for key in tier.scanner.COLUMNS}
    for column in tier.scanner.JSON_COLUMNS:
        if isinstance(out[column], str):
            out[column] = json.loads(out[column])
    for column in tier.scanner.NUMERIC_COLUMNS:
        if out[column] is not None and not isinstance(out[column], Decimal):
            raise _unavailable()
    return out


def _checked_page(rows, *, environment, ids, before, limit, header):
    if not isinstance(rows, list) or len(rows) > limit:
        raise _unavailable()
    fields = {"id", "environment", "created_at", "manifest_id", "full_row_sha256"} if header else set(tier.scanner.COLUMNS)
    for row in rows:
        if set(row) != fields or row.get("environment") != environment or (ids is not None and row.get("id") not in ids):
            raise _unavailable()
        if before is not None and not order_key(row) < before:
            raise _unavailable()
        if header and (type(row["manifest_id"]) is not int or row["manifest_id"] < 1 or not isinstance(row["full_row_sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", row["full_row_sha256"]) is None):
            raise _unavailable()
    keys = [order_key(row) for row in rows]
    if keys != sorted(keys, reverse=True) or len({row["id"] for row in rows}) != len(rows):
        raise _unavailable()
    return {row["id"]: row for row in rows}


class HistoricalScannerReadCompat:
    """Merge bounded hot and compact SQL pages before the original dashboard limit.

    ``hot_page`` and ``compact_page`` must independently apply the exact ID,
    environment, cursor, limit and SQL ordering (created_at DESC, id DESC).
    ``partition`` accepts only a server-selected manifest ID and returns
    (trusted pointer, fetch, complete compact catalog). It must not accept
    request-supplied object keys or expose raw objects to untrusted callers.
    All three callbacks must share a consistent read snapshot in a live adapter.
    This fixture does not grant access; the actual dashboard gate runs first.
    """

    def __init__(self, *, hot_page: Callable, compact_page: Callable, partition: Callable):
        self.hot_page = hot_page
        self.compact_page = compact_page
        self.partition = partition

    def rows(self, *, environment, limit, ids=None, before=None):
        try:
            if environment != "production":
                raise _unavailable()
            if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
                raise _unavailable()
            if ids is not None:
                if not isinstance(ids, set) or len(ids) > MAX_LINK_IDS or any(not isinstance(i, str) or not i for i in ids):
                    raise _unavailable()
                if not ids:
                    return []
            if before is not None:
                if not isinstance(before, tuple) or len(before) != 2:
                    raise _unavailable()
                before = order_key({"created_at": before[0], "id": before[1]})
            shared = dict(environment=environment, ids=ids, before=before, limit=limit)
            hot = _checked_page(self.hot_page(**shared), **shared, header=False)
            cold = _checked_page(self.compact_page(**shared), **shared, header=True)
            # Look up overlapping IDs on both sides without the cursor or the
            # top-N cutoff. A conflicting timestamp must not hide an overlap.
            def peers(page, callback, header):
                wanted=set(page)
                if not wanted:
                    return {}
                scope=dict(environment=environment, ids=wanted, before=None, limit=len(wanted))
                return _checked_page(callback(**scope), **scope, header=header)
            hot_peers = peers(cold, self.hot_page, False)
            cold_peers = peers(hot, self.compact_page, True)
            for existing, other in ((hot, hot_peers), (cold, cold_peers)):
                for ident in existing.keys() & other.keys():
                    if existing[ident] != other[ident]:
                        raise _unavailable()  # inconsistent SQL snapshot
            all_hot = {**hot, **hot_peers}
            all_cold = {**cold, **cold_peers}
            # Only the top-N of each source can reach the global top-N: each
            # omitted item has N distinct earlier items in its own source.
            candidates = {**hot, **cold}
            for ident in all_hot.keys() & all_cold.keys():
                if order_key(all_hot[ident]) != order_key(all_cold[ident]):
                    raise _unavailable()
            selected = sorted(candidates, key=lambda ident: order_key(candidates[ident]), reverse=True)[:limit]
            # Validate every overlapping page row and hydrate selected cold
            # rows. Load each complete immutable manifest no more than once.
            needed = (set(selected) & all_cold.keys()) | (all_hot.keys() & all_cold.keys())
            partitions = {all_cold[i]["manifest_id"] for i in needed}
            if len(partitions) > MAX_PARTITIONS:
                raise _unavailable()
            recovered = {}
            total = 0
            for mid in sorted(partitions):
                pointer, fetch, compact = self.partition(mid)
                expected_ids = [x["id"] for x in compact["rows"]]
                total += len(expected_ids)
                if total > MAX_ARCHIVE_ROWS:
                    raise _unavailable()
                originals = tier.reconstruct_partition(compact, pointer, fetch, expected_ids)
                by_id = {row["id"]: row for row in originals}
                staged = {row["id"]: row for row in compact["rows"]}
                for ident in needed:
                    h = all_cold[ident]
                    if h["manifest_id"] != mid:
                        continue
                    if ident not in by_id or staged[ident]["full_row_sha256"] != h["full_row_sha256"] or order_key(by_id[ident]) != order_key(h):
                        raise _unavailable()
                    recovered[ident] = native_row(by_id[ident])
            for ident in all_hot.keys() & all_cold.keys():
                if native_row(all_hot[ident]) != recovered.get(ident):
                    raise _unavailable()
            return [native_row(hot[ident]) if ident in hot else recovered[ident] for ident in selected]
        except HistoricalReadUnavailable:
            raise
        except Exception:
            # Deliberately suppress keys, raw payloads, database and storage
            # exception details. Do not convert to the old persistence-unavailable
            # error: current dashboard code would swallow that and omit records.
            raise _unavailable() from None


def isolated_dashboard_rows(original_rows, compat):
    """Synthetic-only interception of the exact two dashboard scan read shapes.

    Call only in explicitly isolated fixture construction; no production flag,
    middleware, routing, provider, or registry integration is shipped. Other
    tables and nonproduction environments follow the existing repository path.
    """
    def rows(table_name, *, limit=None, before=None, newest_first=False, filters=None, ids=None):
        if table_name == TABLE and filters == {"environment": "production"} and newest_first and limit is not None:
            return compat.rows(environment="production", limit=limit, ids=ids, before=before)
        return original_rows(table_name, limit=limit, before=before, newest_first=newest_first, filters=filters, ids=ids)
    return rows
