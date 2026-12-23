# TEC Opportunity Alert — Tender API V2

A production-oriented Flask, SQLAlchemy and MySQL REST
backend for Ampec and TEC opportunity management.

The application automatically collects tender opportunities,
stores available source information, supports manual corrections,
manages shared favourites, tracks closing deadlines, records
submissions and generates PNG images for WhatsApp sharing.

**Start with [the updated setup and API guide](docs/START_HERE.md).** It includes the Windows commands, existing VPS settings, retention preview and combined endpoint examples. Keep the entire archive private.

## Technology Stack

- Python 3.11+
- Flask REST API
- SQLAlchemy ORM
- MySQL
- Waitress production server
- Argon2id password hashing
- Pillow image generation
- Swagger / OpenAPI
- Systemd background worker
- GitHub Actions CI/CD

## Project Structure

```text
tenderai/
├── .github/
│   └── workflows/
│       └── ci-cd.yml
├── app/
│   ├── adapters/
│   ├── services/
│   ├── api.py
│   ├── api_v2.py
│   ├── api_opportunities.py
│   ├── config.py
│   ├── db.py
│   ├── models.py
│   ├── models_v2.py
│   ├── main.py
│   └── cli.py
├── docs/
├── tests/
├── .env
├── .env.example
├── .gitignore
├── requirements.txt
├── requirements-dev.txt
├── setup_env.py
├── run.py
├── wsgi.py
└── README.md
```

## Documentation

- [Upgrade Guide](docs/UPGRADE.md)
- [API Integration](docs/API.md)
- [Opportunity Alert API](docs/OPPORTUNITY_API.md)
- [OpenAPI Specification](docs/openapi.json)
- [Source Configuration](docs/SOURCES.md)
- [Adding Tender Sources](docs/ADDING_SOURCE.md)
- [Engineering Notes](docs/ENGINEERING_NOTES.md)
- [MySQL Schema](docs/mysql_schema.sql)
- [Testing Report](docs/TEST_REPORT.md)

## Application Architecture

```text
Permitted tender sources
          |
          v
Automatic collection worker
          |
          v
Normalization and validation
          |
          v
MySQL original tender records
          |
          v
Manual overrides and workflow management
          |
          v
Authenticated REST API
          |
          v
Web / Android / Other authorized clients
```

Electrical eligibility is checked before persistence. Existing stored records are preserved until the configured retention rule applies. Dashboard filters work on stored data.

## Opportunity Alert Dashboard

The backend supports three primary dashboard sections.

### Opening

- Daily opportunities by default.
- Weekly opportunities.
- All opening dates.
- Automatically populated tender information.
- Manual correction of missing or incorrect information.
- Fit with company selection.
- Shared favourite action.
- Search and dynamic filters.

### Favourite

- Shared team shortlist.
- Opening and closing dates.
- Automatic time-left calculation.
- Type of work.
- Source.
- Authority or council.
- Province or state.
- Distance from CBD.
- Goes with company selection.
- Assigned person.
- Edit opportunity.
- Discard opportunity.
- Generate and download Share PNG.

### Closing Soon

- Opportunities closing within seven days by default.
- Opportunities closing above seven days.
- Opportunities with unknown closing dates.
- Optional inclusion of unshortlisted opportunities.
- Automatic deadline countdown.
- Assigned person management.
- Discard action.
- Mark as submitted.

### Submitted History

- Submitted opportunities.
- Submission date and responsible user.
- Assigned person.
- Submission notes.
- Editable outcome.
- Recorded submission snapshot.
- Original source information.
- Opportunity revision history.

### Discarded Archive

Authorized users can restore discarded opportunities until they expire under the retention rule. See the setup guide before running the worker.

## Automatic Fetching and Manual Overrides

The application follows this principle:

```text
Fetch automatically first.
Allow manual input when required.
Protect manual changes during future collections.
```

Editable fields include:

- Opportunity title
- Opening date and time
- Closing date and time
- Type of work
- Source display name
- Authority / Council
- Province / State
- Country
- Project location
- Project coordinates
- CBD reference
- Distance from CBD
- Fit with / Goes with
- Assigned person
- Description
- Tender reference
- Tender URL
- Specification document count
- Notes
- Status
- Submission date
- Submission notes
- Outcome

Automatically collected source information remains available
through the original fetched values.

Manual overrides are stored separately and are not overwritten
by subsequent automatic collection.

