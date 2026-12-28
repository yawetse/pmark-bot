"""Create/consume local versioned synthetic Parquet fixtures; no cloud clients."""
import hashlib
import json
from pathlib import Path
import re
import sys

# The exact archive verifier and fixture row production are existing test code.
TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS))
from test_verify_scanner_archive import Store, row, DAY
from test_scanner_linked_display import display

VERSION = re.compile(r"[a-f0-9]{64}\Z")
GROUPS = (
    ("complete", "fixture-owner", 2, "normal"),
    ("partial", "fixture-owner", 26, "normal"),
    ("corrupt", "fixture-owner", 2, "corrupt"),
    ("absent", "fixture-owner", 2, "absent"),
    ("slow", "fixture-owner", 2, "slow"),
    ("delayed", "fixture-owner", 2, "delayed"),
    ("foreign", "fixture-other", 2, "normal"),
)


def prepare(path):
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    catalog = {}
    for label, owner, count, mode in GROUPS:
        store = Store()
        rows = [row(i + 1) for i in range(count)]
        for i, record in enumerate(rows):
            record["display_name"] = f"Synthetic record {i+1:02d}"
        ids = [r["id"] for r in rows][::-1]
        manifest = display.reader.verify.scanner.archive_rows(
            rows, count, DAY, store, batch_size=10)
        pointer = dict(key=manifest["manifest_key"], version_id=manifest["manifest_version_id"],
                       sha256=manifest["manifest_sha256"])
        directory = root / label
        directory.mkdir()
        objects = []
        for (key, version), data in store.objects.items():
            assert VERSION.fullmatch(version)
            corrupt_part = mode in {"corrupt", "absent"} and key != pointer["key"]
            if corrupt_part and mode == "corrupt":
                data = b"x" * len(data)
            if not (corrupt_part and mode == "absent"):
                (directory / version).write_bytes(data)
            objects.append({"key": key, "version": version})
        group = dict(owner=owner, environment="production", ids=ids,
                     selected_days={str(DAY): pointer},
                     archived_ids={i: str(DAY) for i in ids},
                     objects=objects, mode=mode)
        group["revision"] = revision(label, group)
        catalog[label] = group
    (root / "catalog.json").write_text(json.dumps(catalog, sort_keys=True))


def revision(label, group):
    payload = json.dumps([label, group["owner"], group["environment"], group["ids"],
                          group["selected_days"], group["archived_ids"]], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def catalog(root):
    # Local immutable synthetic file mounted read-only during staged tests.
    return json.loads((Path(root) / "catalog.json").read_text())


def query(root, label):
    group = catalog(root)[label]
    assert group["revision"] == revision(label, group)
    allowed = {(o["key"], o["version"]) for o in group["objects"]}
    directory = Path(root) / label
    def fetch(key, version, bound):
        if (key, version) not in allowed or not VERSION.fullmatch(version):
            raise ValueError("unreviewed fixture object")
        with (directory / version).open("rb") as file:
            data = file.read(bound + 1)
        if len(data) > bound:
            raise ValueError("fixture bound exceeded")
        return data
    return display.read_display(
        scope=dict(purpose=display.PURPOSE, environment=group["environment"],
                   table=display.reader.TABLE, record_ids=group["ids"]),
        record_ids=group["ids"], selected_days=group["selected_days"],
        archived_ids=group["archived_ids"], hot_rows=[], fetch=fetch)


if __name__ == "__main__":
    prepare(sys.argv[1])
