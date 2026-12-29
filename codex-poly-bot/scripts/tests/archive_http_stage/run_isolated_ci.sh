#!/usr/bin/env bash
# CI-only, ephemeral synthetic integration; never use real cloud/provider credentials.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
STAGE="$ROOT/scripts/tests/archive_http_stage"
BUILD="$(mktemp -d)"
FIXTURES="$(mktemp -d)"
SCRATCH="$(mktemp -d)"
OUTPUT="$ROOT/archive-http-stage-screenshots"
mkdir -p "$OUTPUT"
IMAGE=archive-http-stage-fixture:local
NET=archive-http-stage-internal
SERVICE=archive-http-stage
BROWSER=archive-http-stage-browser
cleanup() {
  docker rm -f "$BROWSER" "$SERVICE" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker image rm "$IMAGE" >/dev/null 2>&1 || true
  rm -rf "$BUILD" "$FIXTURES" "$SCRATCH"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Narrow image build context includes exact auth source and only fixture files.
python "$STAGE/prepare_auth.py" "$BUILD/auth"
mkdir -p "$BUILD/scripts/tests/archive_http_stage"
for name in archive-history.py archive-scanner-candidates.py verify-scanner-archive.py read-scanner-history.py read-scanner-linked-display.py; do
  cp "$ROOT/scripts/$name" "$BUILD/scripts/"
done
for name in test_verify_scanner_archive.py test_scanner_linked_display.py scanner_display_staging_mock.py; do
  cp "$ROOT/scripts/tests/$name" "$BUILD/scripts/tests/"
done
for name in fixture_store.py worker.py service.py test_http_boundary.py browser_check.py; do
  cp "$STAGE/$name" "$BUILD/scripts/tests/archive_http_stage/"
done
cp "$STAGE/Dockerfile.test" "$BUILD/Dockerfile"
docker build --tag "$IMAGE" "$BUILD"

# The build has finished. Test processes have no external network, no credential
# inheritance; bind only the generated synthetic files and screenshot output.
RUN_FLAGS=(--user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges:true
           --read-only --tmpfs /tmp:rw,nosuid,nodev,size=512m --memory 3g --pids-limit 200)
docker run --rm --network none "${RUN_FLAGS[@]}" "$IMAGE"   python -m pytest /opt/stage/scripts/tests/archive_http_stage/test_http_boundary.py -q
docker run --rm --network none "${RUN_FLAGS[@]}" -v "$FIXTURES:/fixtures:rw" "$IMAGE"   python /opt/stage/scripts/tests/archive_http_stage/fixture_store.py /fixtures
python - "$SCRATCH/key" <<'PY'
import secrets, sys
from pathlib import Path
Path(sys.argv[1]).write_text(secrets.token_hex(32))
PY
chmod 600 "$SCRATCH/key"

docker network create --internal "$NET" >/dev/null
test "$(docker network inspect --format '{{.Internal}}' "$NET")" = true
docker create --name "$SERVICE" --network "$NET" "${RUN_FLAGS[@]}"   -v "$FIXTURES:/fixtures:ro" -v "$SCRATCH/key:/synthetic-key:ro" "$IMAGE"   python /opt/stage/scripts/tests/archive_http_stage/service.py /fixtures /synthetic-key >/dev/null
docker create --name "$BROWSER" --network "$NET" "${RUN_FLAGS[@]}" --shm-size 256m   -v "$FIXTURES:/fixtures:ro" -v "$SCRATCH/key:/synthetic-key:ro" -v "$OUTPUT:/screenshots:rw" "$IMAGE"   python /opt/stage/scripts/tests/archive_http_stage/browser_check.py /fixtures /synthetic-key /screenshots >/dev/null
for container in "$SERVICE" "$BROWSER"; do
  test "$(docker inspect --format '{{len .NetworkSettings.Networks}}' "$container")" = 1
  test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$container")" = "$NET"
  test "$(docker inspect --format '{{.HostConfig.Privileged}}' "$container")" = false
  test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$container")" = 0
done
docker start "$SERVICE" >/dev/null
docker exec "$SERVICE" python -c 'from pathlib import Path; assert all(l.split()[1]!="00000000" for l in Path("/proc/net/route").read_text().splitlines()[1:])'
docker start -a "$BROWSER"
test "$(docker inspect --format '{{.State.ExitCode}}' "$BROWSER")" = 0
test -s "$OUTPUT/history-complete.png"
test -s "$OUTPUT/history-partial.png"
test -s "$OUTPUT/history-corrupt.png"
echo "Test-only internal HTTP/browser staging completed. No external network or cloud resource."
