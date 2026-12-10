# Tender API V1

API-first tender collection for an existing or future application. **Backend only.** Python 3.12+, Flask, SQLAlchemy, MySQL, HTTPX and locally bundled interactive Swagger UI. No HTML page scraping, browser login, AI, Redis or Celery.

## 1. What is included

- Two identified official structured public feeds: VendorPanel and AusTender (RSS). Nine other entries from the supplied source list are deferred because a suitable public current-tender API could not be verified. See [source research](docs/SOURCES.md).
- Common RSS/Atom parser, source-specific metadata mapping, reusable declarative JSON GET adapter for documented future APIs.
- Configurable filters, stable source-scoped IDs, content hashes, batch database writes, transaction rollback, run history and bounded retry scheduling.
- MySQL-backed GET API with search, state/category/date/status filters and keyset pagination; all reads come from storage, never upstream HTTP requests.
- Manual synchronous fetch by CLI or authenticated POST, independent dry-run probes, optional single-process scheduler.
- Read/admin API keys; Swagger UI; all deployment values in `.env`.

**Important:** official endpoint existence was verified from provider publications. Live XML could not be downloaded in the build environment; the earlier user test returned HTTP 200 for VendorPanel, which does not prove the response is XML or complete. Both adapters require the included live probes. Some fields are absent in RSS and remain null; no fabricated tender details or counts. A current listing is not proof a particular tender remains open. No old prototype files or credentials are included.

## 2. Windows setup (PowerShell)

Extract the ZIP, open `tender-api-v1` in VS Code and run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python setup_env.py
```

If activation is blocked, use `Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned` first. Use an available Python 3.12 or 3.13 installation (e.g. `py -3.13`). `setup_env.py` creates `.env` with two unique random API keys, without overwriting an existing file. Edit `.env`:

```dotenv
DB_HOST=your_mysql_host
DB_PORT=3306
DB_NAME=your_existing_database
DB_USER=your_mysql_user
DB_PASSWORD='your_password'
DATABASE_URL=
```

Use your exact cPanel-prefixed database and username. Set a newly rotated password; never share your actual `.env`. The MySQL user needs privileges for creating and writing the three V1 tables. On an unmanaged MySQL server, create the database first; for cPanel, use Manage My Databases and assign the user. Enable authorized remote MySQL access if connecting from Windows. A 1044 error means database access/name is wrong; 1045 means authentication; 2003 means connection failure.

### Probe both sources independently (no DB connection)

```powershell
python -m app.cli probe vendorpanel --save
python -m app.cli probe austender --save
```

Inspect `received`, `unique`, `selected`, `field_coverage`, `sample` and `warnings`. `--save` writes original response bodies into `probe-output/<source>/page-001.xml` (even if parsing fails). It does not save tenders or runs in MySQL. A valid empty feed is reported as empty; the count is not represented as verified coverage. Do not assume 200 means usable XML.

### Initialize and fetch

```powershell
python -m app.cli init
python -m app.cli fetch vendorpanel
python -m app.cli fetch austender
python -m app.cli stats
```

`init` is idempotent and creates **ti_v1_sources**, **ti_v1_tenders**, **ti_v1_fetch_runs**. These deliberately distinct table names allow you to reuse your existing database without dropping or rewriting old prototype tables. It does not create the MySQL database itself. Schema creation is sufficient for this fresh V1; future schema changes should use reviewed migrations rather than `create_all` as a migration tool.

`fetch` is synchronous. It prints a run ID and committed counts on success; nonzero exit code on failure. Running a second time should insert no duplicates. Use `fetch-all` to run both feeds sequentially. No worker is needed for manual collection. To see run history:

```powershell
python -m app.cli jobs --limit 10
python -m app.cli jobs --source vendorpanel
python -m app.cli job 1
```

### Start the backend

```powershell
python run.py
```

Open <http://127.0.0.1:8080/docs/>. Test `/api/health`, then click **Authorize** and paste the `API_ADMIN_KEY` or `API_READ_KEY` from your own `.env`, without `Bearer`. Use `GET /api/tenders` to view MySQL records. Admin-only `POST /api/sources/{source_id}/test` and `/fetch` run synchronously. Prefer the CLI for long-running external requests, especially behind a proxy with an HTTP timeout. Swagger's API key persistence is disabled.

### Optional automatic fetching

After manual collection works, open another terminal, activate the same virtual environment, then:

```powershell
python -m app.cli worker
```

The worker checks due enabled sources every `SCHEDULER_POLL_SECONDS` (default 30). Each source has its own `interval_seconds` (default 3600). It runs serially to minimize cPanel connections. The same source cannot be claimed concurrently by a manual fetch and scheduler on MySQL. A crashed run can recover after the lease expires (default 900 seconds); a failed run is retried when due (default 300 seconds, or provider Retry-After if longer). No infinite automatic immediate retries. Stop with Ctrl+C. Restart processes after changing `.env`.

For a persistent WSGI server use `python -m app.cli serve` (Waitress). Deploy behind HTTPS and restrict administrative APIs to trusted callers. Do not use Flask's development server for production. Deploy the optional scheduler as a supervised separate process; shared cPanel may not allow persistent workers, so use scheduled CLI execution if permitted. If using cPanel cron instead of worker, run `python -m app.cli fetch-all` at your desired interval (this command intentionally does not check due time).

## 3. Collection filters

Edit `.env` and restart processes. Blank means no filter; begin blank to validate full available feeds.

```dotenv
COLLECT_KEYWORDS=electrical,lighting,switchboard,power distribution
COLLECT_STATES=NSW,VIC,QLD
COLLECT_CATEGORIES=
COLLECT_STATUSES=open
COLLECT_INCLUDE_UNKNOWN=true
```

Keywords are case-insensitive substring OR matches across title/description/buyer/reference/categories; different filter types are AND. State codes and categories are strict when supplied; `COLLECT_INCLUDE_UNKNOWN=true` preserves unknown state/category/status rather than discarding incomplete RSS entries. This setting does not override a known mismatching value or a failed keyword match. Setting it false drops unknown values for active filters. The two identified RSS feeds have no verified remote filter parameters beyond VendorPanel's `mode=all`; these filters operate on received structured records before writing to MySQL. For future documented JSON APIs, upstream query parameters are supported in `source.options.params`. Existing saved records are not deleted when filters change. Use GET filters to view historical records or `current_only=true` for the latest successful selected collection.

### GET API example

```http
GET /api/tenders?status=open&current_only=true&q=electrical&state=NSW&limit=50
Authorization: Bearer YOUR_READ_KEY
```

A response contains `status_code`, `message`, `count` (this page), `has_more`, `next_cursor` and `results`. Send the same filters with `cursor=next_cursor` for the next page; restart cursor when filters change. See [API contract](docs/API.md).

Unknown categories and states cannot satisfy an exact GET filter. Source-specific available metadata is not guaranteed; filter by title keywords first when inspecting sparse feeds.

## 4. Architecture

```text
.env / Source definitions
         |
         v
  RSS / Atom / JSON adapters     (public HTTPS endpoints only)
         |
   normalize + deduplicate + collection filters
         |
  acquire source lease -> fetch outside DB transaction
         |
  batch writes + final run status in one DB transaction
         |
        MySQL  <---- read-only Flask GET endpoints
