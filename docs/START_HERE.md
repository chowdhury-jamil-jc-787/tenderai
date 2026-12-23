# TenderMate Flask backend

This is the full project. Extract the outer ZIP into an empty private directory. Work in the directory containing this project's README, .env and app folder. The nested bootstrap-vps.zip, .bak files, Python bytecode and cache entries are original archive material. **Do not install the inner ZIP, run the old installer over this upgrade, or commit either ZIP.** Both archives may contain credentials. Keep them outside any web root. The .env supplied at the project root preserves your database connection and keys.

## 1. Try the API on Windows without touching MySQL

Use PowerShell, Python 3.11 or later, and a fresh extraction. DATABASE_URL below applies only to the current terminal and directs the backend to a disposable local SQLite database. This optional trial still uses the existing API keys from .env.

```powershell
py -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements-dev.txt
& $py -m pip check
$env:DATABASE_URL = "sqlite:///tendermate-local.sqlite"
& $py -m pytest -q -rs
& $py -m app.cli init
& $py -m app.cli schema-status
& $py -m app.cli sources
& $py -m app.cli fetch-all
& $py -m app.cli retention
& $py -m app.cli serve
```

The tests run offline. The fetch command makes outbound public requests. It can take several minutes. Skip that line to check the API offline. If a source fails, inspect its result and use the commands in section 4. The API can serve previously saved data even when a website is down.

