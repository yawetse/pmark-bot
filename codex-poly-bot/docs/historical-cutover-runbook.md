# Historical scanner storage: cutover and physical reclamation runbook

**Status: design only.** No environment is provisioned, no production data is
read, no credentials are accessed, and no deploy, deletion, or order action is
authorized by this document. Keep the ordinary trading deployment separate.
The signed page/worker and SQL parity tests are necessary, not sufficient.

## Decision and current source blockers

Keep current operational PostgreSQL rows and the authoritative financial/order
ledger. Move only reviewed historical public-observation payloads to versioned,
verified Zstd Parquet in private S3; keep typed SQL lineage and references needed
for current, audit, historical detail and replay consumers. Use a replacement
PostgreSQL instance if we need to lower provisioned database storage. Ordinary
VACUUM makes pages reusable; it does not reduce RDS allocation. VACUUM FULL
rewrites and locks relations, requires spare space, and is not an RDS shrink.

The current source cannot be used for a production cutover as-is:

| Code | Finding | Required change before runtime release |
|---|---|---|
| `.github/workflows/codex-poly-bot-ci.yml`, `scripts/deploy-stack.sh` | Main pushes deploy CloudFormation and force backend/frontend deployments; production selects live=true and desired count defaults to 1. | Separate no-order maintenance release; prevent main/rollback from starting the bot. Independently review infrastructure drift and exact change set. |
| `infra/cloudformation.yml` | Backend and frontend share desired count; broad existing execution/task secret scope; task S3 access is bucket-wide read/write; backend SQL URL uses master credentials. Production storage template still specifies 22 GiB, not a measurement of current allocation. | Never use a source template default to size or shrink RDS. Give isolated read components their own roles, DB credentials, network and service counts. No existing trading role, task definition, secret path, or deployment hook. |
| `frontend/app/api/auth/github/callback/route.ts`, `backend/app/services/auth_service.py` | GitHub login string only, not immutable provider subject; session contains username/expiry. | Bind a stable verified GitHub numeric ID plus explicit tenant and role, check current session and revocation on each request; deny unmapped/renamed/reused users and legacy login-only grants. |
| `scripts/private_historical_page.py`, `scripts/private_historical_raw_*.py` | Fixture proves bounded SQL snapshot and independently signed worker, not live issuer/catalog/IPC. | Implement real authority, versioned catalog, isolated transport and resource limits; keep disabled until explicit authorization and acceptance. |

## Gate A — no-order release and least privilege

1. Preserve existing bot service drain. Plan an independent non-trading read
   service/image with only reviewed dashboard/archival routes and no order or
   execution scheduler code. Its failure or rollback must never launch a
   trading revision. A shared ECS task role across sidecars is not isolation.
   Keep separate task definitions, roles, security groups and release workflow.
   No bot runtime credentials, generic secret-prefix grants, broker/venue
   order access, order network egress, arbitrary proxy, or shared profile.
   Validate old/new maintenance definitions, rollback and CI change set under
   an independent no-order boundary. No runtime modification or trading state
   change is part of this design.
2. Use an independently administered non-owner, non-superuser SQL role for
   private page planning. Grant CONNECT on the intended DB, USAGE only on the
   reviewed schema, SELECT only for reviewed typed hot rows, compact metadata
   and immutable manifest registry; no write, schema mutation, role creation,
   replication, broad PUBLIC functions, unrelated ledger tables or arbitrary
   raw payload access. Review actual grants including inherited and PUBLIC
   permissions. Use fixed parameterized statements, TLS verify-full and
   server/role-side read-only defaults, with explicit REPEATABLE READ READ ONLY
   transactions and planner timeouts. Fail closed on denied or stale data.
3. Use a distinct worker task role allowing only exact approved object keys
   and versions (S3 GetObjectVersion with reviewed version conditions), no
   ListBucket, PutObject, DeleteObject, or latest-version fallback. Verify
   policy and bucket denial of wrong key/version, other accounts and all
   writes. Keep Block Public Access, versioning, encryption, owner verification,
   manifest and part checksums. Execution role only pulls pinned worker image,
   delivers sanitized logs and retrieves its own exact key/config references.
   Archive writers and catalog publishers are distinct controlled roles, not
   the page reader or worker. Publish immutable artifacts under unique run
   keys; prevent unauthorized overwrites and removal of pinned versions.
