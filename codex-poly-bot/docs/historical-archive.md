# Historical data archive (copy-only pilot)

## Goal and boundaries

Keep operational state in PostgreSQL and move eligible, cold analytical observations to compressed Parquet in the existing private S3 snapshot bucket. A safe transition has independent copy, verification, consumer migration, and retention stages. This pilot implements inventory and the first copy/verification stage only. It changes neither the service nor any database or infrastructure configuration. There is no schedule, application startup hook, delete, VACUUM, order, or trading action.

The initial allowlist is `shared.stock_bars`: an individual market observation, not an account, order, position, decision or balance. All 16 reviewed columns are preserved; the raw market-data JSONB is represented by exact PostgreSQL JSONB text, prices and VWAP as decimal(18,8), volume as decimal(24,8), and timestamps as UTC microseconds. A changed schema, unexpected market source/shape, or suspected sensitive content fails closed. This is not permission to redistribute licensed market data.

Potential high-growth relations worth measuring (not a measured size ranking): stock bars; repeated dashboard market pulls, scanner candidates and raw gamma/chain data; pipeline and tick summaries; reasoning outputs and AI usage; repeated broker and venue snapshots. Do not archive those other classes until their data-use, account sensitivity, retention, and consumer dependencies have been reviewed. Keep authoritative orders/fills, positions, balances, financial and reconciliation history, audit, configuration and checkpoint state in PostgreSQL. Historical bars are still consumed directly from the database by the scanner; they cannot be pruned solely because an S3 copy exists.

The inventory query reports heap, table (including TOAST), indexes, TOAST, total disk bytes, estimated live/dead rows and vacuum statistics for shared, openai and claude relations. TOAST is already included in table and total bytes; don't add it again. Relation estimates are not exact counts and are not all RDS allocation (WAL, temp files, catalog and other databases also consume storage). A real production ranking requires an approved read-only connection from an existing authorized VPC access path; it has not been obtained in this pilot.

## Reproducible local verification (no network calls from the tool)

From `codex-poly-bot`:

```sh
python3 -m venv /tmp/niles-archive-venv
. /tmp/niles-archive-venv/bin/activate
python -m pip install -r scripts/requirements-historical-archive.txt
python scripts/archive-history.py plan
python scripts/archive-history.py demo --output-dir /tmp/niles-archive-demo
```

The demo writes only synthetic local market records. The isolated archive dependencies are not added to the running application's image. Run regression tests in this environment with pytest.

## Operational usage (requires separate approval and authorization)

Use a least-privilege dedicated database role and an existing authorized VPC connection with verified PostgreSQL TLS (`sslmode=verify-full`, trusted RDS CA). Inject the dedicated DSN into `NILES_ARCHIVE_DATABASE_URL` using approved secret management; do not print it or reuse the application writer credential. The tool additionally enforces a read-only repeatable-read session, query and idle timeouts, and UTC. Inventory reads only aggregate catalog metadata:

```sh
python scripts/archive-history.py inventory
```

After confirming storage ranking, source data classification/vendor licence, target bucket, exact date, read-only role and S3 permissions, the operator can explicitly copy one complete historical UTC day (at least 90 days old):

```sh
# Illustrative invocation; replace with verified environment, owner and date.
python scripts/archive-history.py archive-day \
  --environment production --date YYYY-MM-DD \
  --bucket codex-poly-bot-production-snapshots-ACCOUNT_ID \
  --expected-owner ACCOUNT_ID --confirm-archive
```

Begin with a small development partition and verify a production pilot separately. Bound each run to one UTC day, at most 1,000,000 rows, 1,000 rows per batch, and 32 KiB per raw payload. Do not increase limits implicitly or launch a catch-up batch without checking I/O and snapshot duration. The tool scans and sorts within a read-only snapshot, so a workload impact is possible even without database writes. Concurrent backfills/updates can occur after the snapshot, hence always compare before later retention decisions.

The current production snapshot bucket is versioned, blocks all public access, defaults to SSE-S3 (AES256), and has lifecycle expiration for `raw/` and `normalized/`. A separate `historical-archive/v1/` namespace is not covered by those rules. The command checks all of these properties and expected bucket owner before any upload; it fails if retention rules overlap. No lifecycle changes are made. Review long-term archive retention separately; the new prefix has no configured expiration. If needed, use an approved dedicated role limited to bucket metadata and archive-prefix PutObject/GetObjectVersion, explicitly deny object/version deletion, and audit access; do not grant public access or broad bucket privileges. Versioning is not Object Lock.

## Verification and reading

