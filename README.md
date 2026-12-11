# TEC Tender API V2

A Flask / SQLAlchemy / MySQL REST backend for the existing TEC tender portal. Python 3.11+, Waitress, Swagger UI, and a separate systemd scheduler. Existing table names `ti_v1_*`, tender IDs, source IDs, production domain and response envelopes are preserved. V2 migration is additive; it does not drop or replace the tender database.

## Start here

- Existing production installation: [docs/UPGRADE.md](docs/UPGRADE.md). Do not recreate the database or run the root bootstrap again.
- New local installation: instructions below.
- Frontend/mobile integration: [docs/API.md](docs/API.md), interactive `/docs/`, and [docs/openapi.json](docs/openapi.json).
- Source capabilities and limitations: [docs/SOURCES.md](docs/SOURCES.md).
- Testing: [docs/TEST_REPORT.md](docs/TEST_REPORT.md).
- Research and security decisions: [docs/ENGINEERING_NOTES.md](docs/ENGINEERING_NOTES.md).

## Architecture

```text
Permitted public structured feeds
  -> bounded HTTPS / conditional requests / normalization
  -> stable source identity + project-site evidence cache
  -> MySQL all valid records + change history
  -> dynamic search, state, radius, lifecycle, category filters
  -> authenticated REST API (Swagger / web / Android clients)

Separate systemd worker: 10-second or faster due-job checks, source leases,
provider interval/backoff, heartbeat and bounded maintenance.
```

Collection does not discard unrelated or distant tenders. The default view can still prefer NSW electrical opportunities within 25 km of the Silverwater office. `scope=all` disables office defaults; `current_only=false&status=all` includes history. The feed's latest membership is not proof of closure, and the RSS feed is not proof of all marketplace listings.

## Local setup (Windows PowerShell)

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python setup_env.py
```

Edit `.env` with your own development database settings and API keys. For isolated local development, use a new MySQL database or set `DATABASE_URL=sqlite:///local-dev.sqlite` (SQLite is suitable for development/testing, not the concurrent VPS deployment). Never point local experimentation or automated tests at production MySQL. Review `.env.example` before enabling provider requests.

```powershell
python -m app.cli init
python -m app.cli create-user --email admin@example.com --name "TEC Administrator" --role super_admin
python run.py
```

The account creation command securely prompts for a 15–128 character password. No default user or password is shipped. Open `http://127.0.0.1:8080/docs/`. In a separate terminal using the same private development configuration, run `python -m app.cli worker` if authorized source collection is needed. `python -m app.cli serve` starts Waitress instead of the development server.

## Authentication

`POST /api/auth/login` accepts email/password and returns a short-lived opaque `access_token`, rotating `refresh_token`, and user profile. Supply `Authorization: Bearer <access_token>` for protected requests. Access lifetime 15 minutes, absolute session lifetime 7 days. Refresh is single-use; reuse revokes the session. Serialize refresh requests in the client. Password changes, resets, account deactivation and role changes revoke sessions. User passwords are Argon2id hashes; token values are SHA-256 hashed in the database. Never log credentials or store them in client source code. Use HTTPS in production. Built-in roles: `super_admin`, `admin`, `estimator`, `viewer`. Account creation is admin-only; no public sign-up. Legacy integration keys remain optional for backwards compatibility (`LEGACY_API_KEYS_ENABLED=true`); static keys cannot manage users or obtain user sessions. Disable legacy keys after moving integrations to user tokens.

## API examples

- `GET /api/tenders` — configured office default view
- `GET /api/tenders?max_distance_km=100` — independently expand radius
- `GET /api/tenders?radius_enabled=false` — no radius restriction; other defaults remain
- `GET /api/tenders?scope=all&current_only=false&status=all` — all stored records, including historical
- `GET /api/tenders?scope=all&electrical_only=true&state=NSW` — explicit electrical NSW filter
- `GET /api/tenders/{id}` — full stored details and evidence
- `GET /api/tenders/{id}/documents` — declared count and known document links
- `GET /api/tenders/{id}/history` — change revisions with before/after values
- `PATCH /api/tenders/{id}/details` — authorized manual detail supplement (estimator/admin)
- `PATCH /api/tenders/{id}/location` — operator-verified site coordinates (estimator/admin)
- `GET /api/worker/status` — worker heartbeat (not a guarantee of provider availability)
- `GET /api/settings/collection` — effective intervals and provider minimum

List endpoints use cursor pagination: use `next_cursor` while `has_more` is true. Keep query filters unchanged between pages. Reset the cursor when filters change.

## Provider boundaries

VendorPanel offers a public RSS feed. Its application terms restrict automated use; the operator must verify permission to collect/store/display the permitted feed and the permitted frequency. The existing hourly minimum remains by default. Once the provider approves 60-second access, set `VENDORPANEL_MIN_INTERVAL_SECONDS=60` in the protected production configuration, restart through the pipeline, then set `interval_seconds=60` via the source settings API or `configure-source` CLI. The worker respects minimum intervals, leases, time budgets, adaptive failure backoff and Retry-After. This is a target interval, not a hard real-time promise. It does not attempt authenticated marketplace scraping, anti-bot bypass or private document downloads. Detailed information not in the feed requires an approved source integration or authorized manual supplementation. NSW automatic geographic resolution remains conservative; other states may require manual verification.

## Production

Existing path: `/home/ampecportal/tenderai.ampecportal.com`; private configuration: `/home/ampecportal/.tender-api.env`; services: `tender-api.service` and `tender-worker.service`; reverse proxy: existing Apache to port 18080. Push to `master` to trigger CI/CD. GitHub tests use a disposable local MySQL service, then deploy to the existing path, migrate, start services and verify health. No new bootstrap or cron jobs are needed for an already provisioned server. Back up MySQL before the upgrade. File rollback does not undo database changes.

## Run tests

```powershell
python -m pytest -q
```

No tests access live VendorPanel or production MySQL. Full HTTP tests require Flask dependencies, and integration tests require the isolated CI MySQL service. See the test report for exact locally executed checks and pending verification.
