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
