# Tender Mate worksite and portal update

Run the installer with the project Python in the root of the TenderAI master checkout.
The expected starting version is 2d4aa38. The patch verifies file hashes and handles Windows line endings.

```powershell
cd G:\tenderai
$tool = "$HOME\Downloads\update_tender_sites_portals.py"
.\.venv\Scripts\python.exe $tool --check
.\.venv\Scripts\python.exe $tool --publish
```

Without flags the installer applies locally. It backs up changed files under
`$HOME\.tenderai-backups` and leaves the private environment alone.
Wait for GitHub Actions to deploy, then run the following command.

```powershell
.\.venv\Scripts\python.exe $tool --status
```

## Reading results

The version change schedules another worker pass for eligible stored notices.
It also covers subsequent imports and new notices. Wait for a completed refresh
with the reviewed_localities counter. Automatic portal checks still use the normal
schedule, source intervals and backoff. A successful deployment does not confirm
portal access. Check each last success time and collection method after the next run.

The opening-tab report counts each combined record once. Read-key results exclude
private edits. Worker counters can include NT mirrors and other workflows.
A location with GeoNames provenance represents a locality or venue. It is not an
entrance survey. Check location_source, location_precision, route_is_locality_estimate,
route_status and distance_from_cbd_km on POST /api/tenders/all.
Only actual ORS routes supply automatic road distances. The reverse journey is
calculated independently. Provider limits, road access and network failures can
leave either distance empty. The office radius measurement is a separate field.

The team origin settings remain unchanged. Check that NSW has AMPEC Office
(Silverwater) selected. Missing, conflicting, offshore, panel and multiple-site
notices may have only a state. Use a confirmed site from the tender documents
when correcting an opportunity. Existing manual locations and distances are protected.
Do not treat a supplier's postal address, briefing venue or network centre as the worksite.

## Three portal readers

- WA uses the official weekly menu, session and referring page. A blocked landing
  page or weekly table is reported separately. The weekly listing covers recent
  releases. It does not supply an archive of all open notices.
- SA uses the normal supplier form. If authorised, configure SA_TENDERS_USERNAME
  and SA_TENDERS_PASSWORD only in the private server environment used by the worker
  and API. Restart both services after changing that file. Account restrictions,
  additional sign-in steps and changes to the listing layout may require an export.
- Tamworth parses the current public TenderLink listing. A browser check or access
  denial leaves the prior notices intact. It is never recorded as a zero-notice feed.

## Optional fallback for permitted public notices

Use only notice data you may store and process with the configured location providers.
Do not upload restricted tender materials, login forms, session files or credentials.
Save complete rendered listing HTML with names wa.html, tamworth.html or sa-1.html,
sa-2.html and so on. Supply all SA pages together. A challenge page cannot be imported.
Alternatively use one UTF-8 CSV with the columns in docs/tender_notices_template.csv.
WA needs an external_id containing the numeric portal ID or a permanent WA detail URL.
Use the portal's exact reference and title. Every uploaded notice must be open with a
future closing date. The local preview reads these files without signing in.

```powershell
.\.venv\Scripts\python.exe $tool --preview-files "$HOME\Downloads\wa.html" "$HOME\Downloads\tamworth.html"
.\.venv\Scripts\python.exe $tool --import-files "$HOME\Downloads\wa.html" "$HOME\Downloads\tamworth.html"
```

Remove any filenames you do not have. Use your Tender Mate admin sign-in at the
hidden password prompt. The import sends extracted notice columns or the validated
CSV to POST /api/sources/notice-import. The request limit is 64 KiB including JSON.
Use separate portals or smaller CSV batches if necessary. Each source commits
independently. Check job history after a timeout or partial failure.
Stable IDs allow repeated imports. The normal electrical filter applies.
An import success does not prove direct collection works.

The optional existing private worker inbox (~/.tenderai-inbox, worker-owned with
mode 0700) also accepts a complete single-file listing. Keep this outside the
web root. Use CSV for multi-page SA. Files are renamed after processing.
Remove saved HTML and processed copies securely when no longer needed.

## Locality evidence

The place associations in app/services/reviewed_places.py require a matching
issuer and project phrase. They contain no customer record IDs or saved route
lengths. Coordinates are selected from the [GeoNames AU extract](https://download.geonames.org/export/dump/AU.zip)
on 23 December 2026, adapted to Australian state codes and project names.
Credit [GeoNames](https://www.geonames.org/) under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Each entry retains
its GeoNames identifier. Display the returned attribution with estimates.
Reference checks include the [Townsville park project](https://haveyoursay.townsville.qld.gov.au/focus-park),
[RAAF Base Pearce](https://www.airforce.gov.au/about-us/bases/raaf-base-pearce),
[Western Plains Cultural Centre](https://www.westernplainsculturalcentre.org/) and
[Whitsunday Coast Airport](https://www.whitsundaycoastairport.com.au/Site-Footer/Footer-Widgets/Location).
