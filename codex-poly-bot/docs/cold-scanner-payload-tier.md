# Cold scanner payload tier (copy and exact restoration)

This is an additive, independent storage tier. It stages a compact relational
record with the original candidate ID, scanner run ID, all existing typed
fields, strategy names, metrics and timestamps. The large JSON source
payload remains in the complete version-pinned Parquet archive. A manifest
catalog shares a single immutable manifest pointer per day; each row links
to its manifest and stores the SHA-256 of the canonical full row. The
existing operational schema and API are untouched.

## Copy, verification, and rollback boundary

- scripts/cold-scanner-tier-schema.sql defines the isolated catalog and
  compact source shape (18 original columns plus manifest ID and full-row
  digest). It has no source-table alteration or deletion.
- scripts/cold_scanner_tier.py prepares a compact batch only after an
  independently pinned manifest, all parts, trusted exact record IDs, and
  exact hot/cold overlap have been verified. It reconstructs the original
  typed record only after rechecking the manifest/parts and **every**
  retained field and canonical row digest. Any conflict, omitted row,
  wrong scope, missing archive or corrupt part fails the whole request.
- The staged SQL is one additive transaction in the separate catalog,
  bounded to 100 rows per statement with a final exact count assertion.
  A conflicting existing row or manifest fails, not silently replaced.
  Generated statements contain no source payload. The rehearsal encodes
  data as hex to avoid injection; a deployment service must use bound
  parameters and least-privilege roles. Do not publish generated data,
  identifiers, manifest pointers, or issuer keys.
- The real archive reader and current history viewer remain intentionally
  narrow; full reconstructed records are for independently authorized
  internal restoration only. Do not expose them through the existing
  projection or general explorer. Production identity, group ACL,
  immutable issuer, synchronized catalog, bounded exact-read service,
  retention and provider entitlement controls must precede activation.

## PostgreSQL 18 rehearsal

The reproducible scripts/tests/check_cold_tier_postgres.py initializes a
fresh disposable standalone PostgreSQL 18 cluster, with no network
listener or operational connection. It uses generated, non-sensitive
fixtures. The complete archived JSON is produced from actual PostgreSQL
JSONB text; the compact SQL data is independently read back, the
original records reconstructed from the verified archive, restored into
a separate SQL table, and compared with typed EXCEPT ALL and retained
field comparisons. A duplicate insert is forced to fail and rollback.
Both full and compact primary-key query plans retain index lookups.

A local PostgreSQL 18.7 run measured the following **synthetic scenarios**,
2,000 rows each. The compact totals include the manifest table and indexes;
the source totals include heap, indexes and TOAST.

| Average source JSONB bytes | Full allocated bytes/row | Compact bytes/row | Reduction |
|---:|---:|---:|---:|
| 109 | 475.1 | 442.4 | 6.9% |
| 584 | 1,015.8 | 442.4 | 56.5% |
| 1,912 | 2,441.2 | 442.4 | 81.9% |

All 6,000 exact typed restorations matched (zero missing, changed, or
retained-field mismatches). These are sensitivity cases, **not a
production reclamation forecast** or a throughput/latency guarantee.
PostgreSQL can compress or store JSON inline; small external TOAST does
not establish small inline storage. The bytes avoided depend on payload
size, actual data eligibility, page fill, indexes, bloat and manifest
amortization.

## Production cutover requirements

The current application still uses raw SQL for pipeline history, scenario
reports and explorer. Do not null source JSON, prune source rows or change
operational queries because the compact copy exists. The next migration
must verify historical read parity with complete ordered ID sets,
including raw details, scenario report fields, nested explorer projections,
joins, limits, unavailable states, audit and provider retention rules.
Only explicitly reviewed old wallet-free rejected observations are eligible;
accepted/current or unknown dependencies remain intact.

A production copy may be introduced with the original rows intact only
after the dedicated deployment/rollback boundary, authorization and
version-pinned catalog are reviewed. Confirm restoration of exact typed
values on an independently isolated SQL clone, measure table/index/TOAST
bytes and query performance, and use the same checks on a separate
reviewed retention scope before any source removal. Do not deploy the
ordinary order-capable backend to perform this process. A failed
verification or interrupted transfer leaves source records untouched.

Avoid conflating prevention of future growth, reusable database headroom,
and lower allocated-storage charges. Ordinary VACUUM generally makes
space reusable; it does not reduce RDS allocated storage. Physical table
rewrites require extra disk and an exclusive lock. RDS allocation cannot
be reduced on the existing instance, so a smaller replacement database
requires its own measured sizing, backup, migration and rollback review.
