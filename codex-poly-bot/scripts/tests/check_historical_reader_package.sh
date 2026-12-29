#!/usr/bin/env bash
# Nonpublishing build/test: no cloud credentials, no real API calls, no bot runtime.
set -euo pipefail
cd "$(dirname "$0")/../.."
image="historical-reader-package-fixture:local"
trap 'docker image rm "$image" >/dev/null 2>&1 || true' EXIT
source_sha="${SOURCE_SHA:-$(git rev-parse HEAD)}"
test "$(git rev-parse HEAD)" = "$source_sha"
docker build --platform linux/amd64 --label "org.opencontainers.image.revision=$source_sha" -t "$image" -f scripts/Dockerfile.historical-reader scripts
options=(--rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=16m --cap-drop ALL --security-opt no-new-privileges)
docker run "${options[@]}" "$image" --help >/dev/null
# SDK shape/parameter verification using only explicitly synthetic credentials
# and botocore's local Stubber; network transport is denied by the container.
docker run "${options[@]}" -i --entrypoint python "$image" - <<'PY'
from io import BytesIO
import os
import sys
from time import monotonic
import boto3
from botocore.config import Config
from botocore.response import StreamingBody
from botocore.stub import Stubber
from historical_archive_service import Storage, S3ExactVersionReader

assert os.getuid() == 10001
assert not any(k.startswith(("AWS_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")) for k in os.environ)
assert not any(k.startswith(("app.", "polymarket", "alpaca")) for k in sys.modules)
storage=Storage("synthetic-fixture-bucket","000000000000","us-east-1")
client=boto3.client("s3",region_name=storage.region,aws_access_key_id="synthetic-only",
                    aws_secret_access_key="synthetic-only",config=Config(connect_timeout=2,read_timeout=2,
                    retries={"total_max_attempts":1},ignore_configured_endpoint_urls=True,proxies={}))
key=("historical-archive/v1/manifests/environment=production/table=scanner_candidates/"
     "venue=polymarket_us/status=rejected/wallet_overlap=none/dt=2000-01-01/"
     "run=00000000-0000-0000-0000-000000000001/manifest.json")
expected={"Bucket":storage.bucket,"ExpectedBucketOwner":storage.owner,"Key":key,"VersionId":"synthetic-version"}
body=b"synthetic versioned fixture"
meta={"VersionId":"synthetic-version","ContentLength":len(body),"ServerSideEncryption":"AES256"}
with Stubber(client) as stub:
    stub.add_response("head_object",meta,expected)
    stub.add_response("get_object",dict(meta,Body=StreamingBody(BytesIO(body),len(body))),expected)
    assert S3ExactVersionReader(client,storage,deadline=monotonic()+5).fetch(key,"synthetic-version",len(body))==body
    stub.assert_no_pending_responses()
client.close()
print("Packaged real SDK parameter validation passed; isolated network; no provider calls.")
PY
# Invalid production worker request must fail closed before creating the client.
echo '{"inventory":{}}' | docker run "${options[@]}" -i --entrypoint python "$image" /reader/historical_archive_worker.py | python3 -c 'import sys,json; x=json.load(sys.stdin); assert x["status"]=="unavailable" and not x["records"]'

# Retain the exact tested generic image, not a registry/deployment. No data,
# credentials, account-specific configuration or production artifact is added.
if [[ -n "${READER_ARTIFACT_DIR:-}" ]]; then
  mkdir -p "$READER_ARTIFACT_DIR"
  docker save "$image" | gzip -1 > "$READER_ARTIFACT_DIR/reader.tar.gz"
  (
    cd "$READER_ARTIFACT_DIR"
    sha256sum reader.tar.gz > reader.sha256
    printf '%s\n' "$source_sha" > reader.source-sha
    docker image inspect "$image" --format '{{.Id}}' > reader.image-id
  )
fi
