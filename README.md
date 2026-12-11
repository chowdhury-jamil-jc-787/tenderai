# TEC Opportunity Alert — Tender API V2

A production-oriented Flask, SQLAlchemy and MySQL REST
backend for Ampec and TEC opportunity management.

The application automatically collects tender opportunities,
stores available source information, supports manual corrections,
manages shared favourites, tracks closing deadlines, records
submissions and generates PNG images for WhatsApp sharing.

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

Collection and dashboard filtering are independent.

All valid records are stored before applying user filters.
Distance, state, category and electrical relevance do not
permanently restrict collected records.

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

Discarded opportunities are archived rather than permanently
deleted. Authorized users can restore them.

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

Opportunity Alert calculates straight-line distance from the
verified project location to a configurable city-centre reference.

Default reference locations:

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

CBD names and coordinates can be managed by administrators
or overridden for individual opportunities.

The references are approximate city-centre locations rather
than formal CBD boundaries.

Unknown project locations return an unknown distance instead
of an invented value.

Automatic location resolution remains NSW-focused.
Interstate and ambiguous locations may require manual input.

The original Silverwater office distance remains available
separately for legacy tender APIs.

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
Host: server-618351.ampectech.com
Database: ampecportal_tenderai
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
| VendorPanel collection | 3600 seconds |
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

## One-Minute Collection

One-minute collection is technically supported.

The provider's permitted minimum remains 3600 seconds until
permission for a faster interval is confirmed.

After approval, update the protected configuration:

```ini
VENDORPANEL_MIN_INTERVAL_SECONDS=60
```

Reload the application and worker through deployment.

Then configure the source:

```http
PATCH /api/sources/vendorpanel
```

```json
{
  "interval_seconds": 60
}
```

Actual collection timing remains subject to provider limits,
request duration, leases and failure backoff.

No additional cron job is required.

## Supported Sources

VendorPanel is currently enabled.

Other registered providers remain disabled until supported
and permitted source integrations are verified:

- AusTender
- NT Tenders
- Buying for Victoria
- SA Tenders
- Tenders WA
- QTenders
- Tasmania Tenders
- 360 Providers
- SL360
- TenderLink Tamworth

## Testing

Run:

```powershell
python -m pytest -q
```

Latest reported local test result:

```text
60 passed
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
| Database | ampecportal_tenderai |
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