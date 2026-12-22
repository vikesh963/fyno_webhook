from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # postgresql://user:password@host:5432/dbname  (keep it in .env, never in code)
    database_url: str = "postgresql://fyno:fyno@localhost:5432/fyno"

    # How the webhook is protected:
    #   oauth  - Authorization: Bearer <token from POST /token>   (Fyno > OAUTH tab)   [default]
    #   token  - X-Webhook-Token: <WEBHOOK_TOKEN>                  (Fyno > HEADERS tab)
    #   either - accept both
    #   optional - no auth accepted; if a token or header IS sent it must be valid
    #   off    - no check (local testing only)
    webhook_auth: str = "oauth"
    webhook_token: str = ""
    # Fyno "Web Token" endpoint verification: if set, Fyno's user_token (the optional "Token"
    # you type in Fyno) must equal this before fyno_token is echoed back. Empty = echo for anyone.
    fyno_verify_user_token: str = ""

    # Signs session cookies and OAuth tokens. REQUIRED, same value on every worker/server.
    # Generate: python -c "import secrets; print(secrets.token_urlsafe(48))"
    secret_key: str = ""
    access_token_minutes: int = 60      # OAuth bearer token lifetime (/token)
    session_hours: int = 8              # dashboard login lifetime
    cookie_secure: bool = True          # send the session cookie over HTTPS only
    login_max_failures: int = 5         # then the account is locked for login_lock_minutes
    login_lock_minutes: int = 15

    # Optional bootstrap, applied at startup only if the user / client does not exist yet.
    admin_username: str = ""
    admin_password: str = ""
    fyno_client_id: str = ""
    fyno_client_secret: str = ""

    # Batching: a batch is written when it reaches batch_size rows or every flush_interval_ms.
    batch_size: int = 5000
    flush_interval_ms: int = 500

    # Per worker process. Above this the endpoint answers 503 so Fyno retries later
    # instead of the process running out of memory.
    max_buffer: int = 300_000

    db_pool_min: int = 1
    db_pool_max: int = 4

    # Batches that could not be written (DB down) are saved here and replayed later.
    spool_dir: str = "spool"
    spool_replay_seconds: int = 10

    # Create the table on startup if it does not exist.
    auto_create_schema: bool = True

    heartbeat_seconds: int = 5

    # Daily report boundaries.
    report_timezone: str = "Asia/Kolkata"

    # Test console at /test (load generator + table reset). NEVER enable in production.
    test_mode: bool = False
    # Where the burst generator sends callbacks. Empty = the address the browser used,
    # which is wrong inside Docker (published port != container port).
    test_target_url: str = ""


settings = Settings()
