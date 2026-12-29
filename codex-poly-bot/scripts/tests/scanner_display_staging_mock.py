"""Synthetic-only read-only display boundary; no HTTP, credentials or runtime."""
from dataclasses import dataclass
from enum import Enum
from html import escape
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

from test_scanner_linked_display import display

HERE = Path(__file__).resolve().parent
DISPLAY_PERMISSION = "read:synthetic-history"


class Fixture(Enum):
    COMPLETE = "normal"
    PARTIAL = "partial"
    CORRUPT = "corrupt"
    SLOW = "timeout"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class Session:
    """Trusted test representation of a server-verified session, NOT authentication."""
    subject: str
    permissions: frozenset
    environments: frozenset
    expires_at: float


@dataclass(frozen=True)
class Group:
    subject: str
    environment: str
    revision: int
    ids: tuple
    fixture: Fixture


def synthetic_group(subject="fixture-owner", count=2, mode=Fixture.COMPLETE):
    return Group(subject, "production", 1,
                 tuple(str(UUID(int=i)) for i in range(count, 0, -1)), mode)


def worker_for_test(mode, timeout):
    """Allowlisted subprocess for synthetic fixtures only."""
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ}
    env.update({"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
                "ARROW_NUM_THREADS": "1", "PYTHONUNBUFFERED": "1"})
    try:
        result = subprocess.run(
            [sys.executable, str(HERE / "scanner-display-worker-fixture.py"), mode.value],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if result.returncode or len(result.stdout.encode("utf-8")) > 2 * 1024 * 1024:
            return display.unavailable()
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return display.unavailable()


def validate_projection(value, group):
    """Reject any mismatched/overbroad worker response, even after authorization."""
    if not isinstance(value, dict) or set(value) != set(display.unavailable()):
        return display.unavailable()
    if value["contract"] != display.PURPOSE:
        return display.unavailable()
    total = len(group.ids)
    shown = min(total, display.DISPLAY_LIMIT)
    omitted = total - shown
    status = "partial" if omitted else "complete"
    if (value["status"] != status
            or type(value["recordCount"]) is not int or value["recordCount"] != total
            or type(value["displayedCount"]) is not int or value["displayedCount"] != shown
            or type(value["omittedCount"]) is not int or value["omittedCount"] != omitted
            or not isinstance(value["records"], list) or len(value["records"]) != shown):
        return display.unavailable()
    for expected, entry in zip(group.ids, value["records"]):
        if (not isinstance(entry, dict) or set(entry) != {"table", "id", "source", "record"}
                or entry["table"] != display.reader.TABLE or entry["id"] != expected
                or entry["source"] not in ("hot", "verified_archive", "hot+verified_archive")):
            return display.unavailable()
        record = entry["record"]
        if (not isinstance(record, dict) or set(record) != set(display.DISPLAY_FIELDS)
                or record["id"] != expected or record["status"] != "rejected"
                or any(not isinstance(record[k], str) for k in ("display_name", "created_at"))
                or not (record["refusal_reason"] is None or isinstance(record["refusal_reason"], str))):
            return display.unavailable()
    return value


class Gateway:
    """Mock derives scope from its trusted fixture catalog; no client object keys or IDs."""
    def __init__(self, catalog, *, worker=worker_for_test, clock=monotonic, timeout=15):
        self._catalog = dict(catalog)
        self._worker = worker
        self._clock = clock
        self._timeout = timeout
        self._slot = BoundedSemaphore(1)

    def read(self, *, session, request):
        try:
            if (not isinstance(session, Session)
                    or DISPLAY_PERMISSION not in session.permissions
                    or session.expires_at <= self._clock()
                    or not isinstance(request, dict)
                    or set(request) != {"group", "environment", "revision"}
                    or type(request["revision"]) is not int
                    or not isinstance(request["group"], str)
                    or not isinstance(request["environment"], str)):
                return display.unavailable()
            group = self._catalog.get(request["group"])
            if (group is None or group.subject != session.subject
                    or request["environment"] != group.environment
                    or group.environment not in session.environments
                    or request["revision"] != group.revision
                    or not isinstance(group.fixture, Fixture)
                    or len(group.ids) > display.reader.MAX_IDS):
                return display.unavailable()
            if not self._slot.acquire(blocking=False):
                return display.unavailable()
            try:
                value = self._worker(group.fixture, self._timeout)
                # Check expiry and catalog revision after lookup as well.
                if session.expires_at <= self._clock() or self._catalog.get(request["group"]) != group:
                    return display.unavailable()
                return validate_projection(value, group)
            finally:
                self._slot.release()
        except Exception:
            return display.unavailable()


def render_panel(value):
    """Static escaped HTML fixture; no raw JSON, links, commands or client actions."""
    state = value["status"]
    titles = {"complete": "Complete history", "partial": "Partial display", "unavailable": "History unavailable"}
    if state not in titles:
        state = "unavailable"
    out = [f'<section class="panel {state}"><h2>{titles[state]}</h2>']
    if state == "unavailable":
        out.append("<p>Records could not be verified. No historical details are shown.</p>")
    else:
        total = value["recordCount"]
        shown = value["displayedCount"]
        omitted = value["omittedCount"]
        out.append(f"<p>Showing {shown} of {total} verified linked records."
                   + (f" {omitted} omitted by the display limit." if omitted else "") + "</p>")
        out.append('<div class="records"><table><thead><tr><th>Record</th><th>Status</th>'
                   '<th>Recorded reason</th><th>Date (UTC)</th><th>Source</th></tr></thead><tbody>')
        for entry in value["records"]:
            row = entry["record"]
            name = escape(row["display_name"])
            rid = escape(row["id"])
            reason = escape(row["refusal_reason"] or "Not recorded")
            out.append(f'<tr><td>{name}<small>{rid}</small></td><td>{escape(row["status"])}</td>'
                       f'<td>{reason}</td><td>{escape(row["created_at"])}</td>'
                       f'<td>{escape(entry["source"].replace("_", " "))}</td></tr>')
        out.append("</tbody></table></div>")
    out.append("</section>")
    return "".join(out)


def render_document(values):
    return """<!doctype html><html lang="en"><meta charset="utf-8">
<title>Historical linked records - synthetic mock</title>
<style>
*{box-sizing:border-box}body{font:15px system-ui,sans-serif;margin:0;background:#f2f5f8;color:#142136}
main{max-width:1250px;margin:30px auto;padding:0 20px}h1{font-size:26px;margin:0 0 6px}
.subtitle{color:#526277;margin:0 0 22px}.mark{display:inline-block;background:#e8ecf6;color:#2b4169;padding:6px 10px;border-radius:6px;font-size:12px;font-weight:700;margin-bottom:10px}
.panel{background:white;border:1px solid #cbd5e1;border-left:5px solid #21835f;border-radius:9px;padding:15px 18px;margin:14px 0}
.partial{border-left-color:#b7791f}.unavailable{border-left-color:#b13d3d}h2{margin:0;font-size:19px}
.panel p{color:#526277;margin:8px 0 13px}.records{max-height:210px;overflow:auto;border:1px solid #dfe6ee;border-radius:6px}
table{width:100%;border-collapse:collapse;font-size:13px;text-align:left}th,td{padding:8px 11px;border-bottom:1px solid #e1e8ef}
th{position:sticky;top:0;background:#eff4f9}small{display:block;color:#738197;font:11px monospace;margin-top:3px}
</style><main><span class="mark">SYNTHETIC STAGING MOCK · NOT DEPLOYED</span>
<h1>Historical linked records</h1><p class="subtitle">Verified history only · read-only display · no scenario calculations</p>""" + "".join(render_panel(v) for v in values) + "</main></html>"
