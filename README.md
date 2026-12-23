# Fyno delivery-report webhook

Receives Fyno delivery reports at `POST /api/FynoWebhook`, stores them in PostgreSQL, and
shows performance and a daily report at `/dashboard`.

Payload fields (each gets its own column; the whole body is also kept in `payload`):
`msg_id, custom_id, request_ts, distinct_id, to, channel, notification_event, template, provider,
provider_template_id, integration, routing, campaign_name, credits_used, submission_status,
response_msg, final_status, delivery_statuses, whatsapp_replies, delivered_ts,
answered_read_open_ts, clicked_keypress_ts, deleted_ts, undelivered_ts, noanswer_ts, denied_ts`.
The dashboard counts by `final_status`, `channel` and `provider`. Empty strings are stored as
NULL; `credits_used` is a number (left empty if it isn't one). Unknown extra fields are kept in
`payload`, so a field Fyno adds later is never lost.

Fyno's per-event DLR format is read too: `status` → final_status, `destination` → to,
`event_name` → notification_event, `integration_name` → integration, `message` → response_msg,
`senttime` → request_ts, plus own columns `request_id, provider_msg_id, dlrtime, msg_content,
custom1, custom2, custom3, version`. Rows stored before a field was mapped can be filled from
their payload with `python -m app.manage backfill` (only fills empty columns; safe to re-run).

## How it stays fast under a 1 lakh burst

```
Fyno â”€â”€â–º nginx â”€â”€â–º N uvicorn workers â”€â”€â–º in-memory buffer â”€â”€â–º COPY batch â”€â”€â–º PostgreSQL
                    (parse JSON, answer 200,                    every 500 ms or 5,000 rows
                     no DB call per request)
```

- The request does no database work. It parses the JSON, adds it to the buffer and answers 200.
- A background task per worker writes batches with `COPY` into a temp table, then runs
  `INSERT ... ON CONFLICT DO NOTHING`. One round trip saves thousands of rows.
- **Duplicates:** `dedup_key` is the md5 of the raw body, so a callback Fyno retries is stored once.
- **DB down:** batches go to `spool/*.jsonl` and are replayed automatically when the DB is back.
- **Bad row:** the batch is split until the bad row is found. That row goes to `spool/rejected/`
  and the rest are saved.
- **Overload:** if a worker holds more than `MAX_BUFFER` reports, it answers `503 Retry-After: 5`
  rather than run out of memory.
- **Shutdown:** each worker flushes its buffer (or spools it) before exiting.
- **Unknown fields:** the full original body is kept in `payload` (jsonb).

The dashboard reads only the small rollup tables (`fyno_minute_stats`, `fyno_worker_stats`). These
are updated in the same transaction as each batch, so the report stays instant at any table size.

## Deployment and CI/CD (shared k3s server)

The live server runs in namespace `fyno` on the k3s server that also hosts taplend. Its address is
https://fynowebhook.taplend.in (the older https://fyno.216-48-183-171.sslip.io also works).

**Pipeline:** Jenkins job `fyno-webhook` (`Jenkinsfile`), started by hand with **Build Now**.
It builds `main` in four stages:
1. **Test:** pytest against a temporary PostgreSQL container.
2. **Build image.**
3. **Deploy:** rolling update, no downtime.
4. **Smoke test:** `/health` must report the DB is reachable.

If the deploy or the smoke test fails, the job rolls back automatically.

Other projects are not affected:
- Jenkins runs one build at a time.
- Test containers are capped at 1 CPU and removed after the build.
- The fyno pods have CPU and memory limits.
- Jenkins' account may only change the `fyno` namespace (`deploy/k8s/jenkins-rbac.yaml`) and
  cannot read its secrets.

Open Jenkins through an SSH tunnel: `ssh -L 18080:127.0.0.1:8080 root@216.48.183.171`, then go to
http://localhost:18080.

Manual deploy without Jenkins, as root in `/srv/fyno-webhook`:
`bash deploy/deploy.sh fyno.216-48-183-171.sslip.io`. The first run also creates the namespace,
the secrets and the Jenkins permissions.

## Security (OWIN-style)

The app follows the ASP.NET OWIN security model:

| OWIN middleware | Here |
|---|---|
| `OAuthAuthorizationServer` (`/token`) | `POST /token`, `grant_type=client_credentials` (Fyno) or `password` (scripts). Answers `{"access_token","token_type":"bearer","expires_in"}` |
| `OAuthBearerAuthentication` | Webhook and API accept `Authorization: Bearer <token>` |
| `CookieAuthentication` + `LoginPath` | `/login` page, HttpOnly + SameSite=Strict session cookie, redirect when signed out |
| `[Authorize(Roles=...)]` | `viewer`: dashboard. `admin`: dashboard + test console |

- **Storage and signing:** passwords and client secrets are stored as scrypt hashes. Tokens and
  cookies are signed with `SECRET_KEY` (HS256).
- **Login protection:** an account locks after 5 failed logins (15 min). Every login and token
  request is recorded in `auth_event`.
- **Request protection:** changes from the browser need the `X-Requested-With` header, which
  blocks CSRF. Pages are sent with CSP, `X-Frame-Options: DENY` and `nosniff`.
- **Webhook speed:** the token is checked with HMAC and cached per worker, so there's no DB call
  per callback. The client's active flag is checked once a minute. If the DB is down, a valid
  signature is enough and callbacks keep flowing to the spool.

**Set up on the server:**
```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> SECRET_KEY in .env
python -m app.manage create-user vikesh --role admin          # asks for a password
python -m app.manage create-user ops --role viewer
python -m app.manage create-client fyno                       # prints client_secret ONCE
```

**Configure Fyno** (Update Configure Endpoint â†’ **OAUTH** tab):
- Token URL: `https://live.taplend.in/token`
- Grant type: `client_credentials`
- Client ID: `fyno`
- Client secret: the one printed above

If the OAUTH tab doesn't fit, use `WEBHOOK_AUTH=token`: put `X-Webhook-Token: <WEBHOOK_TOKEN>` in
the **HEADERS** tab.

**Other commands:**
- `python -m app.manage set-password | disable-user | unlock | rotate-secret | disable-client | events`
- Sign out of every browser: `POST /auth/logout?everywhere=true` (also done on password change).
- Use HTTPS in production. Session cookies are `Secure` by default (`COOKIE_SECURE=1`).

### API tokens (from the dashboard)

An admin opens **API tokens** in the dashboard bar (`/tokens`), names a token, picks what it may do
and when it expires (30 / 90 / 365 days or never). The token is shown **once**; only its last 6
characters are kept for display. Use it as `Authorization: Bearer <token>`:

| Scope | Allows |
|---|---|
| `webhook` | `POST /api/FynoWebhook` (put it in Fyno's HEADERS tab instead of using OAuth) |
| `read` | `GET /api/stats/...` as a viewer; never admin pages |

Tokens are signed, so the webhook checks them without a database call per request. **Revoke** stops
a token on every worker within 30 seconds. "Last used" is written once every 10 seconds, not per
request. Creating and revoking are recorded in `auth_event`.

```bash
curl -X POST https://fynowebhook.taplend.in/api/FynoWebhook -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" -d '{"msg_id":"test-1","to":"919876543210","channel":"whatsapp","provider":"meta","final_status":"Delivered"}'
curl "https://fynowebhook.taplend.in/api/stats/daily?days=7" -H "Authorization: Bearer <token>"
```

## Testing environment

Needs Docker Desktop. One command starts PostgreSQL and the API. The API runs as it would in
production (Linux, gunicorn, 4 workers, uvloop), with the Test console switched on:

```powershell
docker compose up -d --build
```

| | |
|---|---|
| Sign in | `admin` / `Admin@Test-2026` (test only; change with `ADMIN_PASSWORD`) |
| OAuth client | `fyno-test` / `fyno-test-secret-0123456789` |
| Test console | http://localhost:8090/test (add `?autorun=1` to run the quick checks on open) |
| Dashboard | http://localhost:8090/dashboard |
| Webhook URL | `http://localhost:8090/api/FynoWebhook` |
| PostgreSQL | `localhost:55432`, user `fyno`, password `fyno`, database `fyno` |

**Test console** (`/test`):
1. **Quick checks** (one button). It sends real callbacks and confirms each result in the database:
   - a valid callback is answered 200 and saved with its fields mapped
   - an unknown field is kept
   - a Fyno retry is stored once
   - invalid JSON is answered 400, and JSON that is not an object is answered 400
   - a list of callbacks in one request is stored
   - a wrong token is answered 401
2. **Send a callback.** Edit a Fyno payload, send it once or 3 times, and see the stored row.
3. **Burst test.** Runs 1k, 10k or 1 lakh callbacks with N connections, then checks that
   *answered 200* = *saved in DB*. History is kept in `fyno_test_run`.
4. **Latest saved records**, live.
5. **Failure drills:**
   - DB outage: `docker compose stop postgres`, then `docker compose start postgres`
   - restart under load: `docker compose restart api`
   - overload: `MAX_BUFFER=1000`
6. **Empty all tables** (test database only).

To test the shared-header mode instead of OAuth:
`$env:WEBHOOK_AUTH="either"; $env:WEBHOOK_TOKEN="a-long-random-value-123"; docker compose up -d`.
Stop: `docker compose down`. Delete the test data as well: `docker compose down -v`.

**Automated tests** (pytest, real PostgreSQL in a separate `fyno_pytest` database):

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -r requirements-dev.txt
docker compose up -d postgres
.\.venv\Scripts\python -m pytest -q
```

They cover:
- field mapping and value cleaning
- save and dedup
- status updates for the same message
- 400, 401 and 503 responses
- list bodies
- DB down â†’ spool â†’ replay
- a bad row set aside while the rest of its batch is saved
- the dashboard endpoints

**External load test** (closest to Fyno; run it from a different machine for real numbers):
`python loadtest.py --url http://<server>:8090/api/FynoWebhook -n 100000 -c 1000`

**Run without Docker for the API** (Windows, for debugging): `docker compose up -d postgres`,
copy `.env.example` to `.env` with `DATABASE_URL=postgresql://fyno:fyno@localhost:55432/fyno`
and `TEST_MODE=1`, then `.\.venv\Scripts\uvicorn app.main:app --port 8000 --workers 4 --no-access-log`.

Tables are created on first start (`sql/schema.sql`).

## Production (Linux)

```bash
pip install -r requirements.txt            # adds uvloop on Linux
gunicorn -c gunicorn.conf.py app.main:app  # WORKERS defaults to CPU count
```

OS limits needed for tens of thousands of concurrent connections:

```bash
# /etc/sysctl.d/99-webhook.conf
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.ipv4.ip_local_port_range = 1024 65535
net.ipv4.tcp_tw_reuse = 1
fs.file-max = 1000000
# and in the systemd unit:  LimitNOFILE=1000000
```

nginx in front (TLS, keepalive to the app):

```nginx
worker_processes auto;
worker_rlimit_nofile 200000;
events { worker_connections 65535; multi_accept on; }
http {
  upstream fyno_app { server 127.0.0.1:8000; keepalive 512; }
  server {
    listen 443 ssl; server_name live.taplend.in;
    access_log off;
    client_max_body_size 1m;
    location /api/FynoWebhook {
      proxy_pass http://fyno_app; proxy_http_version 1.1; proxy_set_header Connection "";
    }
    location / {   # dashboard: restrict to the office/VPN as well as the password
      allow 10.0.0.0/8; deny all;
      proxy_pass http://fyno_app; proxy_http_version 1.1; proxy_set_header Connection "";
    }
  }
}
```

PostgreSQL: `max_connections` must cover `WORKERS x DB_POOL_MAX` plus your other apps.

## Settings (.env)

| Name | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | | PostgreSQL DSN |
| `SECRET_KEY` | (required) | Signs sessions and tokens; at least 32 characters, same on all servers |
| `WEBHOOK_AUTH` | oauth | `oauth`, `token`, `either`, `optional` (no auth accepted; a token that is sent must be valid) or `off` (testing only). Live server: `optional` |
| `WEBHOOK_TOKEN` | empty | Shared header value for `token` / `either` (at least 16 characters) |
| `ACCESS_TOKEN_MINUTES` / `SESSION_HOURS` | 60 / 8 | Token and login lifetimes |
| `COOKIE_SECURE` | 1 | Session cookie over HTTPS only |
| `LOGIN_MAX_FAILURES` / `LOGIN_LOCK_MINUTES` | 5 / 15 | Lockout |
| `BATCH_SIZE` | 5000 | Rows per COPY |
| `FLUSH_INTERVAL_MS` | 500 | Maximum wait before a partial batch is written |
| `MAX_BUFFER` | 300000 | Per worker; above it the API answers 503 |
| `DB_POOL_MIN` / `DB_POOL_MAX` | 1 / 4 | Per worker |
| `REPORT_TIMEZONE` | Asia/Kolkata | Day boundaries in the daily report |

## Endpoints

| | |
|---|---|
| `POST /api/FynoWebhook` | Fyno callback |
| `GET /health` | Liveness and buffer depth (for the load balancer) |
| `GET /dashboard` | UI |
| `GET /api/stats/live`, `/api/stats/daily?days=30`, `/api/stats/daily.csv?days=30`, `/api/stats/day?date=YYYY-MM-DD` | Dashboard data |

`fyno_latest_status` (view) gives the latest status per `msg_id`.
