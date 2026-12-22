> **Current version** — [Start here](START_HERE.md) covers the five enabled websites, updated collection policy, mobile API and retention. It supersedes conflicting examples in this earlier reference.

# TEC Tender API V2 integration contract

**Opportunity Alert extension:** see [OPPORTUNITY_API.md](OPPORTUNITY_API.md) for the 11 new REST operations (shared dashboard, edits, workflow, options, CBD, history, PNG). Legacy routes below retain their original contracts. The generated `openapi.json` documents the current operations.

Production base URL: `https://tenderai.ampecportal.com`. Local base: `http://127.0.0.1:8080`. The complete, generated OpenAPI schema is in `openapi.json` and served at `/api/openapi.json`. Interactive Swagger: `/docs/`.

## Combined tender results

Use `GET /api/tenders/all?limit=10` or send `{"tab":"all","limit":10}` to
`POST /api/tenders/all`. For setup see [CBD Distance](../README.md#cbd-distance).
The response includes the following fields for each item in `results`.

| Fields | Meaning |
|---|---|
| `state`, `location`, `suburb`, `postcode` | Project destination |
| `latitude`, `longitude`, `location_verified`, `location_precision`, `location_source` | Site point and quality of evidence |
| `state_capital` | Capital city for the worksite state or territory |
| `cbd_name`, `cbd_latitude`, `cbd_longitude` | Configured CBD reference used in both directions |
| `route_from_cbd_label`, `route_to_cbd_label` | Outbound and return endpoint labels |
| `route_to_cbd_from`, `route_to_cbd_to` | Actual worksite and CBD names in return travel order |
| `distance_to_cbd_km`, `driving_duration_to_cbd_minutes` | Independent drive from the worksite to the CBD |
| `route_to_cbd_status`, `distance_to_cbd_source`, `route_to_cbd_calculated_at` | Return status, provider and UTC time |
| `route_to_cbd_is_locality_estimate` | The return starts at a representative locality or named place |
| `distance_from_cbd_km`, `driving_duration_minutes` | CBD to worksite road distance and estimated travel time without live traffic |
| `distance_source`, `distance_type`, `route_calculated_at`, `route_attribution` | Origin of the measurement, travel type, UTC timestamp and display credit |
| `office_distance_km`, `distance_km` | Separate office radius measurement |

An `available` route uses `distance_source=openrouteservice` and
`distance_type=driving`. Show the provided attribution with the measurement.
A `manual` distance has no automatic travel time. Other `route_status` values
return null driving metrics. Check the site for `unverified_site`, check the
origin for `missing_cbd`, and check configuration for `disabled`.
For `limited`, wait for the cooldown or usage window to clear. For
`unavailable`, the service could not supply a route within the request budget.
Check `route_to_cbd_status` independently. Only `available` supplies measured return metrics.
A manual outbound value suppresses automatic routing in both directions.
An endpoint label describes the requested journey even if ORS cannot find a road.
Never replace null with zero, the opposite direction or the office distance.

Use `summary_only=true` for counts without directions lookups. Continue with
`next_cursor` while `has_more` is true. GET takes numeric cursors and POST
takes string cursors. User tokens include permitted edits. Legacy integration
keys return source data.

## Response and authentication

Success/error responses preserve the original envelope, with `status_code` and `message`. Single records and login results are under `result`. Paginated responses return `count` (this page), `has_more`, `next_cursor`, `results`. Use the HTTP status and envelope; do not assume all responses include `result`. 400 invalid input, 401 missing/expired/invalid auth, 403 insufficient permissions, 404 missing resource, 409 conflict or source not due, 429 rate limit, 502 upstream collection failure, 503 unavailable database/schema. Synchronous batch collection can return 200 even with individual failures; inspect each item.

Login:
```http
POST /api/auth/login
Content-Type: application/json

{"email":"admin@example.com","password":"your-private-passphrase"}
```

Example shape (not real tokens):
```json
{"status_code":200,"message":"OK","result":{"access_token":"ta_example","refresh_token":"tr_example","token_type":"Bearer","expires_in":900,"session_expires_at":"2099-01-01T00:00:00Z","user":{"id":1,"email":"admin@example.com","name":"TEC Administrator","role":"super_admin","active":true,"permissions":["tenders.read"]}}}
```

Send `Authorization: Bearer <access_token>` with every protected API call. `POST /api/auth/refresh` takes `{"refresh_token":"..."}` and rotates both tokens; serialize refresh calls (a reused token revokes the session). Replace both tokens atomically in the client. Access token lasts 15 minutes, session lasts at most 7 days. For Android use OS-backed secure storage and HTTPS; for a browser app prefer a trusted same-origin backend with secure HttpOnly cookies for its own session, not localStorage for long-lived credentials. Never ship static keys or a database password in frontend/mobile code. User sessions are enforced server-side. Logout revokes the current session; password change/reset, role change and deactivation revoke all sessions. Fixed roles and privileges are returned by the profile API. Legacy integration keys remain supported only where documented and cannot manage user accounts.

## Tender list examples

| Request | Behaviour |
|---|---|
| `/api/tenders` | Current default office view |
| `/api/tenders?radius_enabled=false` | No radius restriction, other office defaults remain |
| `/api/tenders?max_distance_km=100` | Replace default radius with 100 km |
| `/api/tenders?include_unknown_location=true` | Also show unresolved/boundary-overlapping locations, not definitely outside |
| `/api/tenders?scope=all` | Disable office default state/country/radius/electrical preferences, current open feed by default |
| `/api/tenders?scope=all&current_only=false&status=all` | Every stored record, including history |
| `/api/tenders?scope=all&electrical_only=true&state=NSW` | Explicit electrical NSW scope |
| `/api/tenders?q=lighting&limit=25` | Search page, newest IDs first |
| `/api/tenders?limit=25&cursor=123` | Next page, retaining the same filters |
| `/api/tenders/review` | Saved needs-review classification queue |
| `/api/tenders/rejected` | Saved rejected classification queue |

`match_status` and `match_reason` describe the latest collection classification, not permanent eligibility. A row classified outside the former radius can appear in a larger radius query. Geographic bounds use straight-line distance from the configured office, not driving time. `location_verified` is evidence quality, not proof of an exact surveyed address; `distance_max_km` controls conservative inclusion. A missing feed record is not proof of closure. `current_only=true` means membership in the latest successful full feed (including 304 unchanged) for an enabled source. `last_seen_at` records last actual full-feed observation. These legacy list filters run in SQL. Combined tender pages and opportunity views can request driving directions. `current_open` stats represent the current configured default view; `current_all_open` counts all current open records. Classification counts are snapshots and can differ from the dynamic view.

## Details and documents

`GET /api/tenders/{id}` returns full plain-text feed description, dates, issuer, reference, source link, categories, location evidence and available document metadata. `specification_document_count` is the provider-declared count; `specification_documents_available` counts known distinct links; `specification_documents_missing` is a count gap, not an assertion that the files can be downloaded. `missing_fields` identifies gaps in the original feed. `detail_status=feed_only` or `supplemented`. No server-side fetching of arbitrary document URLs is implemented. The new `detail_availability` object identifies each field as available/unavailable, its origin, location verification, document link coverage, and whether document files have been downloaded (always false for this feed-only integration). This prevents treating missing supplier-only information as complete data.

Authorized estimators/admins may add additional scope/contact/submission notes and authorized HTTPS document links with `PATCH /api/tenders/{id}/details`. Example:
```json
{"project_scope":"Verified electrical scope from authorized tender documents","evidence":"Supplier portal document reviewed by estimator","documents":[{"url":"https://example.org/authorized-document.pdf","name":"Specification","kind":"specification","content_type":"application/pdf"}]}
```
The supplement persists independently of RSS updates. Only store links and content your organization is permitted to share internally; avoid signed URLs or URLs with embedded credentials. Render feed/supplement text as plain text, not arbitrary HTML. The document API does not proxy or bypass access control. Original tender links allow the user to review supplier-only documents through their authorized browser account. `PATCH /api/tenders/{id}/location` accepts explicit coordinates, state, site address and evidence; base coordinates must be configured. Verify the actual single project site before using manual verification. `DELETE` clears the manual override; the next full feed restores source location. `POST .../refresh` schedules the next eligible source refresh rather than scraping the tender page.

## Legacy V2 routes (49 operations; 11 additional Opportunity Alert operations documented separately)

| Method | Route | Access |
|---|---|---|
| GET | `/api/live`, `/api/health` | Public |
| POST | `/api/auth/login`, `/api/auth/refresh`, `/api/auth/forgot-password`, `/api/auth/reset-password` | Public, rate limited |
| GET | `/api/auth/me` | User |
| POST | `/api/auth/logout`, `/api/auth/change-password` | User |
| GET | `/api/tenders`, `/api/tenders/latest`, `/api/tenders/review`, `/api/tenders/rejected`, `/api/tenders/stats`, `/api/tenders/filters` | Read |
| GET | `/api/tenders/{id}`, `/api/tenders/{id}/documents`, `/api/tenders/{id}/history` | Read |
| GET | `/api/tenders/{id}/raw` | Admin / legacy admin |
| PATCH | `/api/tenders/{id}/details`, `/api/tenders/{id}/location` | Estimator or admin |
| DELETE | `/api/tenders/{id}/location` | Estimator or admin |
| POST | `/api/tenders/{id}/refresh` | Admin user |
| GET | `/api/favourites` | User |
| PUT, DELETE | `/api/favourites/{id}` | User, own favourites |
| GET | `/api/users`, `/api/users/{id}`, `/api/roles`, `/api/permissions`, `/api/audit-logs` | Admin user |
| POST | `/api/users`, `/api/users/{id}/reset-password` | Admin user, hierarchy enforced |
| PATCH | `/api/users/{id}` | Admin user, hierarchy enforced |
| GET | `/api/sources`, `/api/sources/{source_id}` | Read |
| PATCH | `/api/sources/{source_id}` | Admin user |
| POST | `/api/sources/{source_id}/test`, `/api/sources/{source_id}/fetch`, `/api/fetch/all` | Admin / legacy admin |
| GET | `/api/jobs`, `/api/jobs/{id}`, `/api/fetch/logs`, `/api/fetch/jobs/{id}` | Read |
| GET | `/api/worker/status`, `/api/settings/filters`, `/api/settings/collection` | Read |
| PATCH | `/api/settings/filters`, `/api/settings/collection` | Admin user |

Read = authenticated user or enabled legacy integration read/admin key. User = per-user access token, never static key. Super admins can create admins; admins cannot manage other admins. Super-admin demotion/deactivation is reserved for reviewed offline maintenance. New user roles are fixed built-ins, not an editable role designer. Exact JSON bodies and response schemas are available in the OpenAPI file. Forgot-password always returns a generic acknowledgment; SMTP configuration is needed for emails, otherwise admins see a recovery request in audit logs.
