"""Private archive raw-row transport; not an HTTP or operational bot endpoint.

Only a trusted issuer and independently published, immutable grant plan may
select exact archived rows. Browser/HTTP inputs never contain storage locators.
The receiver validates a separately signed response against its own plan.
"""
from __future__ import annotations

import base64
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import re
from time import time
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
import jwt

from historical_scanner_read_compat import native_row, tier

AUDIENCE = "niles-private-historical-raw/v1"
TOKEN_TYPE = "niles-private-raw+jwt"
ROLE = "historical-raw-reader"
PLAN_SCHEMA = "private-raw-read-plan/v1"
RESULT_SCHEMA = "private-raw-read-result/v1"
MAX_TOKEN = 16 * 1024
MAX_PLAN_BYTES = 16 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_CATALOG_BYTES = 32 * 1024 * 1024
MAX_ROWS = 1000
MAX_LINKED_IDS = 10000
MAX_PARTITIONS = 8
MAX_ARCHIVE_ROWS = 20000
MAX_FETCH_BYTES = 128 * 1024 * 1024
MAX_TTL = 60
MAX_SECONDS = 12
SHA = re.compile(r"[0-9a-f]{64}\Z")
_PURPOSES = {"pipeline-detail", "scenario", "explorer"}
_CLAIMS = {"iss", "aud", "sub", "tenant", "iat", "nbf", "exp", "jti", "role",
           "environment", "purpose", "request_id", "grant_id", "catalog_revision",
           "scope_sha256", "plan_sha256"}
_SCOPE = {"request_id", "subject", "purpose", "environment", "run_id", "record_ids", "limit", "dataset"}
_PLAN = {"schema", "scope", "tenant", "grant_id", "catalog_revision", "expires_at", "selected_ids", "partitions"}
_RESULT = {"schema", "status", "request_id", "grant_id", "catalog_revision", "scope_sha256", "plan_sha256", "tenant", "records"}
UNAVAILABLE = b'{"status":"unavailable"}'


class PrivateRawUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("Private historical data unavailable")


def require(condition):
    if not condition:
        raise PrivateRawUnavailable()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def parse(data, bound):
    require(isinstance(data, bytes) and 0 < len(data) <= bound)
    def unique(items):
        result = {}
        for k, v in items:
            require(k not in result)
            result[k] = v
        return result
    def reject_constant(_):
        raise PrivateRawUnavailable()
    return json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant)


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def text_value(value, limit=256):
    return isinstance(value, str) and 0 < len(value.encode("utf-8")) <= limit and not any(ord(c) < 32 for c in value)


