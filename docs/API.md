# REST API

Base `http://127.0.0.1:8080`. Swagger at `/docs/` and OpenAPI JSON at `/api/openapi.json`. Health and docs public; other endpoints require `Authorization: Bearer <key>`. Admin key can read and collect. Read key cannot collect or see raw payload. Keys are service-level credentials; do not put them in a public frontend bundle. Use a trusted server-to-server integration, or add user authentication in a subsequent version.

| Method | Path | Access | Result |
|---|---|---|---|
| GET | /api/live | Public | Process alive |
| GET | /api/health | Public | DB and three-table schema readiness, source sync |
| GET | /api/sources | Read/Admin | All configured sources, availability, last result and next schedule |
| GET | /api/sources/{source_id} | Read/Admin | Single source |
| POST | /api/sources/{source_id}/test | Admin | Synchronous probe, coverage and sample; no writes |
| POST | /api/sources/{source_id}/fetch | Admin | Synchronous collection and commit result |
| POST | /api/fetch/all | Admin | Synchronous sequence, individual outcomes in results |
| GET | /api/tenders | Read/Admin | Filtered cursor-paginated records |
| GET | /api/tenders/latest | Read/Admin | Alias (newest IDs first) |
| GET | /api/tenders/{id} | Read/Admin | Full description, documents and normalization metadata |
| GET | /api/tenders/{id}/raw | Admin | Captured raw feed fields; exact response capture is CLI probe --save |
| GET | /api/tenders/stats | Read/Admin | Counts of all saved records |
| GET | /api/jobs | Read/Admin | Paginated run history |
| GET | /api/jobs/{id} | Read/Admin | Run details |
| GET | /api/fetch/logs | Read/Admin | Alias of /api/jobs |
| GET | /api/fetch/jobs/{id} | Read/Admin | Alias of /api/jobs/{id} |

All POSTs require no body. Manual POST collection may take as long as the feed budget plus database commit, so use CLI/scheduler when a proxy has short timeouts. The API does not return an asynchronous job before it completes. A source already claimed returns HTTP 409. A source fetch failure returns 502 and a safe error message. `fetch/all` returns HTTP 200 with individual success/failure/busy results (inspect each). Connection/schema errors normally return 503. Wrong key 401; insufficient privileges 403; not found 404; invalid input 400.

## Tender query filters

`q` (literal substring, <=200 chars); `source_id`; `state` (Australian code); `country`; `organisation` (exact); `category` (exact feed string); `status` (open, closed, cancelled, awarded, unknown); `closing_from` and `closing_to` (YYYY-MM-DD); `current_only` (true/false); `limit` (default min(50, configured maximum), maximum API_MAX_PAGE_SIZE); `cursor` (previous next_cursor). Sort is fixed by ID descending for safe keyset pagination. A date filter excludes records without a closing date. Unknown fields are null or empty arrays. `status=open` may include records not seen in the most recent feed unless `current_only=true`. That flag identifies membership in last successful *filtered* collection, not confirmed completeness or live status. Source freshness is separately exposed.

Example (illustrative JSON only):

```json
{"status_code":200,"message":"OK","count":1,"has_more":false,"next_cursor":null,"results":[{"id":1,"source_id":"vendorpanel","external_id":"VP123","reference_no":"VP123","title":"Example tender","description":"Example only","organisation":null,"country":"Australia","state":null,"location":null,"categories":[],"published_at":null,"closing_at":null,"closing_date":null,"closing_precision":null,"status":"open","source_status":"open","tender_url":"https://example.org/notice/1","first_seen_at":"2026-12-10T00:00:00Z","last_seen_at":"2026-12-10T00:00:00Z","updated_at":"2026-12-10T00:00:00Z","seen_in_latest_collection":true}]}
```

Job filters: `source_id`, `status` (running, succeeded, failed), `limit`, `cursor`. Source configuration is read-only in the API; change local `.env`, sync sources, restart. CORS allows only explicit `CORS_ORIGINS`. It is not authentication.
