# TenderAI source update

The main worker uses the existing schedule, quotas, source leases, retention and admin overrides.
Only old endpoint-free Queensland and Tasmania placeholders become active. A configured adapter
with enabled=false stays disabled. The private environment and saved filters stay in place.
WA opens the official New This Week menu before collecting listings. An access denial is recorded
as a failed run and the normal backoff applies. The worker keeps earlier data subject to retention.

## Check collection

Use GET /api/sources with existing authentication or run python -m app.cli sources.
For each site compare last_attempt_at, last_error and last_success_at. The fields last_received,
last_non_electrical, last_new, last_updated, last_verified_locations and last_count describe the
last full successful run where available. A later failure can coexist with those counts.
Missing run data appears as null. last_count is the retained count in that run. It may differ from
the total currently visible via GET or POST /api/tenders/all, including older records. Set tab=all.
Unknown worksites keep a null driving distance until a valid route is available.

## SA, SL360 and Tamworth

These are import-only unless an approved feed has been separately configured.
Use only public notice information you have permission to import and process with the configured
location services. Do not include restricted material, passwords, personal information or signed URLs.
The backend never signs into those websites. It does not subscribe to alerts or read mail.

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
identifiers to update existing records. The electrical rules and release-date retention still apply.
No manual upload marks a scheduled source as successfully fetched.
