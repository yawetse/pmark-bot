"""Independent, archive-only historical display service.

No operational application, SQL connection, venue client, or execution route.
Only the independently mounted group inventory can select IDs or object versions.
The production entry point needs an external issuer, approved catalog publisher,
and dedicated read-only storage identity; it is not installed by existing deploys.
"""


from dataclasses import dataclass
from datetime import UTC, date, datetime
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

HERE = Path(__file__).resolve().parent
_spec = spec_from_file_location("archive_only_display", HERE / "read-scanner-linked-display.py")
display = module_from_spec(_spec)
_spec.loader.exec_module(display)
MAX_CATALOG = 2 * 1024 * 1024
MAX_INPUT = 512 * 1024
MAX_OUTPUT = 512 * 1024
MAX_TOKEN = 16 * 1024
MAX_OBJECT = 64 * 1024 * 1024
MAX_SECONDS = 12
CONNECT_SECONDS = 2
READ_SECONDS = 2
ROLE = "historical-reader"
PURPOSE = display.PURPOSE
ENVIRONMENT = "production"
SHA = re.compile(r"[a-f0-9]{64}\Z")
LABEL = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
PARTITION = r"environment=production/table=scanner_candidates/venue=polymarket_us/status=rejected/wallet_overlap=none/dt=\d{4}-\d{2}-\d{2}/run=[0-9a-f-]{36}"
ARCHIVE_KEY = re.compile(
    rf"historical-archive/v1/(?:manifests/{PARTITION}/manifest\.json|data/{PARTITION}/part-\d{{6}}-[0-9a-f]{{64}}\.parquet)\Z"
)
MANIFEST_KEY = re.compile(rf"historical-archive/v1/manifests/{PARTITION}/manifest\.json\Z")


class Unavailable(Exception):
    """Only a generic unavailable response may cross the service boundary."""


def require(condition):
    if not condition:
        raise Unavailable("Historical display unavailable")


def parse_json(data):
    def unique(items):
        result = {}
        for k, v in items:
            require(k not in result)
            result[k] = v
        return result
    def invalid_constant(_):
        raise Unavailable("Historical display unavailable")
    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid_constant)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("utf-8")


def text_value(value, limit):
    return isinstance(value, str) and 0 < len(value.encode("utf-8")) <= limit and not any(ord(c) < 32 for c in value)


def valid_version(value):
    return text_value(value, 1024) and value != "null"


