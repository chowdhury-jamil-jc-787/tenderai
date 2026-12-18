> **Current version** — [Start here](START_HERE.md) covers the five enabled websites, updated collection policy, mobile API and retention. It supersedes conflicting examples in this earlier reference.

# Opportunity Alert — backend integration (stage 1)

Based on the supplied Opportunity Alert requirements: Opening, Favourite, Closing Soon, Submitted History, and editable business information. This stage contains only `app/`, `docs/`, and `tests/`. It adds backend APIs; it does not deliver a graphical web or Android app. The frontend must use the new opportunity routes for the shared workflow.

## 1. Authentication and permissions

`POST /api/auth/login` accepts email and password. Use `result.access_token` as `Authorization: Bearer <token>`; the existing refresh/logout/profile endpoints remain unchanged. The new opportunity routes require an individual user token; legacy integration keys are not accepted. Viewers can read details, dropdown choices, history and PNGs. Estimators, admins and super admins can create and edit shared opportunities and change workflow. Admins and super admins can additionally manage dropdown choices, CBD references and dashboard timezone. Existing personal `/api/favourites` endpoints remain independent and are not a substitute for the new shared workflow.

## 2. Dashboard requests

| Tab | GET `/api/opportunities` query | Behaviour |
|---|---|---|
| Opening | `?tab=opening` | Daily (today in dashboard timezone), current feed, open/unknown status, unshortlisted |
| Opening weekly | `?tab=opening&period=weekly` | Today and previous six calendar days |
| All open dates | `?tab=opening&period=all` | Current open/unknown unshortlisted records regardless of opening date |
| Favourite | `?tab=favourite` | Team shortlist, including opportunities missing from the current feed or past deadline |
| Closing Soon | `?tab=closing_soon` | Shortlisted, open/unknown, closing in the next seven 24-hour periods; nearest deadline first |
| Above seven days | `?tab=closing_soon&period=above` | Shortlisted future deadlines greater than seven days away |
| Missing closing dates | `?tab=closing_soon&period=unknown` | Shortlisted opportunities with unknown deadlines |
| Include unshortlisted | `?tab=closing_soon&shortlisted_only=false` | Include open workflow items in Closing Soon |
| Submitted History | `?tab=submitted` | Submitted records, even after the original feed changes |
| Discarded | `?tab=discarded` | Archived, restorable opportunities |
| Everything | `?tab=all` | All stored opportunities, independent of tab status or current feed membership |

Additional query parameters: `q`, `state`, `source`, `type_of_work`, `fit_with`, `assigned_person`, `status`, `current_only`, `electrical_only`, `opening_from`, `opening_to`, `days` (1–365, default 7), `max_distance_km`, `radius_enabled`, `include_unknown_distance`, `sort` (`newest` or `closing`), `limit`, `cursor`. Omit a filter to leave it unrestricted; `radius_enabled=false` disables the CBD radius even if a maximum is supplied. No 25 km, state or electrical restriction is applied by default to the new dashboard. Electrical-only uses the fetched relevance classifier; work type is separately editable. Exact string filters are case-insensitive; search and work type use case-insensitive substring matching. Search includes the full effective description, not just the list preview. Date inputs for `opening_from` and `opening_to` are inclusive local calendar dates.

Opening is based on the source/edited opening date; if absent, first seen is used for inclusion and `opening_date_basis=first_seen_fallback` is returned. The actual opening field remains null so users can fill it. `current_only=false` also shows retained records absent from the current feed. Feed absence is not a closure decision. Submitted/discarded records are excluded from active tabs. Favourite and Closing Soon overlap by design: Closing Soon is a filtered view of the shared shortlist. The same tender ID is used in every tab.

Response envelope:

```json
{"status_code":200,"message":"OK","count":1,"has_more":false,"next_cursor":null,"tab":"opening","period":"daily","sort":"newest","timezone":"Australia/Sydney","scanned":1,"results":[{"id":123,"version":0,"title":"Example opportunity","workflow":"opening","manual_fields":[],"missing_fields":["location","fit_with"]}]}
```

