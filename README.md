# MyDairy API server

FastAPI + SQLAlchemy + Alembic. The mobile app keeps its own local SQLite database for offline use and syncs here; the
company admin panel (in the MyDairy app repository, folder `admin/`) also calls this API. All routes are under `/api/v1`
(`/health` at the root is the platform probe; `/api/v1/health` also checks the database).

This folder is developed in the MyDairy app repository (`backend/`) and copied to the MyDairy-Backend repository with
`scripts/sync-server.sh` there. Edit it in the app repository, not in the copy.

## Layout
- `server.py`: entry point (`uvicorn server:app`). Runs pending migrations, then builds the API.
- `mydairy/config.py`: settings from the environment (no secrets in code).
- `mydairy/schema.py`: tables. `migrations/`: Alembic, applied automatically at start-up.
- `mydairy/auth.py`: dairy app sign-in (OTP + refresh sessions). `OtpSender` is the SMS hook; `DemoOtpSender` sends nothing.
- `mydairy/permissions.py`, `mydairy/service.py`: dairy roles (Admin / Milk Collector) and business rules; every app write
  is an idempotent operation (`apply_op`).
- `mydairy/billing.py`: plans, subscriptions (trial, active, grace, expired = read-only, suspended), payments.
- `mydairy/staff.py`, `mydairy/admin_api.py`, `mydairy/admin_data.py`: admin panel sign-in, roles, activity log, API.
- `mydairy/content.py`: ads and notifications. `mydairy/locations.py`: Maharashtra reference data (`data/villages.db`).
- `deploy/vps/`: Docker Compose + Caddy + backups for running everything on one VPS.

## Run locally
```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
export JWT_SECRET="$(openssl rand -hex 32)" OTP_HMAC_SECRET="$(openssl rand -hex 32)" DEMO_MODE=true
uvicorn server:app --host 0.0.0.0 --port 8001
python -m pytest -q tests/test_api.py tests/test_feed_bills.py tests/test_billing.py tests/test_staff_admin.py \
  tests/test_admin_pages.py tests/test_service_money.py
```
Without `DATABASE_URL` it uses SQLite under `data/`. API docs at `/api/docs` outside production.
`tests/test_public_api.py` and `tests/test_milktype_content.py` run against a live server (`EXPO_PUBLIC_BACKEND_URL`).

## Admin panel staff
Staff sign in to the admin panel with email and password. Create the first super admin on the server:
```sh
python -m mydairy.staff create --email you@example.com --name "Your Name"          # asks for a temporary password
# in Docker:  docker compose exec api python -m mydairy.staff create --email ... --name ...
# on Render:  Shell tab of the service, same command
```
They must choose their own password at first sign-in; more staff are added from the panel (Settings → Staff).
Roles: super admin (everything), finance (payments, plans on dairies, collectors), support (view only).

## Environment
| Variable | Local / demo | Production |
|---|---|---|
| `APP_ENV` | `development` | `production` (hides docs, refuses demo mode and `*` origins) |
| `DEMO_MODE` | `true` (OTP shown in the response) | `false` |
| `DATABASE_URL` | SQLite under `data/` | `postgresql+psycopg://user:pass@host:5432/db` |
| `JWT_SECRET`, `OTP_HMAC_SECRET` | any 32+ characters | two different random values (`openssl rand -hex 32`) |
| `ADMIN_PANEL_ORIGINS` | `http://localhost:5173` | the panel's address, e.g. `https://static-pages.sp4581113.workers.dev` |
| `CORS_ORIGINS` | `*` | web app origins only (the mobile app needs none) |
| `PUBLIC_BASE_URL` | empty | `https://` address of this API (used in ad image links) |
| `STAFF_IDLE_HOURS`, `STAFF_SESSION_DAYS` | 12 / 7 | admin panel sign-out after idle hours / at most days |
| `OTP_MAX_REQUESTS_PER_15MIN` | `30` | `3`–`5` |
| `ACCESS_TOKEN_MINUTES`, `REFRESH_TOKEN_DAYS`, `OTP_TTL_SECONDS`, `OTP_MAX_ATTEMPTS` | 30 / 60 / 300 / 5 | as needed |

`COMPANY_ADMIN_TOKEN` is no longer used: the old `/api/v1/company/*` API was replaced by the staff-only `/api/v1/admin/*`.

## Deploy on Render (current)
The service builds this repository's `Dockerfile`. In the service's Environment settings set the production values
above, including:
- `ADMIN_PANEL_ORIGINS=https://static-pages.sp4581113.workers.dev` (where the admin panel is published)
- `PUBLIC_BASE_URL=https://mydairy-7q9v.onrender.com`

Use a paid PostgreSQL plan for real data (Render's free database expires after 30 days). Migrations run at start-up;
then create the first super admin from the service's Shell tab (see above).

## Deploy on a VPS (later)
Everything in `deploy/vps/`: PostgreSQL, the API and Caddy (automatic HTTPS), on any Ubuntu server with Docker.
1. Point a DNS A record (e.g. `api.your-domain`) at the server. Open ports 22, 80 and 443 only (`ufw allow 22,80,443/tcp`).
2. Install Docker (`curl -fsSL https://get.docker.com | sh`), then clone this repository to `/opt/mydairy`.
3. `cd /opt/mydairy/deploy/vps && cp .env.example .env`, fill it in (secrets: `openssl rand -hex 32`).
4. `docker compose up -d --build`, then `docker compose exec api python -m mydairy.staff create --email ... --name ...`.
5. Backups: add `backup.sh` to cron (see the file) and copy `backups/` off the server regularly.
6. Point the mobile app (`EXPO_PUBLIC_BACKEND_URL`) and the admin panel at `https://api.your-domain`, and add the panel's
   address to `ADMIN_PANEL_ORIGINS`.
7. Moving data from Render: `pg_dump` the Render database and restore it into the VPS database before step 4's first start.

Update after changes: `git pull && docker compose up -d --build api`.

## Before real users sign in
- The OTP sender is demo-only and sends no SMS. Wire a real `OtpSender` in `server.py` before production use.
- Keep `DEMO_MODE` off in production.

## Schema changes
Never edit a released migration. Change `schema.py`, then `alembic revision --autogenerate -m "describe change"`,
review the file, and test it on SQLite and PostgreSQL. It is applied automatically at the next start.