@dataclass(frozen=True)
class Storage:
    bucket: str
    owner: str
    region: str

    def __post_init__(self):
        require(isinstance(self.bucket, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.bucket))
        require(isinstance(self.owner, str) and re.fullmatch(r"[0-9]{12}", self.owner))
        require(isinstance(self.region, str) and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", self.region))

    def payload(self):
        return dict(bucket=self.bucket, owner=self.owner, region=self.region)


class S3ExactVersionReader:
    """Real SDK surface with only exact-version HEAD and GET.

    Client is injected for stub tests. The worker creates the runtime S3 client.
    S3 validates ExpectedBucketOwner; manifest and part SHA checks are performed
    by the existing verifier, not ETags. No list, put, delete, or fallback.
    """

    def __init__(self, client, storage: Storage, *, deadline, clock=monotonic):
        self.client, self.storage, self.deadline, self.clock = client, storage, deadline, clock

    def check(self):
        require(self.clock() < self.deadline)

    def metadata(self, response, version, bound):
        require(isinstance(response, dict) and response.get("VersionId") == version
                and response.get("DeleteMarker") is not True
                and response.get("ServerSideEncryption") == "AES256")
        size = response.get("ContentLength")
        require(type(size) is int and 0 < size <= bound)
        return size

    def fetch(self, key, version, bound):
        body = None
        try:
            require(isinstance(key, str) and ARCHIVE_KEY.fullmatch(key)
                    and valid_version(version) and type(bound) is int and 0 < bound <= MAX_OBJECT)
            self.check()
            args = dict(Bucket=self.storage.bucket, Key=key, VersionId=version,
                        ExpectedBucketOwner=self.storage.owner)
            head = self.client.head_object(**args)
            self.check()
            size = self.metadata(head, version, bound)
            response = self.client.get_object(**args)
            body = response.get("Body")
            require(body is not None)
            self.check()
            require(self.metadata(response, version, bound) == size)
            buf = bytearray()
            while len(buf) < size:
                self.check()
                count = min(64 * 1024, size - len(buf))
                chunk = body.read(count)
                require(isinstance(chunk, bytes) and 0 < len(chunk) <= count)
                buf.extend(chunk)
            self.check()
            require(body.read(1) == b"")
            self.check()
            return bytes(buf)
        except Exception:
            raise Unavailable("Historical display unavailable") from None
        finally:
            if body is not None:
                try:
                    body.close()
                except Exception:
                    pass


def validate_inventory(ids, selected, archived):
    require(isinstance(ids, list) and len(ids) <= display.reader.MAX_IDS)
    require(all(isinstance(i, str) and str(UUID(i)) == i for i in ids) and len(set(ids)) == len(ids))
    require(isinstance(archived, dict) and set(archived) == set(ids))
    require(isinstance(selected, dict) and len(selected) <= display.reader.MAX_DAYS
            and set(archived.values()) == set(selected))
    for day, p in selected.items():
        require(isinstance(day, str) and str(date.fromisoformat(day)) == day
                and isinstance(p, dict) and set(p) == {"key", "version_id", "sha256"}
                and isinstance(p["key"], str) and MANIFEST_KEY.fullmatch(p["key"])
                and f"/dt={day}/" in p["key"] and valid_version(p["version_id"])
                and isinstance(p["sha256"], str) and SHA.fullmatch(p["sha256"]))


@dataclass(frozen=True)
class Group:
    revision: str
    environment: str
    ids: tuple[str, ...]
    grants: frozenset[tuple[str, str]]
    inventory: bytes  # canonical immutable JSON: no mutable shared dict

    def worker_payload(self):
        return parse_json(self.inventory)


def read_group(value):
    require(isinstance(value, dict) and set(value) ==
            {"environment", "grants", "record_ids", "selected_days", "archived_ids"})
    require(value["environment"] == ENVIRONMENT)
    grants = value["grants"]
    require(isinstance(grants, list) and 0 < len(grants) <= 1000)
    pairs = []
    for g in grants:
        require(isinstance(g, dict) and set(g) == {"subject", "role"}
                and text_value(g["subject"], 512) and g["role"] == ROLE)
        pairs.append((g["subject"], g["role"]))
    require(len(set(pairs)) == len(pairs))
    ids, selected, archived = (value[k] for k in ("record_ids", "selected_days", "archived_ids"))
    validate_inventory(ids, selected, archived)
    inventory = canonical(dict(record_ids=ids, selected_days=selected, archived_ids=archived))
    require(len(inventory) < MAX_INPUT - 2048)
    return Group(hashlib.sha256(canonical(value)).hexdigest(), ENVIRONMENT, tuple(ids),
                 frozenset(pairs), inventory)


class CatalogFile:
    """Authority publishes an atomic versioned inventory, mounted read-only.

    A server-selected file, not a client upload or object discovery. Each group
    revision hashes the entire authorized scope including grants and pointers.
    Reloaded before and after each worker (no persistent cache).
    """
    def __init__(self, path):
        self.path = Path(path)

    def group(self, label):
        require(isinstance(label, str) and LABEL.fullmatch(label))
        with self.path.open("rb") as f:
            data = f.read(MAX_CATALOG + 1)
        require(len(data) <= MAX_CATALOG)
        catalog = parse_json(data)
        require(isinstance(catalog, dict) and set(catalog) == {"schema", "groups"}
                and catalog["schema"] == "archive-display-catalog/v1"
                and isinstance(catalog["groups"], dict) and len(catalog["groups"]) <= 1000
                and label in catalog["groups"])
        return read_group(catalog["groups"][label])


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    environment: str


class JwtAuthorizer:
    """Verify pinned RSA key and explicitly scoped short-lived issuer tokens.

    No network key discovery, symmetric fallback or model/runtime auth imports.
    The external identity authority must issue this audience, role and purpose
    after verifying the user's account and permission.
    """
    def __init__(self, public_key, issuer, audience):
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        require(isinstance(public_key, bytes) and len(public_key) <= 32 * 1024)
        self.key = load_pem_public_key(public_key)
        require(isinstance(self.key, RSAPublicKey) and self.key.key_size >= 2048)
        require(text_value(issuer, 1024) and text_value(audience, 512))
        self.issuer, self.audience = issuer, audience

    def verify(self, token):
        import jwt
        require(text_value(token, MAX_TOKEN))
        header = jwt.get_unverified_header(token)
        require(set(header) <= {"alg", "typ", "kid"} and header.get("alg") == "RS256")
        required = ["iss", "aud", "sub", "exp", "iat", "nbf", "jti", "role", "environment", "purpose"]
        claims = jwt.decode(token, self.key, algorithms=["RS256"],
                            issuer=self.issuer, audience=self.audience,
                            options={"require": required, "strict_aud": True}, leeway=0)
        require(all(type(claims[k]) is int for k in ("iat", "nbf", "exp"))
                and 0 < claims["exp"] - claims["iat"] <= 300
                and claims["iat"] <= claims["nbf"] < claims["exp"]
                and text_value(claims["sub"], 512) and text_value(claims["jti"], 512)
                and claims["role"] == ROLE and claims["environment"] == ENVIRONMENT
                and claims["purpose"] == PURPOSE)
        return Principal(claims["sub"], ROLE, ENVIRONMENT)


def read_archive_only(inventory, fetch):
    require(isinstance(inventory, dict) and set(inventory) ==
            {"record_ids", "selected_days", "archived_ids"})
    ids, selected, archived = (inventory[k] for k in ("record_ids", "selected_days", "archived_ids"))
    validate_inventory(ids, selected, archived)
    return display.read_display(
        scope={"purpose": PURPOSE, "environment": ENVIRONMENT, "table": display.reader.TABLE,
               "record_ids": ids}, record_ids=ids, selected_days=selected,
        archived_ids=archived, hot_rows=[], fetch=fetch)


def validate_projection(value, group):
    try:
        require(isinstance(value, dict) and set(value) == set(display.unavailable()))
        total = len(group.ids)
        shown = min(total, display.DISPLAY_LIMIT)
        require(value["contract"] == PURPOSE and value["status"] == ("partial" if total > shown else "complete")
                and type(value["recordCount"]) is int and value["recordCount"] == total
                and type(value["displayedCount"]) is int and value["displayedCount"] == shown
                and type(value["omittedCount"]) is int and value["omittedCount"] == total - shown
                and isinstance(value["records"], list) and len(value["records"]) == shown)
        for expected, item in zip(group.ids, value["records"]):
            require(isinstance(item, dict) and set(item) == {"table", "id", "source", "record"}
                    and item["table"] == display.reader.TABLE and item["id"] == expected
                    and item["source"] == "verified_archive")
            row = item["record"]
            require(isinstance(row, dict) and set(row) == set(display.DISPLAY_FIELDS)
                    and row["id"] == expected and row["status"] == "rejected"
                    and isinstance(row["display_name"], str) and 0 < len(row["display_name"].encode()) <= 4096
                    and (row["refusal_reason"] is None or (isinstance(row["refusal_reason"], str)
                         and len(row["refusal_reason"].encode()) <= 4096))
                    and isinstance(row["created_at"], str) and len(row["created_at"]) <= 40)
            stamp = datetime.fromisoformat(row["created_at"])
            require(stamp.tzinfo is not None and stamp.utcoffset() == UTC.utcoffset(stamp))
        require(len(canonical(value)) <= MAX_OUTPUT)
        return value
    except Exception:
        return display.unavailable()


def bounded_worker(group, storage, timeout=MAX_SECONDS):
    # This process starts a single separately bounded child. Only ECS task-role
    # metadata is inherited, never shared credentials, profiles, proxy or endpoint
    # overrides, bearer tokens, or any of the operational application's variables.
    require(0 < timeout <= MAX_SECONDS)
    payload = canonical({"inventory": group.worker_payload(), "storage": storage.payload()})
    require(len(payload) <= MAX_INPUT)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent",
           "AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": "/dev/null",
           "AWS_SHARED_CREDENTIALS_FILE": "/dev/null", "AWS_REGION": storage.region,
           "AWS_DEFAULT_REGION": storage.region, "OPENBLAS_NUM_THREADS": "1",
           "OMP_NUM_THREADS": "1", "ARROW_NUM_THREADS": "1", "PYTHONUNBUFFERED": "1"}
    # Private ECS credential-endpoint relative URI supplied by the runtime only.
    relative = os.environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")
    if relative is not None:
        require(re.fullmatch(r"/v2/credentials/[A-Za-z0-9_-]{1,128}", relative))
        env["AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"] = relative
    try:
        # Anonymous local file + child RLIMIT_FSIZE prevents unbounded parent
        # capture. stdin carries only authorized catalog metadata, no token/key.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run([sys.executable, str(HERE / "historical_archive_worker.py")],
                                    input=payload, stdout=output, stderr=subprocess.DEVNULL,
                                    timeout=timeout, env=env)
            if result.returncode:
                return display.unavailable()
            output.seek(0)
            data = output.read(MAX_OUTPUT + 1)
            require(len(data) <= MAX_OUTPUT)
            return parse_json(data)
    except Exception:
        return display.unavailable()