This is an abbreviated example. See `openapi.json` for the complete schema. Use `has_more`, not `count`, to determine when to stop infinite scroll. `next_cursor` is an opaque string; send it unchanged with the same filters and sort. Filter changes must reset cursor and loaded rows. SQL handles workflow, deadline, dates and current-membership filtering. Effective field matching (including CBD) scans at most 500 candidates per page; a sparse result can return zero rows with `has_more=true`, and the next cursor must still be requested. Stable ID tie-breakers prevent duplicate rows on unchanged data; concurrent source/workflow updates can move records, so the UI should deduplicate by ID and refresh when necessary.

## 3. Fetch first, edit when necessary

`GET /api/opportunities/{id}` returns complete effective values, original `fetched_values`, `manual_fields`, `missing_fields`, documents and authorized supplemental information. All data GETs read the saved database, never scrape the provider. The original feed identity remains unchanged even if the user edits the source display label or reference. Non-overridden source fields continue to update on the next collection. Missing data is never fabricated. Type of work defaults to the provider's category labels. Electrical relevance produces a `suggested_fit=TEC` hint; it does not silently assign the company. Assigned person and fit remain unset until a user selects or enters them.

`PATCH /api/opportunities/{id}` requires the latest `version` (0 for a newly fetched, unedited record). Example:

```json
{
  "version": 0,
  "fields": {
    "title": "Reviewed opportunity title",
    "opening_at": "2026-12-11",
    "closing_at": "2026-12-18T14:00:00+11:00",
    "type_of_work": "Electrical construction",
    "source": "VendorPanel",
    "organisation": "Verified council name",
    "state": "NSW",
    "location": "Verified project address",
    "fit_with": "Ampec & TEC",
    "assigned_user_id": 7,
    "distance_from_cbd_km": 31.4,
    "notes": "Review the scope"
  }
}
```

Editable fields: `title`, `description`, `reference_no`, `organisation`, `state`, `country`, `location`, `source`, `type_of_work`, `fit_with`, `assigned_person`, `assigned_user_id`, `notes`, `cbd_name`, `cbd_latitude`, `cbd_longitude`, `latitude`, `longitude`, `distance_from_cbd_km`, `opening_at`, `closing_at`, `status`, `tender_url`, `specification_document_count`, `submitted_at`, `submission_notes`, `outcome`. `time_left_seconds` and expiry are derived, not manually typed. Change the closing date to change the countdown. User/system IDs, raw source identity, audit fields, and recorded submission snapshot cannot be edited. The date can be an ISO calendar date or an ISO timestamp with offset. Date-only closing is treated as the end of that local calendar day, not an invented exact closing time. Dashboard timezone defaults to Australia/Sydney and can be changed. Existing saved manual date-only expiry is not reinterpreted on unrelated edits after a timezone change.

Choose either `assigned_user_id` (active user) or a free-text `assigned_person`; the selected name is retained even if the user is later deactivated. Changes require the current version; a 409 means another user changed the workflow or fields, reload and reconcile. Invalid data returns 400 without a partial save.

To restore original fetched values, send `{"version":1,"reset":["title","organisation"]}`. To clear a manually entered value that has no source equivalent, reset it. Location coordinate pairs and CBD coordinate pairs must be supplied/reset together. Changing location/state/country invalidates old site coordinates and stale distance, unless replacements are supplied in the same request. Changing CBD reference invalidates a stale manual distance unless explicitly replaced. A changed named CBD needs coordinates for automatic calculation.

Create a manual opportunity with `POST /api/opportunities`, body `{"fields":{"title":"Manual opportunity","opening_at":"2026-12-11","fit_with":"TEC"}}`. It receives a normal tender ID, defaults to Australian context and does not generate a fictitious provider collection run. The `manual` source ID is reserved and never scheduled. It can be edited and shortlisted like other records.

For full scope/contact/submission requirements or additional authorized document links use the existing `PATCH /api/tenders/{id}/details`. The opportunity details response combines the source document links and saved supplement. No unauthorized supplier-portal scraping or private document downloading is implemented.

## 4. Shared workflow and submitted history

`POST /api/opportunities/{id}/workflow` with `{"version":2,"workflow":"favourite"}` shortlists the item for the whole authorized team. Other values: `opening` (reopen/remove shortlist), `discarded` (archive without deleting source), `submitted` (record submission), `restore` (restore the previous workflow from discarded). All sections use the same edit route. Moving to Submitted creates a recorded timestamp, actor and immutable business-field snapshot; later edits remain visible on the effective record but do not rewrite that historical snapshot. Submission date, notes and outcome can be corrected in the editable overlay. Each new submission event is recorded in revision history. Use `GET /api/opportunities/{id}/history?limit=25` with numeric revision-ID cursor for source and manual changes, actor ID (null for source/system or pre-upgrade history), before/after values and UTC timestamp.

