"""Independent Linux archive-only worker. Limits precede native imports."""
import os
import re
import resource
import sys

resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024, 512 * 1024))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

from time import monotonic
from historical_archive_service import (
    CONNECT_SECONDS, READ_SECONDS, MAX_SECONDS, MAX_INPUT, MAX_OUTPUT,
    S3ExactVersionReader, Storage, canonical, display, parse_json,
    read_archive_only, require, validate_inventory,
)


def main():
    try:
        deadline = monotonic() + MAX_SECONDS - 1
        data = sys.stdin.buffer.read(MAX_INPUT + 1)
        require(len(data) <= MAX_INPUT)
        value = parse_json(data)
        require(isinstance(value, dict) and set(value) == {"inventory", "storage"})
        inv = value["inventory"]
        require(isinstance(inv, dict) and set(inv) == {"record_ids", "selected_days", "archived_ids"})
        validate_inventory(inv["record_ids"], inv["selected_days"], inv["archived_ids"])
        require(isinstance(value["storage"], dict) and set(value["storage"]) == {"bucket", "owner", "region"})
        storage = Storage(**value["storage"])
        # Lazy import only inside the isolated worker. No SDK used in tests.
        # Bound socket calls; the outer subprocess deadline also covers DNS,
        # credentials lookup, decode, or native code and terminates on timeout.
        permitted = {"AWS_REGION", "AWS_DEFAULT_REGION", "AWS_EC2_METADATA_DISABLED",
                     "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
                     "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"}
        require(not (set(k for k in os.environ if k.startswith("AWS_")) - permitted)
                and os.environ.get("AWS_EC2_METADATA_DISABLED") == "true"
                and os.environ.get("AWS_CONFIG_FILE") == "/dev/null"
                and os.environ.get("AWS_SHARED_CREDENTIALS_FILE") == "/dev/null"
                and os.environ.get("HOME") == "/nonexistent"
                and re.fullmatch(r"/v2/credentials/[A-Za-z0-9_-]{1,128}",
                                 os.environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "")))
        import boto3
        from botocore.config import Config
        config = Config(connect_timeout=CONNECT_SECONDS, read_timeout=READ_SECONDS,
                        retries={"total_max_attempts": 1}, max_pool_connections=1,
                        proxies={}, ignore_configured_endpoint_urls=True)
        client = boto3.client("s3", region_name=storage.region, config=config)
        try:
            reader = S3ExactVersionReader(client, storage, deadline=deadline)
            result = read_archive_only(inv, reader.fetch)
        finally:
            client.close()
        data = canonical(result)
        require(len(data) <= MAX_OUTPUT)
        sys.stdout.buffer.write(data)
    except Exception:
        sys.stdout.buffer.write(canonical(display.unavailable()))


if __name__ == "__main__":
    main()
