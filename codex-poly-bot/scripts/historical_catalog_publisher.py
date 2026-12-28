"""Build a read-only reader catalog from reviewed, server-exported metadata.

No DB, S3, caller uploads, network, or deletion. A trusted operator must obtain
both inputs independently under an approved metadata-only snapshot and validate
the exact archive versions first. This module validates their intersection; it
does not confer authority on an untrusted JSON file.
"""
from datetime import UTC, date, datetime, timedelta
import hashlib
import re
from uuid import UUID

import historical_archive_service as service


def uuid(value):
    service.require(isinstance(value, str) and str(UUID(value)) == value)
    return value


def unique_ids(values):
    service.require(isinstance(values, list) and len(values) <= service.display.reader.MAX_IDS)
    result = [uuid(v) for v in values]
    service.require(len(set(result)) == len(result))
    return result


def timestamp(value):
    service.require(isinstance(value, str))
    result = datetime.fromisoformat(value)
    service.require(result.tzinfo is not None and result.utcoffset() == timedelta(0))
    return result


def publish(*, pipelines, inventory, now):
    """Return catalog, minimal frontend index, and a retention classification.

    pipelines: exact projection of persisted pipeline_run_detail (run/step IDs,
    scanner recordIds in link order) plus independently reviewed candidate IDs
    and subject grants. Inventory: independently verified day pointer + full
    candidate UUID membership, as obtained by exact-version verification.
    Neither input is accepted from the browser. No implicit latest selection.
    """
    service.require(now.tzinfo is not None and now.utcoffset() == timedelta(0))
    service.require(isinstance(pipelines, list) and 0 < len(pipelines) <= 1000)
    service.require(isinstance(inventory, dict) and 0 < len(inventory) <= 1000)
    membership, pointers = {}, {}
    for day, entry in inventory.items():
        service.require(str(date.fromisoformat(day)) == day and
                        date.fromisoformat(day) <= now.date() - timedelta(days=90))
        service.require(isinstance(entry, dict) and set(entry) == {"pointer", "verified_record_ids"})
        ids = unique_ids(entry["verified_record_ids"])
        service.require(len(ids) > 0)
        service.validate_inventory(ids, {day: entry["pointer"]}, {i: day for i in ids})
        for i in ids:
            service.require(i not in membership)
            membership[i] = day
        pointers[day] = entry["pointer"]

    groups, index, linked = {}, [], set()
    for p in pipelines:
        service.require(isinstance(p, dict) and set(p) == {"run", "records", "reviewed_rejected_ids", "grants"})
        run, records = p["run"], p["records"]
        service.require(isinstance(run, dict) and set(run) == {"id", "environment", "completedAt", "steps"})
        service.require(run["environment"] == service.ENVIRONMENT and
                        timestamp(run["completedAt"]) <= now - timedelta(days=90))
        run_id = uuid(run["id"])
        service.require(isinstance(run["steps"], list) and len(run["steps"]) == 1)
        step = run["steps"][0]
        service.require(isinstance(step, dict) and set(step) == {"id", "key", "recordIds"} and step["key"] == "scanner")
        uuid(step["id"])
        all_ids = unique_ids(step["recordIds"])
        service.require(isinstance(records, list) and len(records) == 1)
        record_group = records[0]
        service.require(isinstance(record_group, dict) and set(record_group) == {"stepKey", "recordIds", "recordCount"}
                        and record_group["stepKey"] == "scanner" and record_group["recordIds"] == all_ids
                        and type(record_group["recordCount"]) is int and record_group["recordCount"] == len(all_ids))
        reviewed = unique_ids(p["reviewed_rejected_ids"])
        # All archived links in this scanner step must be reviewed; no omission
        # or claimed ID outside the persisted step and verified archive.
        expected = [i for i in all_ids if i in membership]
        service.require(reviewed == expected and bool(expected))
        mapping = {i: membership[i] for i in expected}
        selected = {day: pointers[day] for day in set(mapping.values())}
        group = {"environment": service.ENVIRONMENT, "grants": p["grants"],
                 "record_ids": expected, "selected_days": selected, "archived_ids": mapping}
        # Restrict frontend username mapping to canonical exact lower-case GitHub
        # login; independently reviewed per-group grants remain mandatory.
        service.require(all(isinstance(g, dict) and isinstance(g.get("subject"), str)
                            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}", g["subject"])
                            for g in p["grants"]))
        checked = service.read_group(group)
        label = f"run-{run_id}-scanner"
        service.require(label not in groups)
        groups[label] = group
        index.append({"group": label, "revision": checked.revision, "runId": run_id,
                      "completedAt": run["completedAt"], "recordCount": len(expected),
                      "subjects": [g["subject"] for g in p["grants"]]})
        linked.update(expected)
    catalog = {"schema": "archive-display-catalog/v1", "groups": groups}
    frontend = {"schema": "archive-display-index/v1", "groups": sorted(index, key=lambda x: x["group"])}
    service.require(len(service.canonical(catalog)) <= service.MAX_CATALOG)
    service.require(len(service.canonical(frontend)) <= service.MAX_CATALOG)
    retention = {"verified_archive_count": len(membership),
                 "verified_reviewed_pipeline_link_count": len(linked),
                 "verified_other_or_unknown_dependency_count": len(membership) - len(linked),
                 "retention_eligible_count": 0,
                 "classification": "retain_all",
                 "blocking_consumers": ["raw_pipeline_detail", "scenario_replay", "data_explorer",
                                        "reasoning_strategy_references", "audit_and_provider_retention"],
                 "catalog_sha256": hashlib.sha256(service.canonical(catalog)).hexdigest()}
    return catalog, frontend, retention


def main():
    """Produce a new private bundle; never replace a running reader's files."""
    import argparse
    import os
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-pipeline-metadata", required=True, type=Path)
    parser.add_argument("--verified-archive-inventory", required=True, type=Path)
    parser.add_argument("--new-bundle-dir", required=True, type=Path)
    args = parser.parse_args()

    def read(path):
        with path.open("rb") as f:
            data = f.read(service.MAX_CATALOG + 1)
        service.require(len(data) <= service.MAX_CATALOG)
        return service.parse_json(data)

    try:
        catalog, index, plan = publish(pipelines=read(args.trusted_pipeline_metadata),
                                       inventory=read(args.verified_archive_inventory),
                                       now=datetime.now(UTC))
        # A new directory only. All files mode 0600; never write into an existing
        # authority mount or share a raw catalog in command output.
        args.new_bundle_dir.mkdir(mode=0o700, exist_ok=False)
        for name, value in (("reader-catalog.json", catalog), ("frontend-index.json", index),
                            ("retention-plan.json", plan)):
            fd = os.open(args.new_bundle_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(service.canonical(value))
        print("Private catalog bundle prepared; retention remains blocked.")
    except Exception:
        parser.exit(1, "Catalog unavailable; no active catalog was replaced.\n")


if __name__ == "__main__":
    main()
