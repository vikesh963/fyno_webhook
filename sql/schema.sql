-- Fyno delivery reports (DLR). One row per distinct callback.
-- dedup_key = md5 of the raw request body, so a callback that Fyno retries is stored once.
CREATE TABLE IF NOT EXISTS fyno_delivery_report (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dedup_key        uuid        NOT NULL,
    received_at      timestamptz NOT NULL,
    msg_id           text,
    status           text,
    custom_id        text,
    recipient        text,
    provider_name    text,
    message          text,
    request_time     text,   -- Fyno {{senttime}}, stored as sent
    delivery_time    text,   -- Fyno {{dlrtime}}, stored as sent
    account_name     text,
    reference_msg_id text,
    order_id         text,
    category         text,
    channel          text,
    payload          jsonb       NOT NULL,  -- full original body, nothing is lost
    inserted_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_fyno_dlr_dedup     ON fyno_delivery_report (dedup_key);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_msg_id    ON fyno_delivery_report (msg_id);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_order_id  ON fyno_delivery_report (order_id);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_custom_id ON fyno_delivery_report (custom_id);
CREATE INDEX        IF NOT EXISTS brin_fyno_dlr_received ON fyno_delivery_report USING brin (received_at);

-- Per-minute rollup, updated in the same transaction as each batch insert (only for rows
-- actually inserted, so retries and replays never double count). The dashboard and the
-- daily report read this table, never the big one.
-- lag = inserted_at - received_at (time a report waited in memory before it was saved).
CREATE TABLE IF NOT EXISTS fyno_minute_stats (
    minute        timestamptz NOT NULL,
    status        text        NOT NULL,
    channel       text        NOT NULL,
    provider_name text        NOT NULL,
    cnt           bigint      NOT NULL,
    lag_ms_sum    double precision NOT NULL,
    lag_ms_max    double precision NOT NULL,
    PRIMARY KEY (minute, status, channel, provider_name)
);

-- One row per API worker process, refreshed every few seconds (live panel).
CREATE TABLE IF NOT EXISTS fyno_worker_stats (
    host        text        NOT NULL,
    pid         int         NOT NULL,
    started_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL,
    requests    bigint      NOT NULL,
    rejected    bigint      NOT NULL,
    bad_payload bigint      NOT NULL,
    written     bigint      NOT NULL,
    spooled     bigint      NOT NULL,
    pending     int         NOT NULL,
    spool_files int         NOT NULL,
    PRIMARY KEY (host, pid)
);

-- Burst tests started from the Test console (TEST_MODE=1 only). Test callbacks carry
-- account_name = 'TEST-<id>' so they can be counted and told apart from live data.
CREATE TABLE IF NOT EXISTS fyno_test_run (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    status       text        NOT NULL DEFAULT 'running',  -- running, verifying, passed, failed
    requested    int         NOT NULL,
    concurrency  int         NOT NULL,
    sent         int         NOT NULL DEFAULT 0,
    ok           int         NOT NULL DEFAULT 0,
    errors       int         NOT NULL DEFAULT 0,
    saved        int,
    duration_s   double precision,
    req_per_s    double precision,
    p50_ms       double precision,
    p95_ms       double precision,
    p99_ms       double precision,
    max_ms       double precision,
    codes        jsonb,
    note         text
);

-- Dashboard users. Passwords are scrypt hashes, never stored in clear.
-- session_version is bumped on password change / logout-everywhere to invalidate sessions.
CREATE TABLE IF NOT EXISTS app_user (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username        text        NOT NULL UNIQUE,      -- stored lower case
    password_hash   text        NOT NULL,
    role            text        NOT NULL CHECK (role IN ('admin', 'viewer')),
    active          boolean     NOT NULL DEFAULT true,
    session_version int         NOT NULL DEFAULT 1,
    failed_attempts int         NOT NULL DEFAULT 0,
    locked_until    timestamptz,
    last_login_at   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- OAuth clients (client_credentials grant on POST /token), e.g. Fyno. Secrets are hashed.
CREATE TABLE IF NOT EXISTS api_client (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id     text        NOT NULL UNIQUE,
    secret_hash   text        NOT NULL,
    name          text        NOT NULL,
    active        boolean     NOT NULL DEFAULT true,
    last_token_at timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- API tokens created by an admin on the "API tokens" page. The token itself is a signed JWT
-- (typ=apikey, tid=id) shown once and never stored; this table only tracks it so it can be
-- listed, revoked (checked by every worker within 30 s) and expired.
CREATE TABLE IF NOT EXISTS api_token (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         text        NOT NULL,
    scopes       text[]      NOT NULL,          -- webhook, read
    hint         text        NOT NULL,          -- last characters, to recognise a token
    created_by   text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    revoked_by   text,
    last_used_at timestamptz
);

-- Login and token audit trail (no passwords or tokens are ever written here).
CREATE TABLE IF NOT EXISTS auth_event (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    event      text        NOT NULL,   -- login_ok, login_failed, locked, logout, token_issued, token_denied
    principal  text,
    ip         text,
    detail     text
);
CREATE INDEX IF NOT EXISTS brin_auth_event_at ON auth_event USING brin (at);

-- Latest status per message (handy for lookups).
CREATE OR REPLACE VIEW fyno_latest_status AS
SELECT DISTINCT ON (msg_id) *
FROM fyno_delivery_report
WHERE msg_id IS NOT NULL
ORDER BY msg_id, received_at DESC, id DESC;