4. Worker has no public HTTP listener. Place a private, mutually authenticated
   bounded transport supervisor in the separate worker security/credential
   boundary; only the dedicated page service can connect. The supervisor
   verifies caller and scope, launches the existing bounded stdio/private FD
   worker, captures signed response without stdout/trace or raw logs, and
   enforces request and concurrency deadlines. No browser-provided paths, keys
   or SQL. Production orchestration must preserve role separation; do not
   mount broad credentials into the planner or run the raw worker under it.

## Gate B — authority and consistent publication

- Map fresh, provider-verified immutable GitHub ID to independently approved
  tenant and historical read capabilities. Bind production environment, purpose,
  exact run/step or bounded explorer page, selected IDs, catalog revision and
  plan digest; omit raw payloads from grants. The request's session and role
  are not a substitute for per-scope authorization. Fail if current identity,
  entitlement, tenant or current approved catalog is unavailable.
- Independent pinned RS256 signing key for grants, separate Ed25519 response
  key; mount secret material only in the component authorized for that key.
  Rotate via explicit key versions with overlap shorter than reviewed token
  lifetime; reject wrong audience, key, purpose, environment, stale revision
  and replay across grants. Enforce <=60 s grants and one-request consumption
  or independently serialized lease/revocation across worker replicas; the
  existing file authority is single-host, not a distributed nonce store.
- Catalog authority reviews typed full partition membership from one SQL
  snapshot, exact immutable S3 version, complete row counts and hashes.
  Publish a new registry revision atomically; readers revalidate current policy
  and revision before/after read, after signature and before response. Grants
  must be revocable immediately; old versions stay available only for explicit
  restore, not unauthorized reads. Do not rely on S3 latest or public viewer
  identity. Fail as unavailable and return no partial records on any drift.
- Use a private opt-in read flag default false, no default connection/provider,
  independent kill switch that disables cold reads without enabling trading.
  Test negative cases including stale ACL, rename/reuse, cross-tenant and
  old/revoked grant, signed-output tampering, missing and duplicate data,
  bounded query denial and supervisor exit. Keep full SQL in place initially;
  rollback disables the read adapter, leaving the original source intact.

## Gate C — measured sizing and consumer inventory (read-only first)

Confirm exact scope and data rights before new production inspection. The
smallest next evidence pass is private in-environment **aggregate-only** access:
read current service/task counts, RDS allocation/free space/growth, instance
class/version/backup configuration and storage drift, VPC and IAM metadata
without retrieving secret values; inventory PostgreSQL database/relation/index
and bloat/dead-row estimates, age/status/venue aggregates and reference counts.
First inspect EXPLAIN and partition bounds; no unconstrained payload or full
table egress, no long table locks, no row mutation, no order access, no full
database clone in this step. Set hard query/time/row bounds, report aggregates
only, stop/clean up if exceeded. Existing narrowly approved samples do not
authorize a new scan.

Inventory and classify every consumer, including current accepted candidate
selection in SharedRepository and StrategyConsensusService, reasoning outputs
(BrainService), strategy votes, persisted pipeline step record_ids and other
embedded references, explorer query/join, dashboard detail, historical replay,
exports, reconciliation and audit. Check external jobs/functions and actual
query telemetry separately; repository grep is not complete production
inventory. Never move accepted, wallet-linked, account, order, fill, position,
balance, financial, audit or decision inputs without separately reviewed
requirements. Retain all recent >=90 days minimum and any required older rows.
Unknown dependency or data right => retain.

For a proposed eligible age/venue/status cohort, measure actual eligible row
count, hot typed heap/index, payload bytes, compact lineage/manifest/index
overhead, Parquet sizes and verified schema/row digest. The prior isolated
sample demonstrates compact storage feasibility, not a production-wide savings
rate. Benchmark actual p50/p95/p99 bounded read latency, peak memory,
concurrency, S3 requests/bytes, cold read failure, SQL lock/timeouts and query
cost in isolated staging; establish thresholds before enabling. Scale catalog
against measured partition cardinality; current <=4,096 manifest, 8 per read,
20,000 complete partition rows and byte limits are deliberate fail-closed
bounds, not permission to raise limits or export arbitrary day batches.
Partition deterministically in reviewed smaller segments if a complete day
exceeds bounds; extend the schema and coverage checks before copy.