class Service:
    def __init__(self, catalog, authorizer, storage, *, worker=bounded_worker):
        self.catalog, self.auth, self.storage, self.worker = catalog, authorizer, storage, worker
        self.slot = BoundedSemaphore(1)

    def authorize(self, token, environment, label, revision):
        require(environment == ENVIRONMENT and isinstance(revision, str) and SHA.fullmatch(revision))
        p = self.auth.verify(token)
        g = self.catalog.group(label)
        require(p.environment == g.environment == environment and (p.subject, p.role) in g.grants
                and g.revision == revision)
        return p, g

    def read(self, token, environment, label, revision):
        # Denial never starts the worker or reveals object/record IDs.
        try:
            p, group = self.authorize(token, environment, label, revision)
        except Exception:
            return 403, display.unavailable()
        if not self.slot.acquire(blocking=False):
            return 200, display.unavailable()
        try:
            value = self.worker(group, self.storage)
            # Reverify token expiry, subject/role, and authoritative group revision
            # before exposing any results. Authorization failures are fail-closed.
            try:
                after, current = self.authorize(token, environment, label, revision)
                require(p == after and group == current)
            except Exception:
                return 403, display.unavailable()
            return 200, validate_projection(value, group)
        except Exception:
            return 200, display.unavailable()
        finally:
            self.slot.release()


