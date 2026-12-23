# TenderAI source update

The main worker uses the configured schedule, source leases, quotas and saved overrides.
The supplied catalogue registers 11 labels for 10 unique portals. The 360 Providers entry
is an alias of SL360. Existing configured adapters and saved disable switches take precedence.
Legacy endpoint-free placeholders for the recognised portals are upgraded at settings load.
No new scheduler or database migration is required.

## What changes

- An open tender is kept regardless of publication age. All dates can include undated notices.
  A selected date range continues to restrict publication dates. The existing 10-day retention
  setting now allows at least 10 days after the deadline. Missing deadlines, favourites,
  manual opportunities, team extensions and existing QLD exemptions are protected.
- Next scheduled reads can restore eligible notices that are still offered by providers.
  Missing historical revisions and notices no longer in a feed require backups.
  WA exposes a weekly list. VIC, QLD and NT still use the configured category searches.
- The matcher checks descriptions, categories and titles for trade terms including
  HV/LV work, switchboards, lighting, solar, BESS, cabling, EV charging and electricity supply.
  This is a relevance filter. It cannot determine bid suitability or read unpublished scope.
  TAS inspects up to 16 verified descriptions within the existing worker budget.
- No new paid service or changes to the Gemini and OpenRouteService settings are required.

## Check collection

Use GET /api/sources with existing authentication or run python -m app.cli sources.
For each site compare last_attempt_at, last_error and last_success_at. The fields last_received,
last_non_electrical, last_new, last_updated, last_verified_locations and last_count describe the
last full successful run where available. A later failure can coexist with those counts.
Missing run data appears as null. last_count is the retained count in that run. It may differ from
the total currently visible via GET or POST /api/tenders/all, including older records. Set tab=all.
Unknown worksites keep a null driving distance until a valid route is available.

## SA, SL360 and Tamworth

- SA current tenders can require a supplier account. Only if your organisation is authorised
  to automate this account and process the notices, set SA_TENDERS_USERNAME and
  SA_TENDERS_PASSWORD in the server's private /home/ampecportal/.tender-api.env and restart
  tender-worker.service and tender-api.service. Do not put credentials in Git or chat.
  The adapter uses the standard SA supplier form. SSO, MFA or a changed results page may
  require an approved export. Authenticated pages are never saved as HTML.
- SL360 reads the public request list in a fresh Playwright session. Deployment attempts
  to install Chromium headless shell for the service user. The host needs supported browser
  libraries and sandbox support. A manual installation, if necessary, uses
  `python -m playwright install chromium --only-shell` as the worker account in the app venv.
  Only public requests are read. No private documents or personal accounts are accessed.
- Tamworth reads the public notice summaries and AET deadlines. Portal denials are recorded
  as failures. A job cannot import records through an access challenge.
- Use /api/sources and /api/jobs to check last_error, last_success_at, last_collection_method,
  last_received, last_non_electrical, last_expired_skipped and last_retained. The daily worker
  starts at 14:00 Dhaka when DAILY_COLLECTION=true. Respect retry delays. A scheduled reader
  still needs a successful run and matching notices for its count to increase.

## Approved export fallback

Use only public notice information you have permission to import and process with the configured
location services. Do not include restricted material, passwords, personal information or signed URLs.

Copy docs/tender_notices_template.csv outside the Git repository, fill it and save as UTF-8 CSV.
You can combine all three portals in one file. Supply one row per notice.

| Column | How to fill it |
| --- | --- |
| source_id | sa_tenders, sl360 or tenderlink_tamworth. The providers360 alias maps to sl360. |
| reference_no, title | Required. Keep the original reference number stable. |
| external_id | Stable portal ID. Defaults to reference_no. Supply it from the first import if buyers reuse reference numbers. |
| state, location | Australian state abbreviation and worksite. Leave unknowns blank. |
| closing_at, published_at | YYYY-MM-DD or DD/MM/YYYY. Include the time when known. For SL360 give the local UTC offset with a time, for example 2027-03-10T14:30:00+08:00. SA uses Adelaide, Tamworth uses Sydney. |
| organisation, description, categories | Optional public information. Separate categories with a vertical bar. |
| status, tender_url | Blank status means open. Only use a permanent public HTTPS link for the portal or leave it blank. |

Run from the project root using the virtual environment connected to the intended database.
On Windows you can also drag the completed CSV onto import_notices.cmd. It checks the file then imports it.
Keep the CSV outside the repository. The validation command does not contact the database.

    python -m app.cli import-notices "C:\Temp\notices.csv" --check
    python -m app.cli import-notices "C:\Temp\notices.csv"

For unattended ingestion, an authorised export process can place completed template-format CSV files
in the main worker account's private ~/.tenderai-inbox directory outside the site. On the described VPS
the folder would be /home/ampecportal/.tenderai-inbox under the ampecportal account. Create it only if
needed, owned by the service user, mode 0700. Write with a .part extension, then rename to .csv when
complete. The worker checks every minute for one file at least 30 seconds old. No folder means no work.
Processed files stay private with .done or .failed suffixes. Remove old files according to your retention
needs. After a worker interruption check for a .processing file. Review the job history before replaying.
All rows are validated before writing. Commits are per portal. Fix failures and replay with the same
identifiers to update existing records. The electrical rules and closing-date retention still apply.
Imports are marked authorised_csv and can count as the latest run for the day.
