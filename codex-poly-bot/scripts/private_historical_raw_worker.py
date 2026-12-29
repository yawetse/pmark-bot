"""Independent, explicitly composed private raw archive worker.

No HTTP listener, operational application, SQL client, provider/order code,
production identity, or default credential provider. Catalog and fetch factory
are supplied by a separately reviewed trusted deployment. Only the selected
raw rows leave this worker over an authenticated private transport.
"""
from __future__ import annotations

from pathlib import Path
import os
import stat
from threading import BoundedSemaphore
from time import monotonic

from private_historical_raw_protocol import (
    MAX_CATALOG_BYTES, MAX_PLAN_BYTES, MAX_FETCH_BYTES, MAX_RESULT_BYTES, MAX_SECONDS, MAX_TOKEN,
    UNAVAILABLE, PrivateGrantVerifier, PrivateRawUnavailable, canonical, digest,
    matches, parse, require, signed_result, tier, uuid_value, validate_plan,
)


class FileGrantCatalog:
    """Server-owned atomic immutable plan publication and revocation.

    File path is configured only by the worker operator, never from a request.
    The external authority revokes by atomic removal/replacement; each lookup
    reloads the file. No client-specified path, S3 listing or database access.
    """
    def __init__(self, path):
        self.path=Path(path)

    def lookup(self, grant_id):
        require(uuid_value(grant_id))
        with self.path.open('rb') as handle:
            raw=handle.read(MAX_CATALOG_BYTES+1)
        doc=parse(raw,MAX_CATALOG_BYTES)
        require(isinstance(doc,dict) and set(doc)=={'schema','plans'} and doc['schema']=='private-raw-grant-catalog/v1'
                and isinstance(doc['plans'],dict) and len(doc['plans'])<=128 and grant_id in doc['plans'])
        plan=doc['plans'][grant_id]
        require(isinstance(plan,dict) and plan.get('grant_id')==grant_id)
        packed=canonical(plan);require(len(packed)<=MAX_PLAN_BYTES)
        return packed


class PrivateRawWorker:
    """Verify a signed bearer grant independently and reconstruct exact selected rows.

    Catalog reads and fetch factory are injected from trusted server configuration.
    ``fetch_factory(deadline)`` returns a context manager yielding a bounded,
    exact-version/owner S3 fetch function (or an isolated synthetic fixture).
    Worker responses are separately signed. No partial response, no raw errors.
    A future transport must independently authenticate the caller and worker.
    """
    def __init__(self, *, verifier: PrivateGrantVerifier, lookup_plan, fetch_factory, response_key):
        self.verifier=verifier
        self.lookup_plan=lookup_plan
        self.fetch_factory=fetch_factory
        self.response_key=response_key
        self._slot=BoundedSemaphore(1)

    def handle(self, token):
        if not self._slot.acquire(blocking=False):return UNAVAILABLE
        try:
            deadline=monotonic()+MAX_SECONDS
            claims=self.verifier.verify(token)
            initial=self.lookup_plan(claims['grant_id'])
            plan=validate_plan(parse(initial,MAX_PLAN_BYTES))
            matches(claims,plan)
            initial_hash=digest(plan)
            require(initial==canonical(plan))
            def revalidate():
                require(monotonic()<deadline)
                now=self.verifier.verify(token)
                require(now==claims)
                current=self.lookup_plan(claims['grant_id'])
                require(current==initial and digest(parse(current,MAX_PLAN_BYTES))==initial_hash)
                matches(now,plan)
            # No storage initialization or read before independent grant and
            # complete server-owned plan verification/revocation check.
            revalidate()
            byte_count=0
            recovered={}
            with self.fetch_factory(deadline) as exact_fetch:
                def fetch(key,version,bound):
                    nonlocal byte_count
                    require(monotonic()<deadline and type(bound) is int and 0<bound<=MAX_FETCH_BYTES)
                    require(byte_count + bound <= MAX_FETCH_BYTES)
                    data=exact_fetch(key,version,bound)
                    require(isinstance(data,bytes) and 0<len(data)<=bound)
                    byte_count+=len(data)
                    require(byte_count<=MAX_FETCH_BYTES and monotonic()<deadline)
                    return data
                for part in plan['partitions']:
                    revalidate()
                    compact=part['compact']; complete_ids=[r['id'] for r in compact['rows']]
                    rows=tier.reconstruct_partition(compact,part['pointer'],fetch,complete_ids)
                    by_id={r['id']:r for r in rows}
                    require(all(i in by_id and i not in recovered for i in part['selected_ids']))
                    for ident in part['selected_ids']:recovered[ident]=by_id[ident]
                    # Only server-selected rows survive the partition scope.
                    del rows,by_id
                    revalidate()
            require(set(recovered)==set(plan['selected_ids']))
            ordered=[recovered[i] for i in plan['selected_ids']]
            revalidate()
            response=signed_result(plan,ordered,self.response_key)
            revalidate()  # revocation/expiry while building response fails closed
            return response
        except Exception:
            return UNAVAILABLE
        finally:
            self._slot.release()


def write_private_result(fd, payload):
    """Only an inherited private pipe/file may carry raw output, never stdio logs."""
    require(type(fd) is int and fd>=3 and isinstance(payload,bytes) and 0<len(payload)<=MAX_RESULT_BYTES)
    dest=os.fstat(fd)
    require(stat.S_ISFIFO(dest.st_mode) or stat.S_ISREG(dest.st_mode))
    for std in (1,2):
        try: other=os.fstat(std)
        except OSError: continue
        require((dest.st_dev,dest.st_ino)!=(other.st_dev,other.st_ino))
    with os.fdopen(os.dup(fd),'wb') as out:
        out.write(payload)
        out.flush()
