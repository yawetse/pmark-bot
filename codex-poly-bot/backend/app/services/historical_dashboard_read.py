"""Opt-in historical dashboard read boundary; no operational storage provider.

Only an explicit server-side composition dependency can enable this boundary.
The private adapter must independently authorize exact immutable archive
membership and keep hot/compact reads in a consistent request snapshot. No
S3 client, external route, credentials, trading or migration is provided here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import re
from typing import Any, Callable, Literal
from uuid import uuid4

from app.domain import Environment

MAX_PAGE_JSON_BYTES = 32 * 1024 * 1024
MAX_GRANT_TTL = timedelta(seconds=60)
Purpose = Literal["pipeline-detail", "scenario", "explorer"]
_SCANNER_COLUMNS = frozenset({
    "id", "scanner_run_id", "environment", "venue", "instrument_id", "display_name",
    "symbol", "market_id", "outcome_id", "status", "refusal_reason", "strategy_names",
    "price", "liquidity", "spread", "hours_to_resolution", "metrics", "source_payload", "created_at",
})


class HistoricalDashboardUnavailable(RuntimeError):
    """Sanitized and intentionally distinct from old swallowed persistence errors."""

    def __init__(self) -> None:
        super().__init__("Historical dashboard data is temporarily unavailable.")


@dataclass(frozen=True)
class HistoricalScannerReadScope:
    """Server-derived scope; no object/manifest keys, versions or request query text."""

    request_id: str
    subject: str
    purpose: Purpose
    environment: Environment
    run_id: str | None
    record_ids: frozenset[str] | None
    limit: int
    dataset: Literal["scanner_candidates"] = "scanner_candidates"


@dataclass(frozen=True)
class HistoricalScannerReadGrant:
    """Pinned private-policy grant metadata, not a browser or transport token.

    The configured provider must independently authenticate the signed/opaque
    transport credential corresponding to this grant at the worker boundary.
    """

    scope: HistoricalScannerReadScope
    catalog_revision: str
    grant_id: str
    expires_at: datetime


@dataclass(frozen=True)
class HistoricalDashboardBoundary:
    """Trusted server composition contract, disabled when absent.

    ``issue`` is a separate raw-history policy, not the dashboard allowlist;
    it binds the exact scope to a short-lived, immutable catalog revision.
    ``revalidate`` checks the same grant and returned IDs against the current
    authorized membership/revocation state. ``read_page`` must independently
    enforce the grant, authenticate any private worker, verify immutable
    archive/SQL parity, and use a request-consistent read snapshot. No callback
    accepts arbitrary browser-provided object keys. No implementation is
    registered by default.
    """

    issue: Callable[[HistoricalScannerReadScope], HistoricalScannerReadGrant | None] = field(repr=False)
    revalidate: Callable[[HistoricalScannerReadGrant, frozenset[str] | None], bool] = field(repr=False)
    read_page: Callable[[HistoricalScannerReadGrant], list[dict[str, Any]]] = field(repr=False)

    def bind(self, *, subject: str, purpose: Purpose, environment: Environment,
             session_current: Callable[[], bool]) -> HistoricalDashboardRequest:
        if environment is not Environment.PRODUCTION or not isinstance(subject, str) or not subject or purpose not in {"pipeline-detail", "scenario", "explorer"}:
            raise HistoricalDashboardUnavailable()
        return HistoricalDashboardRequest(self, subject, purpose, environment, session_current)


class HistoricalDashboardRequest:
    """A request-scoped capability created only after the existing HTTP auth gate."""

    def __init__(self, boundary: HistoricalDashboardBoundary, subject: str, purpose: Purpose,
                 environment: Environment, session_current: Callable[[], bool]) -> None:
        self._boundary = boundary
        self._subject = subject
        self._purpose = purpose
        self._environment = environment
        self._session_current = session_current
        self._request_id = str(uuid4())
        self._used: list[tuple[HistoricalScannerReadGrant, frozenset[str]]] = []
        self._pages: dict[HistoricalScannerReadScope, tuple[HistoricalScannerReadGrant, list[dict[str, Any]]]] = {}
        self._finished = False

    @staticmethod
    def _grant_valid(grant: object, scope: HistoricalScannerReadScope) -> bool:
        now = datetime.now(UTC)
        return (isinstance(grant, HistoricalScannerReadGrant) and grant.scope == scope
                and isinstance(grant.catalog_revision, str) and re.fullmatch(r"[0-9a-f]{64}", grant.catalog_revision) is not None
                and isinstance(grant.grant_id, str) and 0 < len(grant.grant_id) <= 128
                and isinstance(grant.expires_at, datetime) and grant.expires_at.tzinfo is not None
                and now < grant.expires_at.astimezone(UTC) <= now + MAX_GRANT_TTL)

    def _authorize(self, grant: HistoricalScannerReadGrant, result_ids: frozenset[str] | None) -> None:
        if (not self._grant_valid(grant, grant.scope) or self._session_current() is not True
                or self._boundary.revalidate(grant, result_ids) is not True):
            raise HistoricalDashboardUnavailable()

    def pipeline_rows(self, *, environment: Environment, run_id: str,
                      record_ids: set[str], limit: int) -> list[dict[str, Any]]:
        if self._purpose not in {"pipeline-detail", "scenario"} or not isinstance(run_id, str) or not run_id or not isinstance(record_ids, set) or not record_ids or len(record_ids) > 10000 or any(not isinstance(x, str) or not x for x in record_ids):
            raise HistoricalDashboardUnavailable()
        return self._rows(environment=environment, run_id=run_id, record_ids=frozenset(record_ids), limit=limit)

    def explorer_rows(self, *, environment: Environment, limit: int) -> list[dict[str, Any]]:
        if self._purpose != "explorer" or type(limit) is not int or not 1 <= limit <= 500:
            raise HistoricalDashboardUnavailable()
        return self._rows(environment=environment, run_id=None, record_ids=None, limit=limit)

    def _rows(self, *, environment: Environment, run_id: str | None,
              record_ids: frozenset[str] | None, limit: int) -> list[dict[str, Any]]:
        if self._finished or environment is not self._environment or type(limit) is not int or not 1 <= limit <= 1000:
            raise HistoricalDashboardUnavailable()
        scope = HistoricalScannerReadScope(self._request_id, self._subject, self._purpose, environment, run_id, record_ids, limit)
        try:
            if self._session_current() is not True:
                raise HistoricalDashboardUnavailable()
            if scope in self._pages:
                grant, rows = self._pages[scope]
                self._authorize(grant, None)
            else:
                grant = self._boundary.issue(scope)
                if not self._grant_valid(grant, scope):
                    raise HistoricalDashboardUnavailable()
                assert isinstance(grant, HistoricalScannerReadGrant)
                if any(prior.grant_id == grant.grant_id for prior, _ in self._used):
                    raise HistoricalDashboardUnavailable()
                self._authorize(grant, None)
                rows = deepcopy(self._boundary.read_page(grant))
            ids = self._validate_page(scope, rows)
            self._authorize(grant, ids)
            if scope not in self._pages:
                self._used.append((grant, ids))
                self._pages[scope] = (grant, rows)
            return deepcopy(rows)
        except HistoricalDashboardUnavailable:
            raise
        except Exception:
            # Provider/DB/manifest errors can contain private data. Never
            # propagate their text, URL, contents or traceback to the route.
            raise HistoricalDashboardUnavailable() from None

    @staticmethod
    def _validate_page(scope: HistoricalScannerReadScope, rows: object) -> frozenset[str]:
        if not isinstance(rows, list) or len(rows) > scope.limit:
            raise HistoricalDashboardUnavailable()
        keys: list[tuple[datetime, str]] = []
        total_bytes = 0
        for row in rows:
            if not isinstance(row, dict) or set(row) != _SCANNER_COLUMNS or row.get("environment") != scope.environment.value:
                raise HistoricalDashboardUnavailable()
            ident, created = row["id"], row["created_at"]
            if not isinstance(ident, str) or not ident or (scope.record_ids is not None and ident not in scope.record_ids) or not isinstance(created, datetime) or created.tzinfo is None:
                raise HistoricalDashboardUnavailable()
            if not isinstance(row["strategy_names"], list) or not isinstance(row["metrics"], dict) or not isinstance(row["source_payload"], dict):
                raise HistoricalDashboardUnavailable()
            if any(row[c] is not None and (not isinstance(row[c], Decimal) or not row[c].is_finite()) for c in ("price", "liquidity", "spread", "hours_to_resolution")):
                raise HistoricalDashboardUnavailable()
            for column in ("id", "scanner_run_id", "environment", "venue", "instrument_id", "display_name", "status"):
                if not isinstance(row[column], str):
                    raise HistoricalDashboardUnavailable()
            for column in ("symbol", "market_id", "outcome_id", "refusal_reason"):
                if row[column] is not None and not isinstance(row[column], str):
                    raise HistoricalDashboardUnavailable()
            # Native JSONB values must be genuine JSON, not provider objects.
            # Bound the materialized page separately from the row/manifest caps.
            for column in ("strategy_names", "metrics", "source_payload"):
                total_bytes += len(json.dumps(row[column], ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
            if total_bytes > MAX_PAGE_JSON_BYTES:
                raise HistoricalDashboardUnavailable()
            keys.append((created.astimezone(UTC), ident))
        ids = frozenset(ident for _, ident in keys)
        if len(ids) != len(keys) or keys != sorted(keys, reverse=True):
            raise HistoricalDashboardUnavailable()
        return ids

    def finish(self) -> None:
        """Revalidate used scopes before any response leaves the application."""
        if self._finished:
            raise HistoricalDashboardUnavailable()
        self._finished = True
        try:
            for grant, ids in self._used:
                self._authorize(grant, ids)
        except HistoricalDashboardUnavailable:
            raise
        except Exception:
            raise HistoricalDashboardUnavailable() from None
        finally:
            self._pages.clear()
            self._used.clear()
    def abort(self) -> None:
        """Discard request-private decoded pages when the route fails."""
        self._finished = True
        self._pages.clear()
        self._used.clear()
