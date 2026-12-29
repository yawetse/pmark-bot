"""Opt-in private read planner over one read-only PostgreSQL MVCC snapshot.

No default pool, issuer, tenant mapping, routes, storage client, or deployment.
The trusted composition must supply a dedicated SELECT-only connection factory,
current identity/policy, a private plan publisher, and signed worker client.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import fcntl
import hashlib
import os
from pathlib import Path
import tempfile

from psycopg.rows import dict_row

from historical_scanner_read_compat import _checked_page, order_key, native_row, tier
from private_historical_raw_protocol import (
    MAX_ARCHIVE_ROWS, MAX_CATALOG_BYTES, MAX_PARTITIONS, MAX_PLAN_BYTES, MAX_TTL,
    PLAN_SCHEMA, PrivateRawUnavailable, canonical, digest, parse, require,
    scope_from_app, sha_value, text_value, uuid_value, validate_plan,
)

MAX_MANIFESTS = 4096
MAX_SQL_PAGE_BYTES = 32 * 1024 * 1024
HOT = "shared.scanner_candidates"
COLD = "scanner_history_archive.scanner_candidates"
MANIFESTS = "scanner_history_archive.manifests"
META = "archive_day,object_key,object_version,encode(manifest_sha256,'hex') AS manifest_sha256,encode(logical_rows_sha256,'hex') AS logical_rows_sha256,row_count"


def _projection(cols):
    # PostgreSQL JSONB text is part of the reviewed archive digest; do not
    # round-trip through JSON dicts before comparing archived row hashes.
    return ",".join(f"{c}::text AS {c}" if c in tier.scanner.JSON_COLUMNS else c for c in cols)


@contextmanager
def snapshot(connect):
    """Require a new dedicated connection; never borrow an existing transaction."""
    with connect() as conn:
        require(not conn.autocommit and conn.info.transaction_status.name == "IDLE")
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '4s'")
            cursor.execute("SET LOCAL lock_timeout = '1s'")
            cursor.execute("SET LOCAL idle_in_transaction_session_timeout = '12s'")
            cursor.execute("SET LOCAL TIME ZONE 'UTC'")
            cursor.execute("SELECT current_setting('transaction_isolation') AS isolation,current_setting('transaction_read_only') AS readonly")
            require(cursor.fetchone() == {"isolation":"repeatable read","readonly":"on"})
            yield cursor


def revision(cursor):
    """Pin the entire bounded immutable manifest registry, not a caller key."""
    cursor.execute(f"SELECT id,{META} FROM {MANIFESTS} ORDER BY id LIMIT %s", (MAX_MANIFESTS+1,))
    rows=cursor.fetchall()
    require(len(rows)<=MAX_MANIFESTS)
    return digest([dict(r, archive_day=r["archive_day"].isoformat()) for r in rows])


def _bounded_rows(cursor, query, parameters, bound):
    # Measure the exact bounded SQL projection before materializing it in the
    # application. Both reads use the same repeatable-read snapshot; an
    # oversized row/page fails rather than becoming a silently truncated page.
    cursor.execute("SELECT coalesce(sum(octet_length(row_to_json(q)::text)),0) AS bytes FROM ("+query+") q",parameters)
    require(0<=cursor.fetchone()["bytes"]<=bound)
    cursor.execute(query,parameters)
    return cursor.fetchall()


def _page(cursor, *, environment, ids, before=None, limit, header):
    cols = "id,environment,created_at,manifest_id,encode(full_row_sha256,'hex') AS full_row_sha256" if header else _projection(tier.scanner.COLUMNS)
    table = COLD if header else HOT
    where=["environment=%s"]; values=[environment]
    if ids is not None:
        where.append("id = ANY(%s)");values.append(sorted(ids))
    if before is not None:
        where.append("(created_at,id)<(%s,%s)");values.extend(before)
    query=f"SELECT {cols} FROM {table} WHERE "+" AND ".join(where)+" ORDER BY created_at DESC,id DESC LIMIT %s"
    return _checked_page(_bounded_rows(cursor,query,(*values,limit),MAX_SQL_PAGE_BYTES),environment=environment,ids=ids,before=before,limit=limit,header=header)


def _partition(cursor, mid, remaining):
    require(type(mid) is int and mid>0)
    cursor.execute(f"SELECT {META} FROM {MANIFESTS} WHERE id=%s",(mid,))
    meta=cursor.fetchone()
    require(meta is not None and type(meta['row_count']) is int and 0<meta['row_count']<=remaining)
    query=f"SELECT {_projection(tier.RETAINED)},encode(full_row_sha256,'hex') AS full_row_sha256 FROM {COLD} WHERE manifest_id=%s ORDER BY id LIMIT %s"
    rows=_bounded_rows(cursor,query,(mid,meta['row_count']+1),MAX_PLAN_BYTES)
    require(len(rows)==meta['row_count'])
    compact=tier.canonical_compact_readback(meta,rows)
    pointer=dict(key=compact['manifest']['object_key'],version_id=compact['manifest']['object_version'],sha256=compact['manifest']['manifest_sha256'])
    return pointer,compact


def build_page(cursor, grant, tenant):
    """Freeze globally ordered hot rows and exact selected cold membership.

    Only the chosen cold subset crosses the private transport. Every observed
    overlap must match the SQL full-row hash even if outside the final page.
    """
    scope=scope_from_app(grant)
    require(text_value(tenant,512) and uuid_value(grant.grant_id)
            and sha_value(grant.catalog_revision) and grant.expires_at.tzinfo is not None
            and grant.expires_at.microsecond==0
            and 0<(grant.expires_at-datetime.now(UTC)).total_seconds()<=MAX_TTL
            and revision(cursor)==grant.catalog_revision)
    ids=set(scope["record_ids"]) if scope["record_ids"] is not None else None
    limit=scope["limit"];env=scope["environment"]
    hot=_page(cursor,environment=env,ids=ids,limit=limit,header=False)
    cold=_page(cursor,environment=env,ids=ids,limit=limit,header=True)
    def peers(page, header):
        wanted=set(page)
        return _page(cursor,environment=env,ids=wanted,limit=len(wanted),header=header) if wanted else {}
    hot_peers=peers(cold,False);cold_peers=peers(hot,True)
    for base,other in [(hot,hot_peers),(cold,cold_peers)]:
        require(all(base[i]==other[i] for i in base.keys() & other.keys()))
    all_hot={**hot,**hot_peers};all_cold={**cold,**cold_peers}
    overlap=all_hot.keys() & all_cold.keys()
    for i in overlap:
        h=all_hot[i];c=all_cold[i]
        require(order_key(h)==order_key(c))
        require(hashlib.sha256(tier.scanner.row_digest(h,h['created_at'].astimezone(UTC).date())).hexdigest()==c['full_row_sha256'])
    candidates={**hot,**cold}
    selected=sorted(candidates,key=lambda i:order_key(candidates[i]),reverse=True)[:limit]
    cold_ids=[i for i in selected if i in all_cold]
    mids={all_cold[i]['manifest_id'] for i in cold_ids}
    require(len(mids)<=MAX_PARTITIONS)
    parts=[];total=0;plan_bytes=0
    for mid in sorted(mids):
        pointer,compact=_partition(cursor,mid,MAX_ARCHIVE_ROWS-total)
        total+=len(compact['rows'])
        member={r['id']:r for r in compact['rows']}
        assigned=[i for i in cold_ids if all_cold[i]['manifest_id']==mid]
        for i in assigned:
            head=all_cold[i]
            require(i in member and member[i]['full_row_sha256']==head['full_row_sha256']
                    and member[i]['created_at']==tier.scanner.base.normalize(head['created_at']))
        part=dict(pointer=pointer,compact=compact,selected_ids=assigned)
        plan_bytes+=len(canonical(part));require(plan_bytes<=MAX_PLAN_BYTES)
        parts.append(part)
    # Overlapping selected records are recovered and compared against hot too.
    selected_hot={i:native_row(all_hot[i]) for i in selected if i in all_hot}
    plan=None
    if cold_ids:
        plan=validate_plan(dict(schema=PLAN_SCHEMA,scope=scope,tenant=tenant,
            grant_id=grant.grant_id,catalog_revision=grant.catalog_revision,
            expires_at=int(grant.expires_at.timestamp()),selected_ids=cold_ids,partitions=parts))
    return selected,selected_hot,plan


class AtomicGrantPublisher:
    """Trusted private catalog writer; one immutable plan per grant, revoke on exit.

    The directory must be preconfigured private to the trusted publisher/worker.
    Atomic replacement and a process-shared lock avoid lost updates. Worker is
    read-only; no caller can choose the file or overwrite an issued grant.
    """
    def __init__(self,path):
        self.path=Path(path)
        require(self.path.parent.is_dir() and self.path.parent.stat().st_mode & 0o077 == 0)
    @contextmanager
    def _locked(self):
        fd=os.open(self.path.with_suffix(".lock"),os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"rb") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            try:yield
            finally:fcntl.flock(lock,fcntl.LOCK_UN)
    def _load(self):
        try:
            fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(fd,"rb") as f:doc=parse(f.read(MAX_CATALOG_BYTES+1),MAX_CATALOG_BYTES)
        except FileNotFoundError:
            return {}
        require(isinstance(doc,dict) and set(doc)=={"schema","plans"} and doc["schema"]=="private-raw-grant-catalog/v1" and isinstance(doc["plans"],dict) and len(doc["plans"])<=128)
        for id,p in doc["plans"].items():
            require(uuid_value(id) and validate_plan(p)["grant_id"]==id)
        return doc["plans"]
    def _write(self,plans):
        raw=canonical(dict(schema="private-raw-grant-catalog/v1",plans=plans))
        require(len(raw)<=MAX_CATALOG_BYTES and len(plans)<=128)
        fd,tmp=tempfile.mkstemp(prefix=".grant-",dir=self.path.parent)
        try:
            with os.fdopen(fd,"wb") as f:f.write(raw);f.flush();os.fsync(f.fileno())
            os.replace(tmp,self.path)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
    def publish(self,plan):
        validate_plan(plan)
        with self._locked():
            plans=self._load();now=datetime.now(UTC).timestamp()
            require(now<plan["expires_at"]<=now+MAX_TTL and plan["grant_id"] not in plans)
            plans={i:p for i,p in plans.items() if p["expires_at"]>now}
            plans[plan["grant_id"]]=plan
            self._write(plans)
    def revoke(self,grant_id):
        require(uuid_value(grant_id))
        with self._locked():
            plans=self._load();plans.pop(grant_id,None);self._write(plans)


class SignedHistoricalPage:
    """Actual adapter for the opt-in app boundary; never accepts a browser token.

    authorize(grant, ids) must be a current independent policy check;
    tenant_for(grant) must map independently authenticated subject to tenant.
    mint(plan) is the private issuer (not provided by this module).
    """
    def __init__(self,*,connect,authorize,tenant_for,publisher,mint,client):
        self.connect=connect;self.authorize=authorize;self.tenant_for=tenant_for
        self.publisher=publisher;self.mint=mint;self.client=client
    def read(self,grant):
        published=False
        try:
            require(self.authorize(grant,None) is True)
            tenant=self.tenant_for(grant)
            with snapshot(self.connect) as cursor:
                selected,hot,plan=build_page(cursor,grant,tenant)
            require(self.authorize(grant,frozenset(selected)) is True and self.tenant_for(grant)==tenant)
            cold={}
            if plan:
                self.publisher.publish(plan);published=True
                token=self.mint(plan)
                require(self.authorize(grant,frozenset(selected)) is True)
                rows=self.client.read(grant=grant,tenant=tenant,plan_sha256=digest(plan),expected_ids=plan["selected_ids"],token=token)
                cold={r["id"]:r for r in rows}
                require(all(hot[i]==cold[i] for i in hot.keys() & cold.keys()))
            result=[cold[i] if i in cold else hot[i] for i in selected]
            require(self.authorize(grant,frozenset(selected)) is True and self.tenant_for(grant)==tenant)
            require(datetime.now(UTC)<grant.expires_at)
            return result
        except Exception:
            raise PrivateRawUnavailable() from None
        finally:
            # Revocation failure must never turn into a successful page.
            if published:
                try:self.publisher.revoke(grant.grant_id)
                except Exception:raise PrivateRawUnavailable() from None
