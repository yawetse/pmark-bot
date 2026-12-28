"""Offline linked-record display contract for reviewed scanner history.

This does not authorize an HTTP caller or change any application, simulation,
configuration, or execution code. The scope and inventory must be established
by a trusted caller before invoking this adapter.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location(
    "read_scanner_history", Path(__file__).with_name("read-scanner-history.py")
)
reader = module_from_spec(_spec)
_spec.loader.exec_module(reader)

PURPOSE = "historical-linked-record-display"
DISPLAY_LIMIT = 25  # existing linked-record display limit
DISPLAY_FIELDS = ("id", "display_name", "status", "refusal_reason", "created_at")


def unavailable():
    """Identical response for unauthorized, failed or incomplete lookups."""
    return {
        "status": "unavailable",
        "contract": PURPOSE,
        "recordCount": None,
        "displayedCount": 0,
        "omittedCount": None,
        "records": [],
    }


def read_display(*, scope, record_ids, selected_days, archived_ids, hot_rows, fetch):
    """Show only the exact, already-authorized ordered linked scanner IDs.

    Scope is trusted server-side metadata, never caller-supplied credentials or
    an authorization token. It must describe all the linked, reviewed rejected
    scanner IDs in this request, in link order. Other tables/scopes stay out of
    this adapter. All requested IDs are verified before displaying up to 25.
    A partial response means only a display limit, never uncertain verification.
    """
    try:
        if (
            not isinstance(scope, dict)
            or set(scope) != {"purpose", "environment", "table", "record_ids"}
            or scope["purpose"] != PURPOSE
            or scope["environment"] != "production"
            or scope["table"] != reader.TABLE
            or not isinstance(scope["record_ids"], list)
            or not isinstance(record_ids, list)
            or len(record_ids) > reader.MAX_IDS
            or len(scope["record_ids"]) > reader.MAX_IDS
        ):
            return unavailable()
        authorized = list(dict.fromkeys(reader._id(i) for i in scope["record_ids"]))
        requested = list(dict.fromkeys(reader._id(i) for i in record_ids))
        if requested != authorized:
            return unavailable()
        records = reader.lookup(
            environment=scope["environment"],
            record_ids=requested,
            selected_days=selected_days,
            archived_ids=archived_ids,
            hot_rows=hot_rows,
            fetch=fetch,
        )
        if [r["id"] for r in records] != authorized:
            return unavailable()
        displayed = [
            {
                "table": reader.TABLE,
                "id": r["id"],
                "source": r["source"],
                "record": {k: r["record"][k] for k in DISPLAY_FIELDS},
            }
            for r in records[:DISPLAY_LIMIT]
        ]
        omitted = len(records) - len(displayed)
        return {
            "status": "partial" if omitted else "complete",
            "contract": PURPOSE,
            "recordCount": len(records),
            "displayedCount": len(displayed),
            "omittedCount": omitted,
            "records": displayed,
        }
    except Exception:
        # Never disclose object paths, inputs, exception text, or partial rows.
        return unavailable()
