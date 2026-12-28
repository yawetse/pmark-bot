from copy import deepcopy
from datetime import UTC, datetime
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import historical_catalog_publisher as publisher
import historical_archive_service as service
from test_historical_archive_service import group_fixture

NOW = datetime(2030, 1, 1, tzinfo=UTC)
RUN = "00000000-0000-4000-8000-000000000001"
STEP = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"


def inputs():
    group, _ = group_fixture(26)
    ids = group["record_ids"]
    inventories = {day: {"pointer": p, "verified_record_ids": [i for i in ids if group["archived_ids"][i] == day]}
                   for day, p in group["selected_days"].items()}
    p = {"run": {"id": RUN, "environment": "production", "completedAt": "2026-01-01T00:00:00+00:00",
                 "steps": [{"id": STEP, "key": "scanner", "recordIds": [OTHER, *ids]}]},
         "records": [{"stepKey": "scanner", "recordIds": [OTHER, *ids], "recordCount": 27}],
         "reviewed_rejected_ids": ids, "grants": [{"subject": "fixture-owner", "role": service.ROLE}]}
    return [p], inventories


def test_catalog_uses_real_service_contract_and_full_verified_scope(tmp_path):
    p, inv = inputs()
    catalog, index, retention = publisher.publish(pipelines=p, inventory=inv, now=NOW)
    entry = index["groups"][0]
    path = tmp_path / "catalog"
    path.write_bytes(service.canonical(catalog))
    group = service.CatalogFile(path).group(entry["group"])
    assert list(group.ids) == p[0]["reviewed_rejected_ids"]
    assert entry["revision"] == group.revision
    assert entry["recordCount"] == 26
    assert set(entry) == {"group", "revision", "runId", "completedAt", "recordCount", "subjects"}
    assert retention["verified_reviewed_pipeline_link_count"] == 26
    assert retention["retention_eligible_count"] == 0
    assert publisher.publish(pipelines=p, inventory=inv, now=NOW) == (catalog, index, retention)


@pytest.mark.parametrize("mutate", [
    lambda p, i: p[0]["reviewed_rejected_ids"].pop(),
    lambda p, i: p[0]["records"][0]["recordIds"].reverse(),
    lambda p, i: p[0]["run"]["steps"][0].update(key="execution"),
    lambda p, i: p[0]["run"].update(environment="development"),
    lambda p, i: p[0]["run"].update(completedAt="2029-12-31T00:00:00+00:00"),
    lambda p, i: p[0]["grants"][0].update(role="operator"),
    lambda p, i: p[0]["grants"][0].update(subject="Fixture-Owner"),
    lambda p, i: p.append(deepcopy(p[0])),
    lambda p, i: next(iter(i.values()))["pointer"].update(version_id="null"),
])
def test_rejects_incomplete_or_unreviewed_scope(mutate):
    p, inv = inputs()
    mutate(p, inv)
    with pytest.raises(service.Unavailable):
        publisher.publish(pipelines=p, inventory=inv, now=NOW)
