> **Current version** — [Start here](START_HERE.md) covers the five enabled websites, updated collection policy, mobile API and retention. It supersedes conflicting examples in this earlier reference.

# Opportunity Alert — staged upgrade of TEC Tender API V2

## Stage 1: application, documentation and tests only

The ZIP contains only `app/`, `docs/`, `tests/`. Keep your existing `.git`, `.env`, `.venv`, root requirements, GitHub workflow, run.py, wsgi.py, and server directory. Extract into your existing local checkout (`G:\tenderai`). Do not push to `master` yet, because every master push deploys to production.

```powershell
cd G:\tenderai
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pip install -r app/requirements-opportunity.txt
python -m pytest -q
git status --short
```

Automated tests use isolated SQLite fixtures; the optional MySQL integration test strictly requires a disposable local `tender_test` database and never uses your production URL. Do not set `TEST_MYSQL_URL` to the main database. Local application runs will use your existing main MySQL database, as requested. The tests above do not migrate it.

## Stage 2: root files (separate review before push)

Add `Pillow>=10.4,<13` to the existing root `requirements.txt` (leave other dependencies intact), so GitHub and production installs include PNG rendering. `requirements-dev.txt` already includes `requirements.txt`. Review `.github/workflows/ci-cd.yml` for compatibility, particularly migration, schema checks and `api_version=2.0.0`. The current API version is retained for its existing health checks; expected schema now has 16 tables. The old workflow's app/docs/tests package paths already include the new modules. No change to service names, VPS host, private ENV path or deployed directory is intended. Do not rerun the server bootstrap. No new SSH secrets needed.

## Stage 3: local test against the shared main MySQL database

Back up the main `DB_NAME from the active environment` database before any migration. Rotate exposed credentials and update local `.env` and server `/home/ampecportal/.tender-api.env` in coordination with deployment. Do not copy `.env` into the public server directory or commit it. Because local and VPS apps share the database, coordinate a brief maintenance window before `init`. Stop the two existing services on WHM if running the local migration; do not start an extra local collection worker. This is a schema change to the real database even though the V2.1 code has not yet been deployed. The new table and nullable revision actor column are additive; old V2 code can still read its existing columns, but its collector may write old confirmed-only `last_count` until updated.

Local PowerShell (after backup and coordinated maintenance):

```powershell
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:ENV_FILE -ErrorAction SilentlyContinue
python -c "from app.config import settings; u=settings().database_url; print(u.drivername,u.host,u.database)"
# Confirm mysql+pymysql and DB_NAME from the active environment; no password printed.
python -m app.cli init
python -m app.cli schema-status
python run.py
```

Expected: ready, 16 required tables, no missing columns/indexes. Use `http://127.0.0.1:8080/docs/`. Log in using your existing production admin account; do not create a second super admin unnecessarily. Authorize `UserToken` with the access token. Test `/api/opportunities?tab=opening&period=all`, edit an authorized test opportunity, add to favourite, check Closing Soon, export share.png, submit and restore/archive. Every write affects the shared MySQL data. See OPPORTUNITY_API.md for complete requests and semantics. If the local test fails, do not push master. Restart existing VPS services when appropriate after the maintenance window; do not keep the live API unnecessarily offline.

## Stage 4: deploy only after approval

Once local verification and root-file review are complete, commit the approved changes and push to `master`. GitHub CI runs tests, packages source, stops services, runs the additive `app.cli init`, verifies schema, restarts API and worker, and verifies the public health response. Existing production directory `/home/ampecportal/tenderai.ampecportal.com`, protected ENV `/home/ampecportal/.tender-api.env`, domain and database stay unchanged. Confirm `opportunity_workflow=true`, HTTP 200, ready schema, worker heartbeat, collection counts and authenticated dashboard APIs. Do not manually run the old V1 migration or recreate the database.

## Stage 5: scheduler and outstanding provider configuration

One-minute collection is technically supported but remains gated by the provider's permitted minimum. After approval, edit protected ENV `VENDORPANEL_MIN_INTERVAL_SECONDS=60`, reload services through deployment, and configure the source via `PATCH /api/sources/vendorpanel` body `{"interval_seconds":60}`. The scheduler already polls every 10s while idle. No additional cron job or local worker. Ten unverified providers remain disabled. Private specification files require authorized access and a supported provider integration; the API supplies available metadata and manually authorized links, not access-control bypasses. Configure optional SMTP for self-service password recovery; legacy static keys can be disabled after existing integrations have moved to user tokens. Do not embed API keys in the frontend.

## Rollback

File rollback does not undo MySQL DDL or data changes. Keep backups and the last known-good Git commit. Existing rows, users, sessions, source identities and tender IDs are preserved by this migration. The existing 15-table V2 schema expands by one table and a nullable history column; rerunning `init` safely resumes missing schema work. The migration also repairs source counts and seeds opportunity settings/one-time shared shortlist from existing personal stars. Do not drop the new tables to roll back. No live production changes were made while preparing this ZIP.
