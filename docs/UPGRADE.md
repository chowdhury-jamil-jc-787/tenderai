# Upgrade existing TEC production deployment

## 1. Backup and prepare

Back up the existing MySQL database using cPanel/WHM or your database backup procedure. Keep a known-good Git commit. Confirm the private production configuration `/home/ampecportal/.tender-api.env` is protected (mode 600). The delivered ZIP intentionally omits `.env`, original live RSS snapshot, `.git`, `.venv`, caches, SSH keys and all production credentials. Do not overwrite or commit your local `.env`; rotate any credentials previously shared in chats/archives. The `.env.example` is an example, not production configuration.

## 2. Merge into your existing Git checkout

Extract the ZIP **inside** the existing local repository (for example `G:\tender-api-v1`), keeping the existing `.git` and private `.env`. Overwrite tracked application, docs, requirements, tests and `.github` files with the upgraded versions. Do not create a nested project directory. The archive has files at its root.

```powershell
cd G:\tender-api-v1
python -m pip install -r requirements-dev.txt
python -m pytest -q
# This command must print nothing; if .env is tracked, remove it from Git and rotate secrets.
git ls-files -- .env
git status --short
git add app docs tests .github .gitattributes .gitignore .env.example README.md requirements.txt requirements-dev.txt run.py setup_env.py wsgi.py bootstrap-vps.sh
git diff --cached --stat
git commit -m "Upgrade TEC Tender API to V2"
git push origin master
```

The existing workflow automatically runs CI on master, uses the existing five VPS secrets, packages committed source, performs additive migrations (`app.cli init`) and restarts the existing services. The workflow includes a disposable MySQL 8.4 integration test and runs `schema-status` after migration, before starting production services. This complete package incorporates the legacy MySQL email-index fix; see SCHEMA_HOTFIX.md. Do not execute `bootstrap-vps.sh` again on an already-provisioned server; it is included only for fresh server recovery/reference. No new GitHub secret is necessary for this upgrade.

## 3. Create the first administrator (once, after a successful deployment)

Connect to the VPS using your existing deployment SSH key. Run as `ampecportal` (not root):

```bash
cd /home/ampecportal/tenderai.ampecportal.com
ENV_FILE=/home/ampecportal/.tender-api.env .venv/bin/python -m app.cli create-user --email admin@example.com --name 'TEC Administrator' --role super_admin
```

Replace `admin@example.com` with your company admin email. The CLI prompts twice for a password. Use a unique strong passphrase. This account is persisted in MySQL; subsequent pushes do not recreate it. To recover a lost password as an authorized server operator:

```bash
ENV_FILE=/home/ampecportal/.tender-api.env .venv/bin/python -m app.cli reset-user-password --email admin@example.com
```

Open `https://tenderai.ampecportal.com/docs/`. Execute `POST /api/auth/login`, then click **Authorize**, choose `UserToken`, paste the returned raw `access_token` (no Bearer prefix). The interactive docs allow managing users, setting filters, inspecting source schedules and details. There is no separate frontend login screen in this backend package.

## 4. Adjust the radius immediately

Use `GET /api/tenders?radius_enabled=false` to remove the distance filter for this request. Add `state=all` and `electrical_only=false` to remove those defaults too, or `scope=all`. To include old data, use `current_only=false&status=all`. Permanent office defaults can be changed using `PATCH /api/settings/filters` as an admin. Example: `{"radius_enabled":false}`. To restore the original preference: `{"radius_enabled":true,"radius_km":25,"states":["NSW"],"electrical_only":true,"country":"Australia","statuses":["open"],"include_unknown":false}`. All valid feed data is stored regardless of these preferences. Disabling and re-enabling the default radius remembers the last configured nonzero distance.

## 5. Enable one-minute provider collection only after approval

VendorPanel advertises an RSS feed but its application AUP restricts automation; confirm collection/storage permission and the approved minimum frequency before increasing request rate. Default hourly behavior is preserved. When one-minute access is approved, add or edit exactly one line in the protected environment file:

```ini
VENDORPANEL_MIN_INTERVAL_SECONDS=60
```

After editing, re-run the GitHub workflow (or deploy a new commit) to reload the services. In Swagger as an admin, execute `PATCH /api/sources/vendorpanel` with `{"interval_seconds":60}`. Alternatively, run the following from the production application directory:

```bash
ENV_FILE=/home/ampecportal/.tender-api.env .venv/bin/python -m app.cli configure-source vendorpanel --interval 60
```

Check `GET /api/settings/collection`, `GET /api/sources/vendorpanel`, `GET /api/jobs`, and `GET /api/worker/status`. The worker checks due schedules at most every 10 seconds when idle. No overlapping collection, and long requests or provider failure/backoff can delay the next check. Existing backoff is not shortened. The first expanded data collection happens at the next eligible full feed run; historical notices that are no longer in the feed cannot be recovered from RSS alone.

## 6. Optional configuration

- `LEGACY_API_KEYS_ENABLED=false` after replacing all static-key integrations. Existing integration keys are retained by default; static keys cannot create users or use new user-only endpoints. The workflow supports disabled legacy keys.
- `RESET_SMTP_HOST`, `RESET_SMTP_PORT`, `RESET_SMTP_USERNAME`, `RESET_SMTP_PASSWORD`, `RESET_FROM_EMAIL` for password reset emails over STARTTLS. Without SMTP, requests are recorded for administrators, who can issue a short-lived reset token. Do not store SMTP credentials in Git.
- Verify `COLLECT_BASE_LATITUDE` and `COLLECT_BASE_LONGITUDE` before relying on distance calculations. If the office base is changed, schedule full refresh to recompute site distances; old distances are not immediately recalculated.
- Keep `GEO_CHECKS_PER_RUN` bounded (default 12) to avoid swamping public geocoding services. Unknown locations are visible with `include_unknown_location=true` or `scope=all`. For explicit operator verification use the location API.

## Rollback and troubleshooting

File rollback restores previous application files and venv on ordinary deployment failures; it does not undo DDL or data migrations. V2 adds nullable columns, a defaulted source counter and new tables, leaving V1 identities intact. Verify your backup and application/schema compatibility before rolling back. Do not delete the new tables merely because a deploy failed. If migration is interrupted, the idempotent init command can resume missing schema additions. GitHub logs show failing stages and limited service logs; rotate credentials if logs ever expose them.

Live health URLs: `/api/health`, `/api/live`, `/docs/`. A 401 from `/api/tenders` without an access token is expected. Verify `api_version` is `2.0.0` in health JSON and `info.version` in OpenAPI after deployment.
