# Tender Mate driving route recovery

The update keeps the current website readers, scheduled collections and provider retry intervals.
WA requires access to its landing page. SA requires an authorised supplier login.
Tamworth requires access to its current public listing. The installer does not change
provider credentials, access controls or deployment configuration.

Check the previous direct job and the next eligible time with --status. Times are in UTC.
After deployment the worker rechecks eligible existing tenders and processes new ones.
The worker results can include duplicate NT storage rows. Use the opening-tab totals
for distinct notices.

## Route coverage

POST /api/tenders/all returns the existing distance_from_cbd_km for a single
worksite or locality. A separate planning_routes array lists ORS driving estimates
from the configured origin to named towns, project areas or a delivery locality.
Each has its own basis, destination, driving_km, driving_minutes and attribution.
They are outbound only. Do not sum them, treat the nearest as the worksite, or use
them as exact street distances. A regional base can be far from the actual works.
The area estimates expire under the same ORS TTL and share the same quota.
Changing the origin, worksite or overriding project text suppresses old estimates.
A blank distance is unknown. route_note explains cases including island access.

When a document establishes one real site, a reviewer may use the existing
PATCH /api/tenders/{id}/location with latitude, longitude, state, address,
evidence and the optional boolean route_via_ors. True explicitly authorises
the worker to send the two endpoints to ORS and refresh both driving directions.
It defaults to false. Use the canonical shared tender ID, never combined_id.
Existing manual verification stays protected. Private overrides, manual tenders,
NT mirrors and manual distance overrides are excluded from this opt-in path.

Walgett and Holsworthy corrections match only the previous suburb centroids with
no recorded journey. All new points are locality estimates adapted from the
[GeoNames AU extract](https://download.geonames.org/export/dump/AU.zip),
23 December 2026, [GeoNames](https://www.geonames.org/) under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Retain attribution.
Project context references include [Sunwater](https://www.sunwater.com.au/schemes/boyne-river-and-tarong/),
[Urban Utilities](https://www.urbanutilities.com.au/business/business-services/recycled-water/recycled-water-quality),
[Townsville City Council](https://www.townsville.qld.gov.au/lansdown/infrastructure/no-name-road-access-road),
[Transport for NSW](https://www.transport.nsw.gov.au/sites/default/files/media/documents/rww/projects/01documents/murray-river-bridges/murray-river-crossings-investment-priority-assessment-2018-01.pdf)
and [SeaLink](https://www.sealink.com.au/news/sealink-northern-territory-launches-exclusive-tiwi-island-escape/).
