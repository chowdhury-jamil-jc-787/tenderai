> **Current version** — [Start here](START_HERE.md) covers the five enabled websites, updated collection policy, mobile API and retention. It supersedes conflicting examples in this earlier reference.

> V2 note: provider catalog and adapter interfaces remain compatible. Collection now retains all valid records; source interval and enabled state may be changed through database-backed settings. Verify permission before enabling any source; do not automate authenticated or restricted pages. See ENGINEERING_NOTES.md and UPGRADE.md.

# Reusing adapters for a new verified public source

All runtime source definitions are in `SOURCES_JSON` in `.env` (single-quoted one-line JSON array). Never paste login credentials into this list; V1 is public structured interfaces only. Do not use undocumented internal UI endpoints or HTML scraping. Confirm permission and endpoint documentation. Set `enabled=false` until its probe succeeds.

## RSS / Atom

A standard feed uses `format: "rss"`. The parser accepts RSS 2.0, RDF/RSS 1.0 and Atom, direct feed-level next links, namespaces and relative URLs. Source-specific field aliases are configurable; optional Python subclasses only enrich metadata. Example below is fictional and is not a working source:

```json
{"id":"example_rss","name":"Example RSS","format":"rss","website":"https://example.org/","url":"https://example.org/feed.xml","enabled":false,"interval_seconds":3600,"timezone":"Australia/Sydney","default_status":"open","options":{"rss_aliases":{"reference_no":["tenderref","reference"],"closing_at":["closingdate"]}}}
```

## JSON API

Use `format: "json"`. The adapter expects HTTP GET and a JSON list or envelope. `items_path` is a dot-separated path, `$` means root array; `next_path` must be a documented next-page URL string or null. `fields` maps our canonical fields to source dot-separated paths. Only use documented `params` (upstream filters). Example, fictional:

```json
{"id":"example_api","name":"Example API","format":"json","website":"https://example.org/","url":"https://example.org/api/tenders","enabled":false,"options":{"params":{"status":"open"},"items_path":"data.items","next_path":"links.next","fields":{"external_id":"id","title":"name","description":"summary","reference_no":"reference","organisation":"buyer.name","closing_at":"closeDate","state":"region","tender_url":"url","categories":"categories"}}}
```

Supported normalized fields: external_id, reference_no, title, description, organisation, country, state, location, categories (array/string), published_at, closing_at, status, tender_url, documents (array of objects with url/name/content_type). Provider-specific page-number or cursor token pagination needs an adapter override. The configured public HTTPS host allowlist is checked on every request and redirect. No authentication, scraping or browser automation is performed. Public links can point to documents, but the backend does not download them in V1.

## Verification workflow

1. Add definition, disabled by default; restart or use a fresh CLI process.
2. `python -m app.cli probe example_api --save` (disabled structured sources may be probed).
3. Confirm stable identity, mapping, response count and pagination; adjust aliases/fields. Unknown/missing values must not be fabricated.
4. Set enabled true. `python -m app.cli sync-sources` and restart all long-running processes.
5. Fetch twice; compare counts and no duplicates. Test GET filters. Maintain source attribution/licensing.
6. Add fixtures for the actual public response (remove personal data and credentials) and run tests.