The additive migration imports existing personal favourites into the shared shortlist once. Personal favourites remain in their original table. Later personal favourites are not silently promoted; new dashboard clients must use the shared workflow endpoint. Existing submitted/discarded choices are not reset on reinitialization. There is no permanent delete action for collected opportunities.

## 5. Reusable dropdowns and CBD references

`GET /api/opportunities/options` returns `choices` for fit, work type, source, organisation, state, assigned person and outcome; plus active user IDs/names (no emails), and CBD/timezone settings. Pre-existing and custom values can be selected. A new custom option entered in an edit is saved for reuse. Choices merge stored custom values with available provider options (up to 500 recent category records, 500 distinct issuers/states; active user choices bounded to 500). Admin `PUT /api/opportunities/options/{field}` takes `{"values":["Ampec","TEC","Ampec & TEC"]}`; this replaces the stored custom option list, not existing saved tender values or live source-derived choices. Rename/remove by editing the list, without retroactively altering history.

`GET /api/opportunities/settings` returns configurable state-to-CBD reference names and coordinates. Defaults are approximate state-capital civic reference points (Sydney Town Hall, Melbourne, Brisbane, Perth, Adelaide, Hobart, Darwin, Canberra); not formal CBD boundaries or surveyed locations. Admin `PATCH /api/opportunities/settings` accepts `{"timezone":"Australia/Sydney","cbd":{"NSW":{"name":"Sydney CBD","latitude":-33.8731,"longitude":151.2065}}}`. A null state reference removes that reference. Per-opportunity reference and distance can also be edited. Distances are straight-line estimates from the actual verified single project site to the selected CBD, not from the authority/council address and not driving distance. `office_distance_km` remains separate. Missing or ambiguous site coordinates return null; no invented distance. Existing automatic geocoding is NSW-focused, so interstate or multi-site projects may require manual location/distance. Explicit state suffixes in provider project-location fields are captured when available; never infer state from the issuer alone.

## 6. PNG for WhatsApp

`GET /api/opportunities/{id}/share.png` returns actual `image/png` bytes, `Content-Disposition: attachment; filename=opportunity-<id>.png`, and no-store caching. It uses the latest effective saved fields, including manual edits, all dashboard columns, assignment, countdown and submission status, with a bounded excerpt of lengthy descriptions/notes/link. Full data remains available through detail API. Rendered at 1080px width with dynamic height and text wrapping. PNG creation is authenticated and rate-limited (20/min/user), does not access provider URLs or write images to public storage. It does not automatically send WhatsApp messages.

Web/Android frontend: fetch with bearer token, read binary as a blob/file, and use the platform share sheet if supported (e.g. native Android Sharesheet or Web Share files); otherwise download and attach manually. Do not expose tokens in a public image URL. Install `app/requirements-opportunity.txt` locally; the root `requirements.txt` still needs Pillow added before deployment.

## 7. Scheduler and production compatibility

The existing worker, lease fencing, retries, conditional feed validators and dynamic interval settings remain intact. The default hourly source collection is not silently changed to one minute. Once approved by the provider, set the protected `VENDORPANEL_MIN_INTERVAL_SECONDS=60`, reload through deployment, and use `PATCH /api/sources/vendorpanel` with `{"interval_seconds":60}`. The worker checks due jobs every 10 seconds or less while idle; long fetches, failures and Retry-After may delay collection. `last_count` is now the number of all unique retained records in the latest complete successful feed, not just the confirmed 25 km/business matches. Migration repairs existing counts from latest-run membership; HTTP 304 preserves total count and the previous full-feed confirmed count. Manual records do not affect provider counts.

All existing V2 routes and account/session data remain available. `/api/health` preserves `api_version=2.0.0` for the existing GitHub pipeline and adds `opportunity_workflow=true`. The additive schema is now 16 tables: one new `ti_v1_opportunities` table and nullable `actor_id` on `ti_v1_tender_history`, with existing settings rows extended. No root deployment/configuration files were modified at stage one. See `UPGRADE.md` before migrating the shared main DB.