def uuid_value(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except Exception:
        return False


def sha_value(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def validate_scope(scope):
    require(isinstance(scope, dict) and set(scope) == _SCOPE)
    require(uuid_value(scope["request_id"]) and text_value(scope["subject"], 512)
            and scope["purpose"] in _PURPOSES and scope["environment"] == "production"
            and scope["dataset"] == "scanner_candidates" and type(scope["limit"]) is int)
    if scope["purpose"] == "explorer":
        require(scope["run_id"] is None and scope["record_ids"] is None and 1 <= scope["limit"] <= 500)
    else:
        ids = scope["record_ids"]
        require(text_value(scope["run_id"]) and isinstance(ids, list) and 0 < len(ids) <= MAX_LINKED_IDS
                and all(text_value(i) for i in ids) and ids == sorted(set(ids)) and 1 <= scope["limit"] <= MAX_ROWS)
    return scope


def scope_from_app(grant):
    """Convert explicit app-side grant metadata, never mint a worker credential."""
    s = grant.scope
    value = dict(request_id=s.request_id, subject=s.subject, purpose=s.purpose, environment=s.environment.value,
                 run_id=s.run_id, record_ids=sorted(s.record_ids) if s.record_ids is not None else None,
                 limit=s.limit, dataset=s.dataset)
    return validate_scope(value)


def selected_ids(value, limit):
    require(isinstance(value, list) and 0 < len(value) <= limit
            and all(uuid_value(i) for i in value) and len(set(value)) == len(value))
    return value


def validate_plan(plan):
    """Validate the complete trusted SQL/catalog plan before reading any object."""
    require(isinstance(plan, dict) and set(plan) == _PLAN and plan["schema"] == PLAN_SCHEMA)
    scope=validate_scope(plan["scope"])
    require(text_value(plan["tenant"], 512) and uuid_value(plan["grant_id"])
            and sha_value(plan["catalog_revision"]) and type(plan["expires_at"]) is int)
    ids=selected_ids(plan["selected_ids"],scope["limit"])
    if scope["record_ids"] is not None:
        require(set(ids) <= set(scope["record_ids"]))
    parts=plan["partitions"]
    require(isinstance(parts,list) and 0 < len(parts) <= MAX_PARTITIONS)
    seen=set(); complete=set(); pointer_keys=set(); total=0
    for p in parts:
        require(isinstance(p,dict) and set(p)=={"pointer","compact","selected_ids"})
        ptr, compact=p["pointer"],p["compact"]
        require(isinstance(ptr,dict) and set(ptr)=={"key","version_id","sha256"}
                and text_value(ptr["key"],4096) and text_value(ptr["version_id"],1024)
                and ptr["version_id"]!="null" and sha_value(ptr["sha256"]) and ptr["key"] not in pointer_keys)
        pointer_keys.add(ptr["key"])
        require(isinstance(compact,dict) and set(compact)=={"format","manifest","rows"} and compact["format"]=="scanner-compact/v1")
        meta, rows=compact["manifest"],compact["rows"]
        require(isinstance(meta,dict) and set(meta)=={"archive_day","object_key","object_version","manifest_sha256","logical_rows_sha256","row_count"}
                and meta["object_key"]==ptr["key"] and meta["object_version"]==ptr["version_id"]
                and meta["manifest_sha256"]==ptr["sha256"] and sha_value(meta["logical_rows_sha256"])
                and isinstance(rows,list) and type(meta["row_count"]) is int and 0 < len(rows)==meta["row_count"] <= MAX_ARCHIVE_ROWS)
        total+=len(rows);require(total<=MAX_ARCHIVE_ROWS)
        assigned=selected_ids(p["selected_ids"],scope["limit"])
        require(not (seen & set(assigned)))
        member=[]
        for r in rows:
            require(isinstance(r,dict) and set(r)==set(tier.STAGED_COLUMNS) and uuid_value(r["id"])
                    and r["environment"]=="production" and sha_value(r["full_row_sha256"]))
            member.append(r["id"])
        require(member==sorted(set(member)) and not (complete & set(member)) and set(assigned)<=set(member))
        complete.update(member);seen.update(assigned)
    require(seen==set(ids) and len(canonical(plan))<=MAX_PLAN_BYTES)
    return plan


class PrivateGrantVerifier:
    """Distinct audience/type/role and pinned RS256 authority; no key discovery."""
    def __init__(self, *, issuer, public_key):
        require(text_value(issuer,1024) and isinstance(public_key,bytes) and len(public_key)<=32*1024)
        self.issuer=issuer
        self.key=load_pem_public_key(public_key)
        require(isinstance(self.key,RSAPublicKey) and self.key.key_size>=2048)

    def verify(self, token):
        try:
            require(text_value(token,MAX_TOKEN))
            header=jwt.get_unverified_header(token)
            require(header=={"alg":"RS256","typ":TOKEN_TYPE})
            c=jwt.decode(token,self.key,algorithms=["RS256"],issuer=self.issuer,audience=AUDIENCE,
                         leeway=0,options={"require":sorted(_CLAIMS),"strict_aud":True})
            require(set(c)==_CLAIMS and c["role"]==ROLE and c["environment"]=="production"
                    and c["purpose"] in _PURPOSES and text_value(c["sub"],512) and text_value(c["tenant"],512)
                    and all(uuid_value(c[x]) for x in ("jti","request_id","grant_id"))
                    and all(sha_value(c[x]) for x in ("scope_sha256","plan_sha256","catalog_revision"))
                    and all(type(c[x]) is int for x in ("iat","nbf","exp"))
                    and c["iat"]<=c["nbf"]<c["exp"] and 0<c["exp"]-c["iat"]<=MAX_TTL and time()<c["exp"])
            return c
        except Exception:
            raise PrivateRawUnavailable() from None


def matches(claims, plan):
    scope=plan["scope"]
    require(claims["sub"]==scope["subject"] and claims["tenant"]==plan["tenant"]
            and claims["purpose"]==scope["purpose"] and claims["environment"]==scope["environment"]
            and claims["request_id"]==scope["request_id"] and claims["grant_id"]==plan["grant_id"]
            and claims["catalog_revision"]==plan["catalog_revision"] and claims["exp"]==plan["expires_at"]
            and claims["scope_sha256"]==digest(scope) and claims["plan_sha256"]==digest(plan) and time()<plan["expires_at"])


def result_metadata(plan):
    return dict(schema=RESULT_SCHEMA,status="ok",request_id=plan["scope"]["request_id"],grant_id=plan["grant_id"],
                catalog_revision=plan["catalog_revision"],scope_sha256=digest(plan["scope"]),plan_sha256=digest(plan),tenant=plan["tenant"])


def encode_rows(rows):
    return [{k:tier.scanner.base.normalize(r[k]) for k in tier.scanner.COLUMNS} for r in rows]


def decode_rows(records):
    require(isinstance(records,list) and len(records)<=MAX_ROWS)
    rows=[]
    for raw in records:
        require(isinstance(raw,dict) and set(raw)==set(tier.scanner.COLUMNS))
        r=dict(raw)
        for col in tier.scanner.NUMERIC_COLUMNS:
            if r[col] is not None:
                require(isinstance(r[col],str));r[col]=Decimal(r[col]);require(r[col].is_finite())
        require(isinstance(r["created_at"],str));r["created_at"]=datetime.fromisoformat(r["created_at"])
        require(r["created_at"].tzinfo is not None)
        r["created_at"]=r["created_at"].astimezone(UTC)
        # Re-run the same reviewed archive classification and native typed shape.
        tier.scanner.row_digest(r,r["created_at"].date())
        rows.append(native_row(r))
    return rows


def signed_result(plan, rows, response_key):
    require(isinstance(response_key,Ed25519PrivateKey))
    raw=encode_rows(rows);require([r["id"] for r in raw]==plan["selected_ids"])
    body={**result_metadata(plan),"records":raw}
    payload=canonical(body)
    require(len(payload)<=MAX_RESULT_BYTES)
    wire=canonical(dict(payload=body,signature=base64.b64encode(response_key.sign(payload)).decode("ascii")))
    require(len(wire)<=MAX_RESULT_BYTES)
    return wire


class PrivateRawClient:
    """Verify the private worker's separate response signature and exact page.

    ``transport`` is explicitly supplied by a trusted private composition;
    it receives only a scoped signed token, not paths, SQL, or a grant plan.
    """
    def __init__(self, *, response_public_key, transport):
        require(isinstance(response_public_key,bytes) and len(response_public_key)<=32*1024)
        self.key=load_pem_public_key(response_public_key)
        require(isinstance(self.key,Ed25519PublicKey))
        self.transport=transport

    def read(self, *, grant, tenant, plan_sha256, expected_ids, token):
        try:
            scope=scope_from_app(grant)
            require(text_value(tenant,512) and sha_value(plan_sha256) and uuid_value(grant.grant_id)
                    and sha_value(grant.catalog_revision) and grant.expires_at.tzinfo is not None
                    and 0<(grant.expires_at-datetime.now(UTC)).total_seconds()<=MAX_TTL
                    and text_value(token,MAX_TOKEN))
            ids=selected_ids(list(expected_ids),scope['limit'])
            if scope['record_ids'] is not None:require(set(ids)<=set(scope['record_ids']))
            wire=self.transport(token)
            value=parse(wire,MAX_RESULT_BYTES)
            require(isinstance(value,dict) and set(value)=={"payload","signature"} and isinstance(value["signature"],str))
            body=value["payload"]
            require(isinstance(body,dict) and set(body)==_RESULT)
            sig=base64.b64decode(value["signature"],validate=True)
            require(len(sig)==64);self.key.verify(sig,canonical(body))
            expected=dict(schema=RESULT_SCHEMA,status="ok",request_id=scope["request_id"],grant_id=grant.grant_id,
                          catalog_revision=grant.catalog_revision,scope_sha256=digest(scope),plan_sha256=plan_sha256,tenant=tenant)
            require(all(body[k]==v for k,v in expected.items()))
            rows=decode_rows(body["records"])
            require([r["id"] for r in rows]==ids and datetime.now(UTC)<grant.expires_at)
            return rows
        except Exception:
            raise PrivateRawUnavailable() from None
