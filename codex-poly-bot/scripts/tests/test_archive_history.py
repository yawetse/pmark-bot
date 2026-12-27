from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "archive-history.py"
spec = spec_from_file_location("archive_history", SCRIPT)
archive = module_from_spec(spec)
spec.loader.exec_module(archive)
DAY = date(2000, 1, 1)
TS = datetime(2000, 1, 1, tzinfo=UTC)


def row(i=0):
    d = Decimal("123.45678901")
    return dict(id=f"synthetic-{i:02d}", environment="development", symbol="DEMO", timeframe="1Day",
                bar_start_at=TS, open_price=d, high_price=d, low_price=d, close_price=d,
                volume=Decimal("1234567890123456.12345678"), trade_count=None, vwap=None,
                source="synthetic", raw_payload='{"t":"2000-01-01T00:00:00Z","o":123.45678901,"h":123.45678901,"l":123.45678901,"c":123.45678901,"v":123}',
                imported_at=TS, created_at=TS)


class MemoryStore:
    def __init__(self, corrupt_at=None):
        self.objects = {}
        self.corrupt_at = corrupt_at

    def put_verified(self, key, payload, content_type):
        assert key not in self.objects
        self.objects[key] = payload
        return (payload + b"x" if self.corrupt_at == len(self.objects) else payload), "test-version"


def test_real_entrypoint_copy_only_plan_without_credentials():
    result = subprocess.run([sys.executable, SCRIPT, "plan"], capture_output=True, text=True, check=True, env={"PATH": os.environ["PATH"]})
    plan = json.loads(result.stdout)
    assert plan["archive_allowlist"] == ["shared.stock_bars"]
    assert plan["delete_enabled"] is False
    assert plan["automatic_execution"] is False


