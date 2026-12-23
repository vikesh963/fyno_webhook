-- Fyno delivery reports (DLR). One row per distinct callback.
-- dedup_key = md5 of the raw request body, so a callback that Fyno retries is stored once.
-- Columns follow the Fyno payload field names, except:
--   to -> recipient, provider -> provider_name, final_status -> status
-- (status, channel and provider_name feed the per-minute rollup and the dashboard).
-- The *_ts fields and request_ts are stored exactly as Fyno sends them (text).
CREATE TABLE IF NOT EXISTS fyno_delivery_report (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dedup_key             uuid        NOT NULL,
    received_at           timestamptz NOT NULL,
    msg_id                text,
    custom_id             text,
    request_ts            text,
    distinct_id           text,
    recipient             text,          -- "to"
    channel               text,
    notification_event    text,
    template              text,
    provider_name         text,          -- "provider"
    provider_template_id  text,
    integration           text,
    routing               text,
    campaign_name         text,
    credits_used          numeric,
    submission_status     text,
    response_msg          text,
    status                text,          -- "final_status"
    delivery_statuses     text,
    whatsapp_replies      text,
    delivered_ts          text,
    answered_read_open_ts text,
    clicked_keypress_ts   text,
    deleted_ts            text,
    undelivered_ts        text,
    noanswer_ts           text,
    denied_ts             text,
    -- Fyno's per-event DLR format; its status/destination/event_name/integration_name/
    -- message/senttime fill status/recipient/notification_event/integration/response_msg/request_ts
    request_id            text,
    provider_msg_id       text,
    dlrtime               text,
    msg_content           text,
    custom1               text,
    custom2               text,
    custom3               text,
    version               text,
    payload              jsonb       NOT NULL,  -- full original body, nothing is lost
    inserted_at           timestamptz NOT NULL DEFAULT now()
);

-- Upgrade a table created for the earlier payload: add the new columns (old columns and
-- old rows are kept as they are; new callbacks leave them empty).
ALTER TABLE fyno_delivery_report
    ADD COLUMN IF NOT EXISTS request_ts            text,
    ADD COLUMN IF NOT EXISTS distinct_id           text,
    ADD COLUMN IF NOT EXISTS notification_event    text,
    ADD COLUMN IF NOT EXISTS template              text,
    ADD COLUMN IF NOT EXISTS provider_template_id  text,
    ADD COLUMN IF NOT EXISTS integration           text,
    ADD COLUMN IF NOT EXISTS routing               text,
    ADD COLUMN IF NOT EXISTS campaign_name         text,
    ADD COLUMN IF NOT EXISTS credits_used          numeric,
    ADD COLUMN IF NOT EXISTS submission_status     text,
    ADD COLUMN IF NOT EXISTS response_msg          text,
    ADD COLUMN IF NOT EXISTS delivery_statuses     text,
    ADD COLUMN IF NOT EXISTS whatsapp_replies      text,
    ADD COLUMN IF NOT EXISTS delivered_ts          text,
    ADD COLUMN IF NOT EXISTS answered_read_open_ts text,
    ADD COLUMN IF NOT EXISTS clicked_keypress_ts   text,
    ADD COLUMN IF NOT EXISTS deleted_ts            text,
    ADD COLUMN IF NOT EXISTS undelivered_ts        text,
    ADD COLUMN IF NOT EXISTS noanswer_ts           text,
    ADD COLUMN IF NOT EXISTS denied_ts             text,
    ADD COLUMN IF NOT EXISTS request_id            text,
    ADD COLUMN IF NOT EXISTS provider_msg_id       text,
    ADD COLUMN IF NOT EXISTS dlrtime               text,
    ADD COLUMN IF NOT EXISTS msg_content           text,
    ADD COLUMN IF NOT EXISTS custom1               text,
    ADD COLUMN IF NOT EXISTS custom2               text,
    ADD COLUMN IF NOT EXISTS custom3               text,
    ADD COLUMN IF NOT EXISTS version               text;

CREATE UNIQUE INDEX IF NOT EXISTS ux_fyno_dlr_dedup       ON fyno_delivery_report (dedup_key);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_msg_id      ON fyno_delivery_report (msg_id);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_custom_id   ON fyno_delivery_report (custom_id);
CREATE INDEX        IF NOT EXISTS ix_fyno_dlr_distinct_id ON fyno_delivery_report (distinct_id);
CREATE INDEX        IF NOT EXISTS brin_fyno_dlr_received  ON fyno_delivery_report USING brin (received_at);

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
-- campaign_name = 'TEST-<id>' so they can be counted and told apart from live data.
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

-- Latest status per message (handy for lookups). Dropped and re-created so it picks up
-- columns added above.
DROP VIEW IF EXISTS fyno_latest_status;
CREATE VIEW fyno_latest_status AS
SELECT DISTINCT ON (msg_id) *
FROM fyno_delivery_report
WHERE msg_id IS NOT NULL
ORDER BY msg_id, received_at DESC, id DESC;
