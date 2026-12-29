-- Additive, independent archive catalog. No operational schema or deletion.
-- Apply only to a reviewed isolated staging database until all cutover gates pass.
CREATE SCHEMA scanner_history_archive;
CREATE TABLE scanner_history_archive.manifests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    archive_day date NOT NULL UNIQUE,
    object_key text NOT NULL,
    object_version text NOT NULL CHECK (object_version <> '' AND object_version <> 'null'),
    manifest_sha256 bytea NOT NULL UNIQUE CHECK (octet_length(manifest_sha256) = 32),
    logical_rows_sha256 bytea NOT NULL CHECK (octet_length(logical_rows_sha256) = 32),
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 20000)
);
CREATE TABLE scanner_history_archive.scanner_candidates (
    id varchar PRIMARY KEY,
    scanner_run_id varchar NOT NULL,
    environment varchar NOT NULL CHECK (environment = 'production'),
    venue varchar NOT NULL CHECK (venue = 'polymarket_us'),
    instrument_id varchar NOT NULL,
    display_name varchar NOT NULL,
    symbol varchar,
    market_id varchar,
    outcome_id varchar,
    status varchar NOT NULL CHECK (status = 'rejected'),
    refusal_reason varchar,
    strategy_names jsonb NOT NULL CHECK (strategy_names = '[]'::jsonb),
    price numeric(18,8),
    liquidity numeric(18,8),
    spread numeric(18,8),
    hours_to_resolution numeric(18,8),
    metrics jsonb NOT NULL CHECK (
        jsonb_typeof(metrics) = 'object'
        AND coalesce(metrics->'targetWallets', '[]'::jsonb) = '[]'::jsonb
        AND coalesce(metrics->'targetWalletOverlap', '0'::jsonb) = '0'::jsonb
    ),
    created_at timestamptz NOT NULL,
    manifest_id bigint NOT NULL REFERENCES scanner_history_archive.manifests(id),
    full_row_sha256 bytea NOT NULL CHECK (octet_length(full_row_sha256) = 32)
);
CREATE INDEX scanner_history_candidates_environment_venue_status
    ON scanner_history_archive.scanner_candidates(environment, venue, status);