## Gate D — staging, retention and replacement database

1. Independently approved staging workload: provision a private isolated
   database/task topology with no live bot credentials, order paths, public
   access, or raw data outside the approved environment. Use synthetic
   fixtures first and only explicitly approved real cohorts thereafter.
   Verify source version reads, signed authority, exact row hashes, counts,
   all retained references, scoped query results/order and latency. Verify
   readers can read only named versions, data cannot leak through logs, and
   authorization/availability killswitches do not start trading.
2. Obtain independent approval for exact copy cohorts, scope, snapshot,
   catalog and source recheck; verify typed immutable copy and reproducible
   restore for every cohort, including source corrections/overlap. Publish
   and shadow reads with source unchanged. Compare exact rows and full
   consumer outputs; verify all historical consumers including replay/audit
   and the fallback policy. Leave all original SQL data until measured
   topology, catalog and recovery gates pass; no automatic expiration.
3. Build a fresh private encrypted replacement RDS PostgreSQL instance only
   after separately approving exact measured footprint and transfer scope.
   Restoring an RDS snapshot preserves at least its original storage
   allocation. For a smaller allocation, use a new instance with compatible
   PostgreSQL version/extensions/locale/roles and a reviewed consistent
   logical export/import or selective validated replication, wholly inside
   approved private AWS. Use a dedicated staging migration identity, not the
   runtime or master application role. Keep the complete original DB and a
   verified retained point-in-time/manual snapshot untouched. Copy all required
   ledger/config/current SQL unchanged; compact only exact verified archived
   cohorts, keep typed lineage. Validate schemas, views, grants, constraints,
   indexes, sequences, row counts, per-table canonical digests, references,
   retained timestamps, and independently tested restoration. Select
   storage using measured restored allocation plus WAL/temp/index build and
   growth headroom, tested free space and desired maintenance margin. If safe
   target is not smaller than current allocation do not migrate for savings.
4. Maintenance cutover requires exact approval for endpoint/credential routing,
   backup retention and rollback. Quiesce and verify all writers, capture
   final source boundary, apply final changes to staging and reverify counts,
   ledger/reference and archive parity. Keep old DB and catalog writable only
   by authorized migration principals as required; isolate everyone else.
   Route **read-only** maintenance service first, feature flag still false
   until validation. No direct order actions or restart of live application.
   Check read-only parity, no new writes on old DB or replacement, metrics and
   independent healthy frontend. Rollback during this read-only window is
   disabling cold reads and restoring prior routing/registry using only
   approved no-order service, not starting prior backend. If the replacement
   subsequently receives writes, reverting endpoints alone is unsafe:
   require a new reviewed reverse replication/reconciliation or fail-forward
   plan preserving all committed writes and ledger entries.
5. Separate approval after sustained validation for exact retention and
   old-instance retirement. Guard old RDS with deletion protection, explicit
   snapshot retention and rollback window. Confirm recoverability and no
   active connections/consumers; no destructive SQL prune of the original
   while needed for rollback. Retire old allocation only when independently
   accepted and verified, keeping explicitly required backups. No drop,
   deletion, VACUUM FULL, retention expiration or IAM/network change under
   this design. Monitor old/new allocated storage, data egress, S3 storage,
   requests, backups and overlap costs. Quote net savings only from verified
   provisioned-size reductions and actual regional/account pricing; smaller
   table size alone is not reduced billing.

## Release checklist

- [ ] Approved immutable identity/tenant, publisher, supervisor and SQL/worker
      roles implemented; nondeploying integration tests pass.
- [ ] Reconciled current source and production drift; deployment/rollback
      cannot start order-capable tasks.
- [ ] Specific bounded production aggregate read approved and measured;
      reviewed consumer inventory/data-rights and disk sizing evidence.
- [ ] Separate staging/copy scope approved, full restore and shadow parity
      verified, performance and resource budgets met.
- [ ] Exact replacement size, backup and rollback evidence independently
      approved; read-only cutover verified.
- [ ] Separate decision on old-instance retirement and data retention; no
      automatic delete or trading resumption.

No check mark is inferred from a passing synthetic test or a copy manifest.