The source count is obtained in the same snapshot as the ordered source rows. Each Zstandard-compressed Parquet part is typed, reread and compared to its original logical row digest; upload uses an exclusive create, requested SHA-256 checksum and explicit encryption. An exact-version S3 GET verifies size, encryption, version and checksum, compares bytes, and re-decodes Parquet with the same schema/count/digest. The exporter rejects duplicate or out-of-order IDs. Only after all part counts match the source snapshot total does it publish a versioned manifest, itself returned and compared by exact-version GET. The manifest records format/schema, dataset/date/environment/run, total rows, logical SHA-256, and each part's exact object key, version ID, byte count, row count, byte SHA-256 and logical SHA-256. CLI output also contains the exact manifest key/version/hash.

Data and manifests are separate:

- `historical-archive/v1/data/environment=<env>/table=stock_bars/dt=<UTC date>/run=<unique id>/part-...parquet`
- `historical-archive/v1/manifests/environment=<env>/table=stock_bars/dt=<UTC date>/run=<unique id>/manifest.json`

Only independently verified, explicitly selected manifests should be used to build an analytics catalog (Athena/Arrow). Exact manifest versions and checksums should be recorded in an access-controlled durable inventory. Verify the versioned objects against the manifest before use, including reconstituting rows in part order and comparing canonical SHA-256; restore tests must confirm exact typed rows. For an Athena external partition, use the selected committed run's exact data location, not the partition parent or the entire archive root, and validate that current versions still match the recorded versions. Retries create unique run IDs; selecting all runs for a date duplicates records. Incomplete runs may leave unreferenced data objects; never query them or auto-delete them. Review any cleanup separately. A verified manifest establishes copy completeness at its snapshot boundary, not authority to purge source records.

## Later stages (not implemented)

1. Obtain actual table and index sizes and growth, identify eligible historical partitions and dependencies, size the hot window using observed caller requirements.
2. Copy and independently validate approved historical partitions. Exercise restoration, compare exact PostgreSQL and archived values, and preserve manifest pointers.
3. Change analytical consumers to read cold S3 data while operational services retain required history; verify result parity and performance. The existing scanner's direct database stock-bar access must be accounted for.
4. Only with explicit retention approval and tested recovery, design bounded database pruning and measure freed reusable pages. PostgreSQL's ordinary VACUUM does not reduce allocated RDS storage; a smaller database would require a separate migration. Archive copies alone do not free database space.

## Scanner candidates: restricted copy-only follow-up

If the measured storage ranking identifies `shared.scanner_candidates` as the dominant relation, use `scripts/archive-scanner-candidates.py` for one bounded, complete historical UTC day of **rejected Polymarket US market observations without target-wallet overlap**. This is a separate dataset and is not an archive of all scanner candidates. It excludes accepted candidates, Alpaca market data (its retention/redistribution licence must be reviewed), wallet-associated records, and other venues. The operator must verify source entitlement and that the bucket is the same private account.

From an approved isolated read-only PostgreSQL connection, an operator creates a uniquely named temporary schema `poly_archive_<10 lowercase hex digits>` and a security-barrier view `scanner_candidates` with the exact table columns and filters `environment = 'production'`, `venue = 'polymarket_us'`, `status = 'rejected'`, the selected complete UTC day at least 90 days old, and no target-wallet overlap. Grant only usage on that schema and select on the view to the temporary reader. Do not grant table-wide raw payload access; revoke and drop the temporary view and reader after the run. This is administrative setup, not a source-row mutation.

The exporter validates the exact typed view schema, full column order, every row and exact JSONB text. Payload keys are restricted to the reviewed flattened public market schema and `targetWallets` must be empty. A changed source shape fails closed. It uses an exact same-snapshot window count and ordered read-only cursor, caps the partition at 20,000 rows and each JSON field at 32 KiB, and verifies typed Zstd Parquet read-back, S3 checksum/version and manifest count/digests. A 300-second per-statement bound and 500-row batches limit the maintenance workload; the date predicate is not indexed, so perform this only in a measured maintenance window, never launch automatic catch-up.

```sh
python scripts/archive-scanner-candidates.py --source-view poly_archive_0123456789.scanner_candidates --date YYYY-MM-DD --bucket codex-poly-bot-production-snapshots-ACCOUNT_ID --expected-owner ACCOUNT_ID --confirm-archive
```

The manifest's scope and path distinguish this wallet-free rejected subset. No source records are deleted or modified. Before designing retention, inspect downstream joins (including `reasoning_outputs.scanner_candidate_id`, strategy outputs and historical reporting), verify complete archival of all eligible partitions, and move historical consumers to the private archive. Do not alter trading or decision behavior. Postgres table size may include bloat; shrinking physical allocated RDS capacity is a distinct migration.

## Next-stage reader and retention design (source-only, not enabled)

The first migration should retain PostgreSQL as the authoritative hot store. Keep at least the most recent 90 days **and** any older records referenced by reasoning, strategy, active/replayable pipeline, or financial audit state. The existing 90-day export threshold is not proof that 90 days is a sufficient operational retention period; measure actual history consumers and any recovery/checkpoint lookback before choosing a cutoff.