def test_real_demo_entrypoint_parquet_manifest_and_lossless_types(tmp_path):
    result = subprocess.run([sys.executable, SCRIPT, "demo", "--output-dir", tmp_path], capture_output=True, text=True, check=True)
    manifest = json.loads(result.stdout)
    assert manifest["row_count"] == manifest["source_snapshot_row_count"] == 3
    assert manifest["status"] == "verified-copy-only"
    manifest_bytes = (tmp_path / manifest["manifest_key"]).read_bytes()
    assert hashlib.sha256(manifest_bytes).hexdigest() == manifest["manifest_sha256"]
    recorded = json.loads(manifest_bytes)
    assert recorded["row_count"] == 3
    logical = hashlib.sha256()
    for part in recorded["parts"]:
        assert part["key"].startswith(recorded["data_prefix"])
        data = (tmp_path / part["key"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == part["object_sha256"]
        assert len(data) == part["bytes"]
        f = pq.ParquetFile(pa.BufferReader(data))
        assert f.metadata.row_group(0).column(0).compression == "ZSTD"
        assert f.metadata.num_rows == part["rows"]
        values = f.read().to_pylist()
        assert values[0]["volume"] == Decimal("1234567890123456.12345678")
        assert values[0]["close_price"] == Decimal("123.45678901")
        assert values[0]["bar_start_at"] == TS
        assert values[0]["trade_count"] is None
        for value in values:
            logical.update(archive.row_bytes(value))
    assert logical.hexdigest() == recorded["logical_rows_sha256"]
    assert len(recorded["parts"]) == 2


@pytest.mark.parametrize("rows, count, corrupt", [([row(0), row(1)], 3, None), ([row(0), row(0)], 2, None), ([row(0)], 1, 1)])
def test_no_manifest_on_incomplete_duplicate_or_corrupted_export(rows, count, corrupt):
    store = MemoryStore(corrupt_at=corrupt)
    with pytest.raises(archive.ArchiveError):
        archive.archive_rows(rows, count, "development", DAY, store, batch_size=1)
    assert all("/manifests/" not in key for key in store.objects)


def test_unknown_payload_or_partition_is_never_exported():
    for patch in ({"raw_payload": '{"api_key":"synthetic-example"}'}, {"environment": "production"}, {"bar_start_at": datetime(2001,1,1,tzinfo=UTC)}, {"new_column": "unexpected"}):
        store = MemoryStore()
        with pytest.raises(archive.ArchiveError):
            archive.archive_rows([{**row(), **patch}], 1, "development", DAY, store)
        assert not store.objects


def test_cli_requires_explicit_confirmation_bucket_and_aged_day():
    args = ["archive-day", "--environment", "production", "--date", "2000-01-01", "--bucket", "codex-poly-bot-production-snapshots-000000000000", "--expected-owner", "000000000000"]
    for bad in (args, [*args, "--confirm-archive"], [*args[:-5], "--date", "2099-01-01", *args[-4:], "--confirm-archive"]):
        env = {"PATH": os.environ["PATH"]}
        result = subprocess.run([sys.executable, SCRIPT, *bad], capture_output=True, text=True, env=env)
        assert result.returncode != 0
        assert not result.stdout


class FakeS3:
    def __init__(self):
        self.puts = []
        self.data = b""
        self.params = None
    def get_bucket_versioning(self, **kwargs):
        return {"Status": "Enabled"}
    def get_public_access_block(self, **kwargs):
        return {"PublicAccessBlockConfiguration": dict(BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True, RestrictPublicBuckets=True)}
    def get_bucket_encryption(self, **kwargs):
        return {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}}
    def get_bucket_lifecycle_configuration(self, **kwargs):
        return {"Rules": [{"Status": "Enabled", "Filter": {"Prefix": "raw/"}}]}
    def put_object(self, **kwargs):
        self.puts.append(kwargs)
        assert kwargs["IfNoneMatch"] == "*"
        assert kwargs["ChecksumAlgorithm"] == "SHA256"
        assert kwargs["ServerSideEncryption"] == "AES256"
        assert kwargs["ExpectedBucketOwner"] == "000000000000"
        self.data = kwargs["Body"]
        self.params = kwargs
        return {"VersionId": "version-1"}
    def get_object(self, **kwargs):
        assert kwargs["VersionId"] == "version-1"
        assert kwargs["ExpectedBucketOwner"] == "000000000000"
        return {"VersionId": "version-1", "ServerSideEncryption": "AES256", "ChecksumSHA256": self.params["ChecksumSHA256"],
                "ContentLength": len(self.data), "Body": io.BytesIO(self.data)}


def test_s3_publisher_preflight_and_checksum_verification():
    client = FakeS3()
    store = archive.S3Store(client, "dummy-bucket", "000000000000")
    store.preflight()
    response = store.put_verified("historical-archive/v1/data/test.parquet", b"test", "application/octet-stream")
    assert response == (b"test", "version-1")
    assert client.puts[0]["ContentType"] == "application/octet-stream"


def test_preflight_rejects_retention_overlap():
    client = FakeS3()
    client.get_bucket_lifecycle_configuration = lambda **_: {"Rules": [{"Status": "Enabled", "Filter": {"Prefix": "historical-archive/"}}]}
    with pytest.raises(archive.ArchiveError):
        archive.S3Store(client, "dummy-bucket", "000000000000").preflight()
    assert not client.puts


def test_preflight_rejects_bucket_without_versioning():
    client = FakeS3()
    client.get_bucket_versioning = lambda **_: {"Status": "Suspended"}
    with pytest.raises(archive.ArchiveError):
        archive.S3Store(client, "dummy-bucket", "000000000000").preflight()
    assert not client.puts


def test_s3_corrupt_readback_raises():
    client = FakeS3()
    original = client.get_object
    client.get_object = lambda **kw: {**original(**kw), "Body": io.BytesIO(b"bad!")}
    with pytest.raises(archive.ArchiveError):
        archive.S3Store(client, "dummy-bucket", "000000000000").put_verified("key", b"test", "application/octet-stream")


def test_read_only_session_fails_closed_without_proof():
    class Result:
        def fetchone(self):
            return {"transaction_read_only": "off"}
    class FakeConn:
        def execute(self, query):
            assert query.startswith(("SET LOCAL", "SHOW"))
            return Result()
    with pytest.raises(archive.ArchiveError):
        archive.read_session(FakeConn())
