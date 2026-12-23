# Tender Mate automatic collection and road distances

The existing worker reads WA, South Australia and Tamworth on their scheduled runs. A deployment does not reset previous retry delays or issue an immediate fetch. There is no mailbox integration. The worker continues saving batches before running routing.

## Portal access

Use only where the publisher allows automated access. The default reader uses the same sandboxed Playwright Chromium runtime as SL360. It starts a fresh session for each job. Previous records remain available if a job fails. The electrical filter still applies, so a successful job may add no tenders.

- WA uses the public New This Week link, its session, search form and individual details. It cannot guarantee historical coverage outside this rolling list. An HTTP 403 requires provider-approved access.
- SA opens the official open tender search. If sign-in is required, configure SA_TENDERS_USERNAME and SA_TENDERS_PASSWORD using the supplier account in the private server environment. The worker uses the portal's own sign-in form only. Interactive verification requires the supplier's involvement.
- Tamworth uses the rendered public current notices page and checks posted totals. A verification page cannot supply tender data.

The original HTTP clients remain available with WA_PORTAL_READER=http, SA_PORTAL_READER=http or TAMWORTH_PORTAL_READER=http. The default is browser. Access refusals never trigger a different reader.

## Optional approved feed

If a provider offers an authorised, regularly updated HTTPS CSV, set only the relevant WA_APPROVED_FEED_URL, SA_APPROVED_FEED_URL or TAMWORTH_APPROVED_FEED_URL in the private server environment and restart the API and worker. Use a permanent public HTTPS file URL without credentials, a fragment or a query string. An approved feed replaces that portal's normal reader. This update does not supply a third-party feed. Leave these settings unset for direct collection.

Use the column names from docs/tender_notices_template.csv. One website per file, UTF-8, one row per open notice, future closing dates, official reference and title required. WA also needs its numeric notice ID or permanent link. For SA and Tamworth, omit external_id or use reference_no as its value. Mixed, expired or invalid files fail validation. The server checks source intervals, enabled status and retry delays as before.

## Checking results

Run the installer with --status after deployment. Compare the configured reader with the last successful method, timestamp, received count, electrical skips and failures. A prior success can predate this update. /api/jobs has the collection errors.

The next eligible worker pass checks existing notices. /api/tenders/all returns distance_from_cbd_km for an available worksite route or explicit manual entry. For a missing worksite route, planning_routes may include one or more separately labelled outbound estimates. Use the origin, destination and basis together. Never sum these alternatives or substitute them for a site distance. Mainland routes exclude onward transport. The configured NSW origin remains unchanged. Manual overrides are protected. The worker starts renewing long-lived routes up to six minutes before expiry. API responses still enforce the configured lifetime.

## Scope of the reviewed references

The rules require a matching reference, buyer, project title and compatible state. Five notices on the reviewed list need an order destination (VP537817), equipment receiving address (4626-2024-25), specific supply premises (DOH-6107 and 79859) or a building from the asset list (T26-1004). When a genuine site becomes available, use the existing location verification workflow. No guessed worksite, return journey, office address or zero kilometre value fills a gap.

Waypoint data comes from [GeoNames Australia](https://download.geonames.org/export/dump/), adapted under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The Cullen Bay Ferry 825 label is shortened. The public station point comes from [Holsworthy railway station, Sydney](https://en.wikipedia.org/wiki/Holsworthy_railway_station,_Sydney), [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). The route provider calculates actual driving distances to the named references.

Selected sources for location review include [SA service localities](https://scryve.io/tenders/sa/hazardous-area-electrical-support-services-contract-gweos-rft-107645-1), [NT asset scope](https://tendersonline.nt.gov.au/Tender/Details/26558), [North Coast line](https://www.queenslandrail.com.au/forbusiness/the-regional-network/north-coast-line-system), [Lansdown](https://www.townsville.qld.gov.au/lansdown/about), [North Country](https://www.westernpower.com.au/resources-education/suppliers/tenders-and-registrations-of-interest/reliability-and-system-strength-services-for-the-north-country---ws5659204351/) and [mainland freight depots](https://www.seaswift.com.au/services/depots/).