def create_app(service):
    from fastapi import FastAPI, Header, Request
    from fastapi.responses import JSONResponse
    # Imported Request must be available for FastAPI's annotation resolution.
    service_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    def response(value, status):
        return JSONResponse(value, status_code=status, headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'",
        })

    @service_app.get("/history/{environment}/{group}/{revision}")
    def history(environment: str, group: str, revision: str, request: Request,
                authorization: str | None = Header(default=None)):
        if request.query_params or not authorization or not authorization.startswith("Bearer "):
            return response(display.unavailable(), 403)
        status, value = service.read(authorization[len("Bearer "):], environment, group, revision)
        return response(value, status)

    return service_app


def main():
    import argparse
    import uvicorn
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--catalog", required=True)
    p.add_argument("--public-key", required=True)
    p.add_argument("--issuer", required=True)
    p.add_argument("--audience", required=True)
    p.add_argument("--bucket", required=True)
    p.add_argument("--owner", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--port", type=int, default=8080)
    args = p.parse_args()
    with Path(args.public_key).open("rb") as key:
        auth = JwtAuthorizer(key.read(32 * 1024 + 1), args.issuer, args.audience)
    service = Service(CatalogFile(args.catalog), auth, Storage(args.bucket, args.owner, args.region))
    # Internal network only; TLS, route authentication, ingress concurrency cap
    # and request size limits are required at the independently approved proxy.
    uvicorn.run(create_app(service), host="127.0.0.1", port=args.port,
                access_log=False, limit_concurrency=8, workers=1, proxy_headers=False)


if __name__ == "__main__":
    main()