Open [Swagger](http://127.0.0.1:8080/docs/) and [health](http://127.0.0.1:8080/api/health). Stop any foreground process with Ctrl+C. A second PowerShell window, in the same directory, runs the worker against the **same trial database**.

```powershell
$env:DATABASE_URL = "sqlite:///tendermate-local.sqlite"
.\.venv\Scripts\python.exe -m app.cli worker
```

## 2. Use your configured MySQL database

The supplied .env points to a remote database. Make a database backup and stop the old worker and API before upgrading. Do not run multiple workers against a shared database from the VPS and a local PC. Run from a machine allowed to reach MySQL. Ensure any existing ENV_FILE selects the intended file. Database initialization is additive. It can create missing tables, add columns and link existing NT records. It never drops a table.

In a fresh PowerShell terminal at the extracted root after installing dependencies above, use the following commands. The removal only clears a process environment variable. It does not delete the local database file.

```powershell
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
$py = ".\.venv\Scripts\python.exe"
& $py -m app.cli init
& $py -m app.cli schema-status
& $py -m app.cli sources
& $py -m app.cli retention
```

**Retention starts after the closing deadline.** The normal 10-day grace period uses the source's local calendar. An extended team deadline also protects the tender. Unknown deadlines stay in storage. Any persisted personal favourite or current team favourite protects the record. Manual opportunities and QLD keep their existing exemptions. Other old fetched records, including discarded or submitted records without a saved star, can expire with their related history, edits and supplements. Aggregate cleanup actions are audited. Set TENDER_RETENTION_DAYS=0 to disable expiry. The optional command `python -m app.cli retention --apply` deletes eligible records immediately. No immediate cleanup command is required for normal operation.

For a self-managed Windows instance, start these processes in separate terminals after checking the configuration. Use the same database configuration in each.

```powershell
.\.venv\Scripts\python.exe -m app.cli fetch-all
.\.venv\Scripts\python.exe -m app.cli serve
```

```powershell
.\.venv\Scripts\python.exe -m app.cli worker
```

### Existing VPS

The included deployment workflow and systemd services read **/home/ampecportal/.tender-api.env**. They do not use the .env from a Windows extraction. Preserve the VPS credentials, network settings and file permissions. Back up the external file privately and transfer only the following deployment settings from .env.example before starting the updated services.

- SOURCES_JSON, as one complete single-quoted line
- ELECTRICAL_INGEST_ONLY, DAILY_COLLECTION, NT_SHARED_WORKFLOW and TENDER_RETENTION_DAYS
- COLLECT_STATES, COLLECT_RADIUS_KM, COLLECT_INCLUDE_UNKNOWN and GEO_CHECKS_PER_RUN

Keep the external file mode at 600. The workflow runs init and schema-status on deployment. Never copy .env or the nested ZIP into a public checkout. The existing master workflow can deploy automatically on push. No deployment was performed in preparing this update.

From the installed app directory, check the server configuration with these commands.

```bash
export ENV_FILE=/home/ampecportal/.tender-api.env
.venv/bin/python -m app.cli schema-status
.venv/bin/python -m app.cli sources
.venv/bin/python -m app.cli retention
systemctl is-active tender-api.service tender-worker.service
```

## 3. Dashboard and actions

The combined endpoint accepts a bearer read key for feed data or an existing user token for personal favourites and private team edits. The backend retains the application's original permissions. Legacy integration keys cannot edit records or read private notes. To create a first reviewer when needed, run `python -m app.cli create-user --role estimator --name "Estimator" --email "your-work-address@example.com"` with the intended email and database selected. The password is entered privately. Existing accounts continue to work.

Use POST /api/auth/login in Swagger, then authorize UserToken with its access token. For a quick read-only summary from another PowerShell terminal, run the following without printing credentials.

```powershell
$py = ".\.venv\Scripts\python.exe"
$key = & $py -c "from app.config import settings; print(settings().read_key)"
$headers = @{ Authorization = "Bearer $key" }
$uri = "http://127.0.0.1:8080/api/tenders/all"
$body = @{ source_id = "all"; summary_only = $true } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 8
$body = @{ source_id = "all"; tab = "opening"; limit = 20 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 8
```

- Summary returns sources with source_id, name and count, plus source_counts, open_source_counts and tab_counts. Source counts cover all matching statuses across websites. Tab counts reflect the selected website. Search, fit, assignment and date filters apply before counting.
- POST supports opening, favorite, closing_soon and all. The closing window defaults to three days. Set closing_days to change it. The separate opportunities dashboard retains its original configurable periods.
- Add published_date with today or YYYY-MM-DD, or supply published_from and published_to. A date range uses inclusive calendar days. An explicit timestamp end is exclusive. Missing release dates stay null and do not match date filters. Remove the date filter to see undated notices.
- Use q, state, fit_with, goes_with, type_of_work, assigned_person, source_id and limit for the list. POST uses opaque string cursors. GET retains numeric cursors. Pass next_cursor as cursor with the same filters until has_more is false. Reset the cursor after changing filters.
- Use combined_id for unique mobile row identity. For a personal star, PUT or DELETE the returned favorite_url with a user token. The Favorite tab also accepts legacy favorite_keys and includes active team favourites for signed-in users. Client-only keys do not persist in MySQL or protect records against cleanup.
- Use **opportunity_id** for edits, workflow, history and sharing. The raw id is table-local. The legacy /api/favourites/{id} endpoint expects the shared ID. NT now links to a shared workflow record by source and identity_key. Each tender appears once in the combined list.
- An estimator can create with POST /api/opportunities, edit with PATCH /api/opportunities/{opportunity_id}, and change workflow with POST /api/opportunities/{opportunity_id}/workflow. Send the latest version with every edit. A stale update returns HTTP 409. Cancel by leaving the draft unsaved.
- Saved fields override the latest fetched values. A reset removes just the listed overrides. GET the detail to compare fetched_values and manual_fields. GET the history or share.png suffix for revisions or a WhatsApp-ready image. Sharing generates the PNG and sends no messages.
- Authority/Council maps to organisation. Province maps to state. Opening maps to opening_at. Distance uses distance_from_cbd_km. Fit with and Goes with are independent fields. Manual items, options and assignment use the existing opportunity endpoints.

Example PATCH body

```json
{"version":0,"fields":{"type_of_work":"Switchboard upgrade","fit_with":"TEC","goes_with":"Electrical","assigned_person":"Estimator","distance_from_cbd_km":12.5,"notes":"Check scope"}}
```

Example reset after version 1

```json
{"version":1,"reset":["type_of_work","distance_from_cbd_km"]}
```

Example workflow request after version 2

```json
{"version":2,"workflow":"favourite"}
```

Supported workflow values are opening, favourite, discarded, restore and submitted. For an individual personal favourite, use favorite_url. Personal and team choices are independent.

## 4. Collection and troubleshooting

The worker checks for the first daily run at 14:00 Asia/Dhaka. It catches up later the same day, skips already successful sources, and respects minimum request intervals, retries and active jobs. No separate cron job is needed. A manual fetch before 14:00 may delay the next run until the site's minimum interval has elapsed.

| Source | Input | Storage |
|---|---|---|
| VendorPanel | Public RSS | Shared tenders |
| AusTender | Stipple public feed or configured ATM RSS | Shared tenders |
| Tenders WA | New This Week plus public details | Shared tenders |
| NT | Current category 4, Electrical/Mechanical | Dedicated NT plus shared workflow link |
| Buying for Victoria | Open notices, UNSPSC families 39 and 32 | Shared tenders |

See [website collection](SOURCE_UPDATE.md) for QLD, TAS, SA, SL360 and Tamworth, including access requirements. The database's saved enabled settings take precedence over .env. Inspect them before overriding. Example commands from an activated environment follow.

```powershell
python -m app.cli sources
python -m app.cli probe wa_tenders
python -m app.cli configure-source wa_tenders --enabled true
python -m app.cli fetch wa_tenders
python -m app.cli jobs --limit 10
```

The probe reads a public source without writing to the tender database. Source coverage depends on the feed, and optional details can be absent. The electrical filter uses category names, explicit VIC codes and scope terms. It can miss work where a provider gives no electrical evidence. Old unrelated rows are not bulk deleted by the filter. The ten-day policy is separate.

### Enable driving distance

Follow the [setup steps](../README.md#cbd-distance) for the private Gemini
and OpenRouteService keys. Restart the API and worker after updating the
environment. Open a detailed combined page to see `state`, `cbd_name`,
`location`, `distance_from_cbd_km`, `driving_duration_minutes` and
`route_status`. For the drive back, read `route_to_cbd_label`,
`distance_to_cbd_km`, `driving_duration_to_cbd_minutes` and `route_to_cbd_status`.
The worksite state selects the default `state_capital`. The actual named CBD
can be customised. A summary request skips routing. Confirm the destination
when the precision is a locality. An ambiguous worksite has no automatic
driving distance. A manual distance, including zero, takes priority.
The office radius remains separate. See [the API guide](API.md#combined-tender-results).


## 5. Code changes

| File or module | Change |
|---|---|
| app/config.py, .env, .env.example | Source catalogue, national defaults, schedule and retention flags |
| app/adapters/registry.py, vic_html.py, wa_html.py | Register validated HTML sources with bounded requests and safe detail links |
| app/services/filters.py, collector.py, ingest.py | Electrical screening, deduplication, date policy and NT workflow linkage |
| app/services/location.py, geo_cache.py | Resolve Australian locations and retain evidence |
| app/services/lifecycle.py, app/cli.py | Daily scheduling, link existing NT records, preview and apply retention |
| app/services/all_tender_queries.py, paged_tender_queries.py, queries.py | Shared GET and POST filters, counts, cursors, IDs and field mappings |
| app/api.py, app/api_v2.py | Session-aware list, NT health checks and safe per-source favourites |
| app/services/opportunities.py, opportunity_image.py | Effective edits, Goes with, IoT option, history and PNG output |
| app/openapi*.py, docs | Updated endpoint reference, setup and deployment instructions |
| tests | Regression tests for collection, timing, identities, paging, distance, edits and expiry |
| .gitignore | Exclude private ZIPs and backup files |
