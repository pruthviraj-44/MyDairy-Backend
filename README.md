# MyDairy API server

FastAPI backend for the MyDairy mobile app. The app keeps its own local SQLite
database for offline use; this service stores synced data in PostgreSQL.

## Deploy on Koyeb

1. Create a Koyeb Web Service from this GitHub repository and select the
   repository's `Dockerfile` for the build.
2. Configure the service to expose HTTP on port `8000`. The container also
   listens on Koyeb's `PORT` environment variable when provided.
3. Add the environment variables below in Koyeb's Secrets / environment
   settings. Never commit production credentials to GitHub.
4. Deploy one instance first. The server applies pending Alembic migrations
   during startup; wait for it to become healthy before scaling to more
   instances.
5. Set the mobile app's `EXPO_PUBLIC_BACKEND_URL` to the deployed HTTPS origin
   and rebuild the app.

Koyeb's HTTP health check can use `GET /health`. `GET /api/v1/health` also
checks the database connection.

## Required production environment

| Variable | Value |
|---|---|
| `APP_ENV` | `production` |
| `DEMO_MODE` | `false` |
| `DATABASE_URL` | PostgreSQL SQLAlchemy URL, e.g. `postgresql+psycopg://user:password@host:5432/database?sslmode=require` |
| `JWT_SECRET` | Random secret of at least 32 characters |
| `OTP_HMAC_SECRET` | A different random secret of at least 32 characters |
| `CORS_ORIGINS` | Comma-separated exact browser-app origins; set only if using the web app |

Use the PostgreSQL connection URL from Neon or Supabase. Keep its credentials
private, enable SSL, and use the provider's direct or session-pooled connection
option supported by your deployment. `psycopg` is included in
`requirements.txt`.

Optional settings such as OTP request limits and token lifetimes are documented
in the configuration module. `COMPANY_ADMIN_TOKEN` should be set only if the
company-management endpoints are needed.

## Important before real users

- The current OTP sender is demo-only and does not send SMS. A real `OtpSender`
  implementation must be wired in before production login can deliver codes.
- `DEMO_MODE` must remain off in production; production configuration rejects
  demo mode and wildcard CORS.
- Do not use the default local SQLite database for a hosted deployment. The
  service's database must be PostgreSQL. `data/villages.db` is a separate,
  read-only reference database and is intentionally included in the repository.

## Local development

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export JWT_SECRET="$(openssl rand -hex 32)"
export OTP_HMAC_SECRET="$(openssl rand -hex 32)"
uvicorn server:app --host 0.0.0.0 --port 8000
```

By default this uses a local SQLite database under `data/`. API documentation
is available at `/api/docs` outside production mode.

## Repository contents

- `server.py` — FastAPI entry point and health probe
- `mydairy/` — API, authentication, business rules, configuration, and database setup
- `migrations/` — Alembic migrations, applied automatically at startup
- `data/villages.db` — read-only Maharashtra location reference data
- `Dockerfile` — Koyeb-compatible container build and start command