Users can reset supported fields to their original fetched
values.

Each edit requires the latest record version. Concurrent changes
return HTTP 409 so the client can reload and reconcile the data.

Internal identifiers, audit records and recorded submission
snapshots remain system-controlled.

## Dropdown Management

Reusable dropdown options include:

- Fit with / Goes with
- Type of work
- Source
- Authority / Council
- Province / State
- Assigned person
- Outcome

Users with editing permission can select existing options or
enter supported custom values.

Administrators can manage stored custom choices.

Changing dropdown choices does not retroactively modify
historical opportunity records.

## CBD Distance

GET and POST `/api/tenders/all` return the project state, the configured CBD,
the verified worksite and separate road distances and driving times in both directions.
The state selects the capital by default. Existing custom CBD references are respected.

| Direction | Display label | Kilometres | Minutes |
|---|---|---|---|
| Capital CBD to worksite | `route_from_cbd_label` | `distance_from_cbd_km` | `driving_duration_minutes` |
| Worksite to capital CBD | `route_to_cbd_label` | `distance_to_cbd_km` | `driving_duration_to_cbd_minutes` |

Check `route_status` and `route_to_cbd_status` separately. One-way streets can make the
two journeys different. Each uncached direction uses its own ORS request under the
same limits. Existing distance filters still use the outbound measurement.
The deployment workflow runs `python -m app.cli init` to add four nullable columns
to each tender table. The worker starts a fresh pass after the upgrade.

Collection resolves the site first. A page request checks OpenRouteService
for the selected journeys. A counts-only request skips routing.

| State | CBD Reference |
|---|---|
| NSW | Sydney |
| VIC | Melbourne |
| QLD | Brisbane |
| WA | Perth |
| SA | Adelaide |
| TAS | Hobart |
| NT | Darwin |
| ACT | Canberra |

The default origins are approximate civic reference points. Administrators can
change them under `/api/opportunities/settings`. A verified locality may use
a representative point. Check `location_precision` before relying on a distance
for estimating. For a custom CBD, supply its name and coordinates together.

### Fetch first, then process saved tenders

Scheduled batches, CLI fetch-all and the admin batch endpoint attempt each enabled
source and commit its eligible tenders independently. A database lease covers the
whole batch. When a source fails or is waiting to retry, other sources can still
finish. The main worker resumes after the batch, including after manual fetches.
The worker must be running. Open and favourite records can receive automatic
updates. Expired, discarded, submitted and manually protected sites are skipped.
The worker checks verified evidence before trying Gemini, then calculates both
directions for a single verified site. Unchanged inputs reuse valid results.

GET /api/worker/status shows enrichment_mode, processing_phase and site_refresh.
The site_refresh totals include calls and failures from completed worker slices and
can include NT mirrors. Source job counters show only the collection stage.
The CLI can report a failed exit code even when other sources saved notices.

### Enable the two optional services

1. Keep your private `.env` outside version control. Preserve any newer local
   settings when merging this update. Remove the obsolete
   `app/services/google_routes.py` from the deployed project.
2. Use your existing free-tier Gemini key for `GEMINI_API_KEY` and set
   `GEMINI_LOCATION_ENABLED=true`. Gemini suggests an Australian worksite
   from public tender text. The resolver independently checks it. Directly
   verifiable sites can be routed with Gemini disabled.