### Consumer inventory

| Existing source | Proposed boundary |
| --- | --- |
| `SharedRepository.scanner_candidates` in `backend/app/db/repositories.py` and `StrategyConsensusService._accepted_candidates` | Keep operational accepted candidates entirely in PostgreSQL; no archive reads in decision/execution path. |
| `runtime_status_service._pipeline_step_records` and `_activity_record_scope` | Read-only historical detail by exact candidate ID; keep result/source labels and safe projection, fall back only to a verified historical index for explicitly archived IDs. Missing archive is incomplete, not a silent empty success. |
| `runtime_status_service.DATA_EXPLORER_DATASETS`, `_data_explorer_rows`, `_explorer_rows_for_query`, `query_data` | Separate bounded historical reporting adapter; the current SQL-like explorer scans a bounded recent in-memory sample before filtering and joining. Preserve its current semantics, introduce an explicit historical time-window/reporting surface with bounded query times/cost, predicates, provenance and completeness. Do not route arbitrary SQL, unapproved datasets or runtime decision queries to Athena. |
| `reasoning_outputs.scanner_candidate_id`, `strategy_votes.scanner_candidate_id` | String references rather than enforced FK; a retention check must explicitly anti-join these rows plus pipeline detail IDs, embedded source references and replay/history links. Do not assume rejected status proves unreferenced. Keep referenced records in PostgreSQL until safe parity and audit requirements established. |
| `scanner_runs`, scanner rejection breakdown persisted on `pipeline_steps` | Preserve counts and aggregate run-level reporting; check exact historical detail against archive. |

### Committed run selection and restoration exercise

Use a private, independently controlled catalog of **one reviewed manifest pointer per complete day**, including key, exact version and SHA-256. No bucket-wide glob and no implicit latest run. Only catalog after versioned readback, schema, typed rows and ordered logical digest match. Keep rejected public observation scope explicit: other venues, accepted candidates, wallet-associated content, input/output prompts, account/order/financial/credential data never enter this reader. A narrow read-only adapter should grant only exact authorized archive prefix/version access; verify S3 owner, encryption, version ID, content length and checksum, with bounded reads and no write/delete rights. Athena scans current object versions, not arbitrary S3 version IDs; use a reviewed run-specific immutable location with an independently checked current-version inventory, no overwrite permission for readers, and bounded workgroup. Alternatively consume exact-version bytes by the verified Arrow adapter. Never expose direct bucket access or object paths to unrelated clients. Store aggregate reports only; no automatic external publication.

`scripts/verify-scanner-archive.py` is an **offline-only** first exercise. It requires the independently pinned manifest and exact version file copies, checks manifest scope/schema/path, part paths and ordering, version/byte hashes, full Parquet schemas/counts/compression and canonical row digests, rejects conflicting duplicate IDs and repeated day selections, and can compare exact hot/cold copies before a later report. Its CLI accepts a synthetic LocalDemoStore fixture whose file hashes are local versions; it does not connect to production S3 or a database. It reconstructs typed rows in memory, not a SQL restore. A real version-aware adapter, authorization, staging restore and downstream consumer parity must precede retention. Synthetic tests: `python -m unittest discover -s scripts/tests -p test_verify_scanner_archive.py -v`.

For the migration gates:

1. Review candidate age/venue counts and dependency edges via metadata-only, bounded read-only SQL. Resolve account-specific provider rights (including private archival/non-display use, retention duration, derived fields and access policy). [Alpaca's market-data disclosures](https://alpaca.markets/disclosures/market-data) and [customer agreement](https://files.alpaca.markets/disclosures/library/AcctAppMarginAndCustAgmt.pdf) do not establish the particular account's archive entitlement. Exclude all Alpaca data until the applicable subscriber/feed terms and required consent are confirmed; do not assume public API availability grants archival/redistribution rights.
2. Independently verify the existing approved copied partition, then demonstrate report parity on synthetic and separately authorized staging data: identical result keys, decimals/JSON/timestamps, tie-break ordering and limiting, required joins and ID lookups, no double-counting during overlap, and explicit unavailable/incomplete states. Test corrupted/missing/changed versions, multiple attempts for one day and conflicts. Keep authoritative SQL rows if any mismatch.
3. Only after granular copy and consumer migration approvals, copy complete eligible historical days in bounded maintenance windows. Measure scan/sort workload, bytes and time. Track a verified pointer per day and support exact restore into a separate staging table; compare count, row digest and references. Reconcile post-copy corrections, collisions and holds with a fresh source snapshot immediately before any source removal. No automatic schedule/prune in this PR.
4. A separate explicit retention decision should specify exact verified days, retained dependency IDs, rollback/restoration evidence and deletion scope. Never equate archived rows with safe removal. Ordinary VACUUM frees reusable pages, not provisioned RDS storage; reducing allocation requires a separate smaller-instance migration with restore/checksum, application isolation, approved cutover and rollback. No policy expiry until reviewed.

### Maintenance release separation

Archival and model-compatibility PRs must stay draft/source-only until a release with an independently enforced no-order boundary is reviewed. Current production push workflow automatically deploys the application; a live-mode flag, stopped worker, or a new task definition alone is insufficient because an existing revision may be restored by rollback. Design an independently managed maintenance boundary outside the ordinary application deployment stack: keep existing service drained; restrict task and execution identities to an exact least-privilege non-trading set and ensure old/new service revisions cannot acquire broker/venue order credentials. Prefer an isolated non-order maintenance service/image with explicit deny of order-capable credentials/access and no order submitter; test that rollback cannot remove the restriction, using synthetic credentials and offline tests only. Verify deployment/rollback reverts to no-order state, no alternate task revision/role or cached credential retained, and no automatic restart, direct submission, cancellation or trading resumption path. Do not deploy or change live IAM/API networking/credentials under this proposal; these require separately audited production configuration, exact access verification and scoped approval. No broker smoke test or real order action.

### Reviewed catalog and Activity archive page (source-only)

`scripts/historical_catalog_publisher.py` consumes two independently trusted, bounded, private metadata exports, never a browser request:

- `pipelines`: per completed production pipeline run, the exact `pipeline_run_detail` projection of run ID, environment, completion timestamp, its scanner step ID/key/ordered `recordIds`, and corresponding record group's `stepKey`, `recordIds`, `recordCount`. The trusted reviewer adds the ordered `reviewed_rejected_ids` and explicitly approved subject/role grants. The publisher requires the reviewed IDs equal the full intersection of the persisted scanner links with the independently verified archive membership. It refuses incomplete, duplicated, recent, cross-environment or mismatched records. The remaining scanner run IDs and hot observations are not labeled archived.
- `inventory`: independently verified UTC day -> `{pointer: {key, version_id, sha256}, verified_record_ids: [...]}`, produced from exact version/typed/ordered archive verification. The source exporter must verify completeness and entitlement; a JSON file alone is not proof. This deliberately bounded first publisher refuses a group/day exceeding the existing reader's limits. Use the small reviewed pilot, not an unrestricted bulk export.

The publisher prepares a **new** private directory containing `reader-catalog.json`, `frontend-index.json`, `retention-plan.json`. No network connection, source mutations, or active catalog replacement. The index contains only reviewed group label, run ID, timestamp, count, group revision and per-group subject ACL. The reader still validates its own independently mounted catalog and exact object versions, and rechecks the signed token, scope and revision after reading. Do not commit generated files, IDs, issuer keys or archive pointers. Transfer privately under approved change control; publish both versioned files and revoke stale access together. A mismatched revision fails closed.

The Activity dashboard has a separate disabled-by-default archived scanner history page. Its existence does not replace raw pipeline detail, scenario/replay, reasoning, explorer or operational queries. With a separately approved deployment, set `HISTORICAL_ARCHIVE_DISPLAY_ENABLED=true` and mount the private index read-only. The trusted identity mapping must be reviewed to ensure the authenticated GitHub login uniquely and durably matches the granted subject (the present dashboard session uses a login, not an immutable provider ID; account rename/reuse and grant revocation require a separate authority decision). Use a dedicated RS256 archive-only issuer key and audience, never the existing backend token or trading credentials, mount the key at `HISTORICAL_ARCHIVE_SIGNING_KEY_FILE`, set `HISTORICAL_ARCHIVE_ISSUER`, `HISTORICAL_ARCHIVE_AUDIENCE`, `HISTORICAL_ARCHIVE_INDEX_FILE`, and fixed private TLS `HISTORICAL_ARCHIVE_READER_ORIGIN`. No value is a browser variable. Do not provision these until the identity authority, network/TLS boundary, key rotation, revocation, group publication and deployment scope are reviewed; production configuration is unchanged. The frontend checks session and group membership before signing, sends only an exact catalog-selected group/revision path, refuses redirects, bounds transport and response, rechecks ACL/revision, and displays only the five-field verified minimum projection. Complete means the reviewed archive group, not the full run; partial means only the display cap; unavailable has no rows. No order or general proxy capability is added.

Retention remains **retain all**: copied-but-unverified observations are not eligible; verified observations linked by pipeline details remain in SQL because the new page does not replace raw consumers; other verified observations require exhaustive dependency checks (including embedded JSON, raw explorer, strategy/reasoning/audit, provider terms, and fresh snapshot parity). The generated plan reports verified counts, linked counts, unknown dependency counts and zero eligible rows. No delete command exists. Real archive read parity alone is not authorization to prune, nor does it reduce allocated RDS capacity.
