# Consistent private historical page planner (not enabled)

The draft source adapter in `scripts/private_historical_page.py` is a
server-only, opt-in composition of the existing dashboard read boundary,
PostgreSQL hot/compact catalogs, and independently signed raw reader.

- A dedicated, freshly opened SELECT-only database connection executes each
  granted scanner page at **REPEATABLE READ, READ ONLY**, with short local
  statement, lock and idle transaction deadlines. No connection/secret is
  loaded automatically. Queries use fixed relation names and bound parameters.
- The grant is tied to a bounded (4,096 manifests) registry revision computed
  from ordered immutable manifest metadata in the same snapshot. The separate
  authorization policy must independently recheck current registry revision,
  subject, tenant, scope and revocation before and after the read.
- Bounded top-N hot and compact SQL queries and exact overlap lookups select
  globally ordered IDs. Overlapping full-row hashes are checked against SQL
  even outside the final page. Only final selected cold rows are placed in the
  worker response. Each selected partition's entire compact membership, pinned
  object version and hashes are independently verified by the private worker;
  selected overlap rows must match the hot native shape exactly. Unselected
  overlaps are not fetched from storage.
- A trusted publisher writes plans atomically in a private runtime directory
  under a cross-process lock, rejects replacement of live grants, cleans
  expired plans on publication, and revokes the plan even on failure. The
  compact plan excludes source payloads. Caller never selects a path or key.
  A private issuer supplies the signed JWT; a pinned client verifies the
  independently signed result. No public raw route or default wiring exists.
- The end-to-end fixture starts a synthetic PostgreSQL 18 instance on a private
  temporary Unix socket with TCP disabled, seeds only generic fixtures, compares
  actual FastAPI GET/POST dashboard responses to full SQL, and tests concurrent
  MVCC changes, read-only mutation denial, grant and catalog failures, exact
  overlap failures and plan revocation. It runs in CI with Docker network none.

Not a production rollout or permission to prune. The actual authoritative
identity/tenant mapping, catalog immutability enforcement and change/revocation
authority, dedicated SQL role/transport, issuer key management, private IPC,
request-level resource/latency benchmarks and real catalog population remain
separate integration gates. Atomic publication is a single private filesystem
authority, not a distributed one-time-token service. The snapshot freezes one
granted page, not multiple unrelated requests; no database mutation is made.
Physical reclamation or a smaller production RDS instance is not established.