3. Request an OpenRouteService Standard key at [HeiGIT](https://account.heigit.org/).
   Put it in `ORS_API_KEY` and set `ORS_ENABLED=true`. Check the
   [account limits](https://account.heigit.org/info/plans) and use free-tier
   accounts for both services. Leave a key empty to disable that service.
   There is no Google Maps dependency or paid routing fallback.
4. Pause the API and workers, back up the database, run `python -m app.cli init` and then
   `python -m app.cli schema-status`. Restart the API and collection worker.
   Run the next scheduled collection or `python -m app.cli fetch-all` to
   process incoming tenders. An unchanged feed may wait for its next refresh.
5. Sign in at `/docs/` and request `GET /api/tenders/all?limit=5`.
   Check the fields in [the API guide](docs/API.md). Keep keys on the server.

### Usage limits and missing distances

| Setting | Default | Meaning |
|---|---:|---|
| GEMINI_MAX_CALLS_PER_RUN | 20 | Gemini attempts per collection run |
| ORS_MAX_CALLS_PER_RUN | 20 | Distinct driving requests per page or operation |
| ORS_MAX_CALLS_PER_MINUTE | 35 | Shared rolling 60-second limit |
| ORS_MAX_CALLS_PER_DAY | 1800 | Shared rolling 24-hour limit |
| ORS_TIMEOUT_SECONDS | 10 | Route request timeout and page time budget in seconds |
| ENRICH_AFTER_FETCH | true | Save first and enrich through the main worker. False restores the older inline mode. |
| ORS_CACHE_SECONDS | 86400 | Reuse saved routes up to this many seconds. Explicit settings take precedence. Zero disables automatic storage and reuse. |

These are application limits. They cannot account for another deployment using
the same key. Workers sharing a database reserve attempts in the settings table.
A quota response pauses new calls. Cached routes may still be available.
Pages can be shorter than requested. Follow `has_more` and `next_cursor`.

For manual distances, including zero, the response identifies the source as
`manual` and omits travel time. Unresolved, ambiguous or unavailable routes
return null metrics. The Silverwater office radius remains a separate
straight-line measurement. ORS receives each coordinate pair in travel order.
The main worker scans existing tenders after deployment and checks for new
collections, imports and policy changes. The pass runs in short batches and
resumes after restart. It refreshes unchanged data daily. Temporary failures
are retried on a later pass. It does not reset feed intervals or last-seen dates.
An authorised GET /api/worker/status returns site_refresh progress. Totals count
physical rows, including NT workflow mirrors. The `routed` and `routed_to_cbd`
totals count available outbound and return trips respectively.

The worker saves verified project sites and ORS results in the existing columns.
Results are reused only while the origin, site, routing options and configured
cache lifetime still match. In the default mode the API returns saved results
and never calls the routing service for a list, filter, detail or PNG request.
A missing verified worksite or a pending calculation produces null values.
An expired result can temporarily disappear until the next worker slice.
The worker checks for expiry and observes the existing provider limits.
Setting ORS_CACHE_SECONDS to zero disables worker route storage and reuse.
Manual site and distance overrides are protected. Counts-only requests do not
perform routing. The credentials and the configured call caps remain in force.

In GET and POST /api/tenders/all, location_issue explains missing site evidence.
A state alone does not supply a destination. route_is_locality_estimate indicates
a drive to a representative locality, not a specific property entrance. For a
locality only, an ORS worksite snap failure can trigger one budgeted retry
within 1 km of that locality point. This includes verified suburb centres.
Only a worksite-specific ORS 2010 response qualifies. Exact addresses, manual
points and CBD endpoints keep their original search radius. A 2009 response
means no connection was found. Neither case creates a straight-line fallback.
The worker counts terminal ORS 2009/2010 responses separately from unexpected
HTTP failures, skips duplicate misses by direction within a refresh pass, and
forgets these misses at completion. The next scheduled pass can try again.

Display `route_attribution` alongside the automatic distance and duration.
© openrouteservice.org by HeiGIT | Map data © OpenStreetMap contributors

## Authentication and Authorization

The application provides individual email/password accounts.

Features:

- Email and password login
- Short-lived opaque access tokens
- Rotating refresh tokens
- Logout
- User profile
- Change password
- Password recovery
- Account activation and deactivation
- Role-based permissions
- Authentication rate limiting
- Audit logging

Supported roles:

| Role | Access |
|---|---|
| super_admin | Full application administration |
| admin | Authorized administration and workflow |
| estimator | Opportunity editing and management |
| viewer | Read-only opportunity access |

Passwords are stored using Argon2id hashing.

Access token lifetime: 15 minutes.

Maximum session lifetime: 7 days.

Refresh tokens are single-use and rotate on successful refresh.
Refresh token reuse revokes the session.

Passwords must contain 15–128 characters.

No default account or password is shipped.

Existing V2 user accounts remain valid after migration.

Legacy API keys are optionally supported for existing
integrations. New Opportunity Alert APIs require individual
user access tokens and do not accept legacy shared keys.

Never expose database credentials or permanent API keys in
frontend or mobile application code.

## Local Development — Windows PowerShell

Existing project directory:

```powershell
cd G:\tenderai
```

Activate the existing virtual environment:

```powershell
.\.venv\Scripts\Activate.ps1
```

If a virtual environment does not exist:

```powershell
py -3.11 -m venv .venv

.\.venv\Scripts\Activate.ps1
```

Install dependencies:

```powershell
python -m pip install -r requirements-dev.txt

python -m pip check
```

Pillow is included in the root requirements file.

Keep the existing `.env` configuration.

For this installation, the local application uses the same
main MySQL database as the production VPS.

Do not replace `.env` with `.env.example`.

Do not create a separate application database unless explicitly
required.

Verify the database configuration without printing credentials:

```powershell
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue

Remove-Item Env:ENV_FILE -ErrorAction SilentlyContinue

python -c "from app.config import settings; u=settings().database_url; print('Engine:',u.drivername); print('Host:',u.host); print('Database:',u.database)"
```

Expected database:

```text
Engine: mysql+pymysql
Host: DB_HOST from the active environment
Database: DB_NAME from the active environment
```

## Database Migration

The Opportunity Alert upgrade extends the existing V2 schema
from 15 to 16 required tables.

New table:

```text
ti_v1_opportunities
```

The migration also:

- Adds a nullable actor column to tender history.
- Initializes Opportunity Alert settings.
- Imports existing personal favourites into the shared
  shortlist once.
- Repairs source collection counts.
- Preserves existing users and sessions.
- Preserves existing tender records and identifiers.
- Preserves existing source settings.

No database reset is required.

Because local development and production use the same MySQL
database, back up the main database and coordinate a maintenance
window before running migrations locally.

Stop the existing VPS API and worker during the migration.

Run locally:

```powershell
python -m app.cli init

python -m app.cli schema-status
```

Expected schema status:

```json
{
  "schema": "ready",
  "expected_tables": 16,
  "present_tables": 16,
  "missing_tables": [],
  "missing_columns": {},
  "missing_or_invalid_indexes": {}
}
```

Do not drop or truncate existing tables.

Do not manually import the complete SQL schema over an existing
production database.

Existing V2 services may be restarted after verifying schema
compatibility and completing the maintenance window.

## Run the Local Application

```powershell
python run.py
```

Local API:

```text
http://127.0.0.1:8080
```

Swagger:

```text
http://127.0.0.1:8080/docs/
```

Health check:

```text
http://127.0.0.1:8080/api/health
```

Production-style local execution:

```powershell
python -m app.cli serve
```

Do not start another local collection worker while the VPS worker
is managing the shared database.

## API Authentication

Login endpoint:

```http
POST /api/auth/login
Content-Type: application/json
```

Example request:

```json
{
  "email": "admin@example.com",
  "password": "your-private-password"
}
```

Use the returned `result.access_token`:

```http
Authorization: Bearer <access_token>
```

In Swagger, use Authorize with the UserToken security scheme.

Existing installations should use their current administrator
account.

To create an additional administrator when authorized:

```powershell
python -m app.cli create-user --email admin@example.com --name "TEC Administrator" --role super_admin
```

The command securely prompts for a password.

## Opportunity Alert API Endpoints

| Method | Endpoint |
|---|---|
| GET | /api/opportunities |
| POST | /api/opportunities |
| GET | /api/opportunities/{id} |
| PATCH | /api/opportunities/{id} |
| POST | /api/opportunities/{id}/workflow |
| GET | /api/opportunities/{id}/history |
| GET | /api/opportunities/{id}/share.png |
| GET | /api/opportunities/options |
| PUT | /api/opportunities/options/{field} |
| GET | /api/opportunities/settings |
| PATCH | /api/opportunities/settings |

All existing V2 APIs remain available.

The complete OpenAPI specification contains 60 API operations.

## Dashboard API Examples

```http
GET /api/opportunities?tab=opening
```

```http
GET /api/opportunities?tab=opening&period=weekly
```

```http
GET /api/opportunities?tab=opening&period=all
```

```http
GET /api/opportunities?tab=favourite
```

```http
GET /api/opportunities?tab=closing_soon
```

```http
GET /api/opportunities?tab=closing_soon&period=above
```

```http
GET /api/opportunities?tab=closing_soon&period=unknown
```

```http
GET /api/opportunities?tab=closing_soon&shortlisted_only=false
```

```http
GET /api/opportunities?tab=submitted
```

```http
GET /api/opportunities?tab=discarded
```

```http
GET /api/opportunities?tab=all
```

## Dynamic Filtering

Supported opportunity filters include:

- q
- state
- source
- type_of_work
- fit_with
- assigned_person
- status
- current_only
- electrical_only
- opening_from
- opening_to
- days
- radius_enabled
- max_distance_km
- include_unknown_distance
- sort
- limit
- cursor

Examples:

```http
GET /api/opportunities?tab=all&state=NSW
```

```http
GET /api/opportunities?tab=opening&period=all&q=electrical
```

```http
GET /api/opportunities?tab=all&max_distance_km=100
```

```http
GET /api/opportunities?tab=all&radius_enabled=false
```

The new opportunity dashboard does not apply a mandatory
25 km, NSW or electrical restriction by default.

## Edit Opportunity

```http
PATCH /api/opportunities/123
```

Example:

```json
{
  "version": 0,
  "fields": {
    "type_of_work": "Electrical installation",
    "organisation": "Verified council",
    "fit_with": "TEC",
    "assigned_person": "Project Estimator",
    "state": "NSW",
    "distance_from_cbd_km": 25.5,
    "notes": "Review tender specification"
  }
}
```

Use the current version returned by the detail API.

Reset a manually overridden field:

```json
{
  "version": 1,
  "reset": [
    "type_of_work"
  ]
}
```

## Workflow Management

```http
POST /api/opportunities/123/workflow
```

Example:

```json
{
  "version": 2,
  "workflow": "favourite"
}
```

Supported workflow actions:

- opening
- favourite
- discarded
- submitted
- restore

Closing Soon is a filtered dashboard view, not a separate
persisted workflow status.

Favourite and Closing Soon may contain the same opportunity.

Submitted and discarded opportunities are excluded from
active dashboard sections.

## Share PNG

```http
GET /api/opportunities/123/share.png
```

The endpoint returns authenticated PNG image bytes.

Features:

- 1080px image width.
- Dynamic image height.
- Opportunity title and reference.
- Opening and closing dates.
- Time remaining.
- Authority and source.
- Type of work.
- Province / State.
- CBD distance.
- Fit with company.
- Assigned person.
- Workflow and submission status.
- Bounded excerpts of description and notes.

The image uses the latest saved effective opportunity values.

The frontend can download the PNG or pass it to the native
mobile sharing interface.

WhatsApp direct sharing requires frontend integration.
The backend does not automatically send WhatsApp messages.

PNG generation is rate limited and does not store images
in the public website directory.

## Tender Details and Documents

Existing detail endpoints:

```http
GET /api/tenders/{id}
GET /api/tenders/{id}/documents
GET /api/tenders/{id}/history
```

Opportunity details:

```http
GET /api/opportunities/{id}
```

These endpoints provide saved descriptions, available document
metadata, source links, location evidence, manual supplements
and missing-information indicators.

Additional authorized tender details can be saved through:

```http
PATCH /api/tenders/{id}/details
```

Private provider documents require authorized access and an
approved integration. The application does not bypass provider
authentication or access restrictions.

## Infinite Scroll

List APIs use cursor-based pagination.

Response structure:

```json
{
  "status_code": 200,
  "message": "OK",
  "count": 25,
  "has_more": true,
  "next_cursor": "opaque-cursor",
  "results": []
}
```

Frontend requirements:

- Load initial records.
- Request the next cursor when reaching the end.
- Append without duplicating IDs.
- Prevent concurrent duplicate requests.
- Reset the cursor when filters change.
- Stop only when has_more is false.
- Continue requesting when an empty page has has_more=true.
- Display loading, empty and error states.

## Automatic Collection Worker

The production worker runs continuously through systemd.

Current default configuration:

| Setting | Value |
|---|---|
| Worker polling | 10 seconds |
| Daily collection | 14:00 Asia/Dhaka |
| VendorPanel minimum interval | 3600 seconds |
| Retry delay | 300 seconds |
| Collection lease | 900 seconds |
| Collection budget | 180 seconds |

Features:

- Automatic source collection.
- Source-level leases.
- Duplicate prevention.
- Adaptive failure backoff.
- Retry-After handling.
- Conditional HTTP requests where supported.
- Persistent location caching.
- Worker heartbeat.
- Collection history.
- Tender revision history.
- Correct retained-record collection counts.

The source count represents all retained unique records from
the latest complete successful collection, rather than only
the previous office-filtered matches.

## Supported Sources

See [collection and access](docs/SOURCE_UPDATE.md) for all ten unique sources. Saved source overrides take precedence. See [START_HERE](docs/START_HERE.md) for filtering and collection limits.

## Testing

Run:

```powershell
python -m pytest -q
```

Latest reported local test result:

```text
93 passed
1 skipped
0 failed
```

The optional MySQL integration test requires an isolated,
disposable local tender_test database.

Never configure TEST_MYSQL_URL with the main production
database. The integration test performs schema cleanup.

Automated tests use isolated fixtures and do not fetch live
VendorPanel data.

GitHub Actions provides a disposable MySQL service for
integration testing.

The upgraded live MySQL migration and final production
deployment remain to be verified.

## Production Configuration

| Component | Value |
|---|---|
| Domain | tenderai.ampecportal.com |
| Database | DB_NAME from the active environment |
| Deployment branch | master |
| Python | 3.11 |
| API server | Waitress |
| Internal port | 18080 |
| Process manager | systemd |

Application directory:

```text
/home/ampecportal/tenderai.ampecportal.com
```

Protected production configuration:

```text
/home/ampecportal/.tender-api.env
```

Services:

```text
tender-api.service
tender-worker.service
```

The existing Apache reverse proxy and VPS bootstrap
configuration remain unchanged.

## GitHub CI/CD

Every push to master triggers automatic testing and deployment.

Deployment sequence:

1. Checkout source code.
2. Check repository security.
3. Install Python dependencies.
4. Run automated tests.
5. Run isolated MySQL integration tests.
6. Package the application.
7. Upload to the existing VPS directory.
8. Stop the API and worker.
9. Install production dependencies.
10. Verify PNG generation.
11. Migrate the existing MySQL database.
12. Verify the database schema.
13. Start the API and worker.
14. Verify API health.
15. Verify Opportunity Alert API definitions and security.
16. Verify public HTTPS access.
17. Report deployment result.

Application-file rollback is available for ordinary deployment
failures.

Application rollback does not reverse database migrations.

## Deployment Commands

Only deploy after successful local verification and approval.

```powershell
git status

git ls-files -- .env

git add app docs tests

git add requirements.txt requirements-dev.txt

git add .env.example README.md

git add .github/workflows/ci-cd.yml

git commit -m "Upgrade TEC Opportunity Alert workflow"

git push origin master
```

The `.env` tracking check must return no output.

Do not commit `.env`, private SSH keys, local virtual
environments or database backup files.

## Production Verification

Health:

```text
https://tenderai.ampecportal.com/api/health
```

Swagger:

```text
https://tenderai.ampecportal.com/docs/
```

Expected health properties:

```json
{
  "message": "OK",
  "result": {
    "api_version": "2.0.0",
    "database": "connected",
    "schema": "ready",
    "opportunity_workflow": true
  },
  "status_code": 200
}
```

The API version remains 2.0.0 for compatibility with
existing integrations.

Check services through WHM:

```bash
systemctl is-active tender-api.service tender-worker.service

journalctl -u tender-worker.service -n 40 --no-pager
```

## Security Rules

- Keep production credentials outside the public directory.
- Use HTTPS for production API requests.
- Use individual user access tokens.
- Do not embed shared API keys in frontend source code.
- Do not expose raw provider responses publicly.
- Rotate exposed database passwords and API keys.
- Back up MySQL before migrations.
- Never run destructive integration tests against production.
- Do not run duplicate collection workers.
- Maintain server and application audit logs.
- Verify provider permissions before increasing collection frequency.

## Implementation Boundaries

The backend includes Opportunity Alert workflow APIs,
authentication, editable information, CBD distance,
shared favourites, submission history and PNG generation.

The graphical glass-design dashboard, responsive frontend
components and native Android sharing interfaces must be
implemented by the frontend or mobile application.

Private provider specification downloads, additional provider
integrations and SMTP delivery require their respective
approved integrations and configuration.

## Project

TEC Opportunity Alert

Ampec & Total Electrical Connection
### VendorPanel marketplace selection

The daily VPS job reads the public VendorPanel RSS feed and selects open notices
in either **Electronic Components & Supplies** or **Engineer, Research, Tech services**.
It matches complete category names across all organisations and regions. A notice on
both lists counts once. Electrical and keyword preferences do not restrict this
selection. The electrical flag still describes each notice. All other providers
retain their own filters. The existing worker performs location and route enrichment
after collection.

Use the Opening tab with all publication dates for the full active list.
Existing off-list rows stay in storage and saved favourites remain accessible.
The read-only sources API shows the deployed policy and the last successful
collection's per-list counts, exclusions and unique retained count. Per-list
counts can overlap. The total changes when notices open or close.
