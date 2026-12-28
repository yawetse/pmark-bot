#!/usr/bin/env python3
"""Offline verifier for a deliberately selected scanner archive run.

No AWS, database, provider, runtime, restore write, or retention operations.
Inputs are synthetic or separately authorized exact-version file copies.
"""
from __future__ import annotations

import argparse
from datetime import UTC, date
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import re
from typing import Callable
from uuid import UUID

spec = spec_from_file_location("scanner_archive", Path(__file__).with_name("archive-scanner-candidates.py"))
scanner = module_from_spec(spec)
spec.loader.exec_module(scanner)
ArchiveError = scanner.ArchiveError
SHA = re.compile(r"[0-9a-f]{64}\Z")
MAX_MANIFEST = 512 * 1024
MAX_LOGICAL_BYTES = 128 * 1024 * 1024
MAX_PARQUET_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
DECODE_BATCH_ROWS = 64


def verify_run(pointer: dict, fetch: Callable[[str, str, int], bytes]) -> tuple[dict, list[dict]]:
    """Verify one pinned manifest and all exact part versions, before exposing rows.

    fetch(key, version, max_bytes) must return bytes of the requested version,
    with a bounded read; a future S3 adapter must enforce version and owner.
    The trusted pointer is obtained independently, never from the run itself.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    key, version, expected_sha = (pointer.get(k) for k in ("key", "version_id", "sha256"))
    if not isinstance(key, str) or not isinstance(version, str) or not version or version == "null" or not isinstance(expected_sha, str) or not SHA.fullmatch(expected_sha):
        raise ArchiveError("Invalid pinned manifest pointer")
    path_match = re.fullmatch(r"historical-archive/v1/manifests/environment=production/table=scanner_candidates/venue=polymarket_us/status=rejected/wallet_overlap=none/dt=(\d{4}-\d{2}-\d{2})/run=([0-9a-f-]{36})/manifest.json", key)
    if not path_match:
        raise ArchiveError("Manifest outside reviewed scanner scope")
    raw = fetch(key, version, MAX_MANIFEST)
    if len(raw) > MAX_MANIFEST or hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ArchiveError("Pinned manifest digest mismatch")
    try:
        day, run = date.fromisoformat(path_match[1]), str(UUID(path_match[2]))
        m = json.loads(raw)
        partition = f"environment=production/table=scanner_candidates/venue=polymarket_us/status=rejected/wallet_overlap=none/dt={day}/run={run}"
        data_prefix = f"historical-archive/v1/data/{partition}/"
        expected = dict(format="niles-historical-archive/v1", dataset="scanner_candidates", environment="production", venue="polymarket_us", source_status="rejected", source_scope="complete rejected Polymarket US public-observation subset with no target-wallet overlap", date=str(day), run_id=run, data_prefix=data_prefix, columns=list(scanner.COLUMNS), parquet_schema=str(scanner.schema()), compression="zstd", status="verified-copy-only")
        if any(m.get(k) != v for k, v in expected.items()):
            raise ArchiveError("Manifest scope/schema mismatch")
        count, parts = m["row_count"], m["parts"]
        if type(count) is not int or not 0 < count <= scanner.MAX_ROWS or m["source_snapshot_row_count"] != count or not isinstance(parts, list) or not 0 < len(parts) <= count:
            raise ArchiveError("Invalid manifest cardinality")
        rows = []
        digest = hashlib.sha256()
        previous = None
        logical_bytes = 0
        encoded_uncompressed_bytes = 0
        for i, p in enumerate(parts):
            sha, size, n, ver = (p[k] for k in ("object_sha256", "bytes", "rows", "version_id"))
            if not isinstance(sha, str) or not SHA.fullmatch(sha) or type(size) is not int or not 0 < size <= scanner.base.MAX_OBJECT_BYTES or type(n) is not int or not 0 < n <= scanner.MAX_BATCH or not isinstance(ver, str) or not ver or ver == "null":
                raise ArchiveError("Invalid part metadata")
            exact_key = f"{data_prefix}part-{i:06d}-{sha}.parquet"
            if p["key"] != exact_key:
                raise ArchiveError("Unexpected part path or order")
            payload = fetch(exact_key, ver, size)
            if len(payload) != size or hashlib.sha256(payload).hexdigest() != sha:
                raise ArchiveError("Part digest or byte count mismatch")
            pf = pq.ParquetFile(pa.BufferReader(payload))
            if not pf.schema_arrow.equals(scanner.schema()) or pf.metadata.num_rows != n or not all(pf.metadata.row_group(g).column(c).compression == "ZSTD" for g in range(pf.metadata.num_row_groups) for c in range(pf.metadata.num_columns)):
                raise ArchiveError("Part schema/count/compression mismatch")
            # Check encoded uncompressed sizes before Arrow decoding.
            # This is not a hard RSS limit; the future hosted reader must
            # independently enforce process memory and wall-clock ceilings.
            encoded_uncompressed_bytes += sum(
                pf.metadata.row_group(g).total_byte_size
                for g in range(pf.metadata.num_row_groups)
            )
            if encoded_uncompressed_bytes > MAX_PARQUET_UNCOMPRESSED_BYTES:
                raise ArchiveError("Offline Parquet uncompressed byte budget exceeded")
            h = hashlib.sha256()
            part_rows = 0
            for batch in pf.iter_batches(batch_size=DECODE_BATCH_ROWS, use_threads=False):
                for row in batch.to_pylist():
                    b = scanner.row_digest(row, day)
                    logical_bytes += len(b)
                    if logical_bytes > MAX_LOGICAL_BYTES:
                        raise ArchiveError("Offline logical data exceeds reviewed memory bound")
                    if previous is not None and row["id"] <= previous:
                        raise ArchiveError("Duplicate or unordered row")
                    previous = row["id"]
                    h.update(b)
                    digest.update(b)
                    rows.append(row)
                    part_rows += 1
                    if len(rows) > count or part_rows > n:
                        raise ArchiveError("Manifest row count exceeded")
            if part_rows != n:
                raise ArchiveError("Decoded part row count mismatch")
            if h.hexdigest() != p["logical_rows_sha256"]:
                raise ArchiveError("Part logical digest mismatch")
        if len(rows) != count or digest.hexdigest() != m["logical_rows_sha256"]:
            raise ArchiveError("Run row count or logical digest mismatch")
        return m, rows
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError("Malformed or unreadable archive") from exc


def review_selection(runs: list[tuple[dict, list[dict]]]) -> dict:
    """Reject duplicate day/run selections or overlapping IDs before reporting."""
    days, ids = set(), set()
    for manifest, rows in runs:
        day = manifest["date"]
        if day in days:
            raise ArchiveError("Select only one verified run per day")
        days.add(day)
        for row in rows:
            if row["id"] in ids:
                raise ArchiveError("Duplicate ID across selected runs")
            ids.add(row["id"])
    return {"selected_days": len(days), "unique_rows": len(ids)}


def review_overlap(cold: list[dict], hot: list[dict]) -> dict:
    """Compare a synthetic/scope-matched SQL snapshot with archive rows.

    Same-ID exact logical copies deduplicate; mismatches stop. No writes.
    """
    def index(rows):
        result = {}
        for row in rows:
            ident = row["id"]
            if ident in result:
                raise ArchiveError("Duplicate ID within snapshot")
            day = row["created_at"].astimezone(UTC).date()
            result[ident] = scanner.row_digest(row, day)
        return result
    a, b = index(cold), index(hot)
    common = a.keys() & b.keys()
    if any(a[i] != b[i] for i in common):
        raise ArchiveError("Hot/cold row conflict")
    return {"cold_only": len(a.keys() - b.keys()), "hot_only": len(b.keys() - a.keys()), "exact_overlap": len(common), "unique_rows": len(a.keys() | b.keys())}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--directory", type=Path, required=True, help="Offline local fixture root")
    p.add_argument("--manifest-key", required=True)
    p.add_argument("--manifest-version", required=True, help="LocalDemoStore uses content hash as version")
    p.add_argument("--manifest-sha256", required=True)
    a = p.parse_args()
    root = a.directory.resolve()
    def local_fetch(key, version, max_bytes):
        target = (root / key).resolve()
        if not target.is_relative_to(root) or not SHA.fullmatch(version):
            raise ArchiveError("Offline local fixture version/path invalid")
        with target.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes or hashlib.sha256(data).hexdigest() != version:
            raise ArchiveError("Offline local fixture version mismatch")
        return data
    try:
        m, rows = verify_run({"key": a.manifest_key, "version_id": a.manifest_version, "sha256": a.manifest_sha256}, local_fetch)
        print(json.dumps({"date": m["date"], "run_id": m["run_id"], "row_count": len(rows), "logical_rows_sha256": m["logical_rows_sha256"], "status": "offline-verified-copy-only"}))
        return 0
    except Exception:
        print("Offline archive verification failed; no source or target changed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