```

Source IDs and SHA-256 identity hashes form a database unique key. An explicit external identifier takes precedence, then a canonical link, then buyer/reference. Identifiers are source-scoped; overlapping notices from different providers stay separate. If conflicting versions of an identity appear in a single response, the run fails without partial writes. Hash comparison avoids unnecessary normalized content writes, while timestamps track reappearance. Bulk inserts/updates and bounded lookup batches minimize per-record round trips. All data writes and successful source/run status are committed atomically. No DB transaction is held during network collection. Lease fencing prevents stale workers from applying results after a newer run has claimed a source. A hard-killed process or disconnected failure write can remain running until its lease expires; recovery occurs on next claim.

Stored `status` is the source's status or configured feed default. Effective `closed` is computed from a known deadline; date-only closes conservatively after that local date. Timezone-naive deadlines use the source's configured timezone and are marked `assumed_timezone`; ambiguous or invalid dates remain unknown. Never infer a precise timestamp from an unparseable field. Missing feed entries are **not** automatically marked closed, because complete coverage is unverified. `seen_in_latest_collection` compares run IDs; a failed fetch does not advance the successful run. Inspect source `last_success_at` to understand freshness. Keyword filters are not AI relevance scoring. Source-specific labels are best-effort until raw production feeds are inspected. Original feed fields are preserved for debugging.

The DB's substring search is simple and appropriate for initial volumes; it can scan large result sets. Add and benchmark a FULLTEXT strategy only when actual dataset growth warrants it. Cursor reads avoid large OFFSET scans. `GET /api/tenders/stats` uses count aggregations and is intended for summaries, not per-row calls. No frontend, private tender fetching, documents downloading, AI, awarded-contract ingestion or browser automation in V1.

## 5. Add a public API later

See [adding sources](docs/ADDING_SOURCE.md). The code never attempts guessed private endpoints. A new source needs a provider-documented public structured endpoint and confirmed field mappings. Source config changes require `python -m app.cli sync-sources` and process restart; changes affecting collection filters can change the latest collection's scope.

## 6. Tests and limitations

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Build environment results: 25 passed, 1 Flask-dependent module skipped (two test cases). Python compilation and MySQL table/index DDL compilation succeeded. Tests use synthetic feeds, HTTP mocks and SQLite. Live MySQL locking, actual upstream payloads, Flask/Swagger runtime and deployment have not been verified here; installation of missing Flask/PyMySQL/Swagger packages was unavailable. Do not confuse SQLite test success with MySQL load testing. The DNS allowlist and public IP check are safeguards for trusted operator-configured endpoints, not a complete DNS-rebinding defense. HTTPX timeout and budget checks bound typical network behavior but are not a strict OS deadline. Do not expose source configuration controls to untrusted users. Live acceptance is the two probe commands, MySQL init, fetch twice, health and Swagger GET test above.

Source attribution: the AusTender data source is Department of Finance, licensed under Creative Commons Attribution 3.0 Australia; keep the attribution visible if redistributing it. Review VendorPanel and other provider terms before automated use or redistribution. The uploaded workbook's login details are not used by this project.
