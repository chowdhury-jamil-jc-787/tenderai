> **Current version** — [Start here](START_HERE.md) covers the five enabled websites, updated collection policy, mobile API and retention. It supersedes conflicting examples in this earlier reference.

> V2 note: provider catalog and adapter interfaces remain compatible. Collection now retains all valid records; source interval and enabled state may be changed through database-backed settings. Verify permission before enabling any source; do not automate authenticated or restricted pages. See ENGINEERING_NOTES.md and UPGRADE.md.

# Public structured-source research

Research date: 10 December 2026. Source names taken from the USER PASS sheet of the supplied tender login workbook. Credentials were not used or reproduced. The 11 entries are tracked separately even if a provider has overlapping notices.

| Source | Public interface found | V1 | Evidence / link |
|---|---|---|---|
| VendorPanel | Official RSS link for public tenders | Included, live XML probe pending | https://www.vendorpanel.com.au/PublicTenders.aspx (RSS link points to https://www.vendorpanel.com.au/PublicTendersRssV2.aspx?mode=all) |
| AusTender | Official Current ATM RSS; documented OCDS REST API is for Contract Notices, not current opportunities | RSS included; CN excluded | https://researchdata.edu.au/latest-approaches-markets-listed-austender/3803839 ; https://dev.magda.io/dataset/ds-dga-efe713db-f91e-4708-9edb-e3d3e321cfee/distribution/dist-dga-5d7f1af0-490f-476c-9a84-c949dd3539ae ; https://github.com/austender/austender-ocds-api ; https://www.tenders.gov.au/public_data/rss/rss.xml |
| NT | QTOL public tender listing; current opportunity API not verified | Deferred | https://nt.gov.au/industry/procurement/supply-to-government/find-opportunities ; https://tendersonline.nt.gov.au/Tender/Search/Current |
| VIC | Buying for Victoria public listing; current opportunity API not verified | Deferred | https://www.buyingfor.vic.gov.au/browse-tenders ; https://www.tenders.vic.gov.au/ |
| SA | SA Tenders and Contracts public listing; current opportunity API not verified | Deferred | https://www.contracts.sa.gov.au/ ; https://www.buying4.sa.gov.au/business-opportunities |
| WA | Tenders WA public listing; current opportunity API not verified | Deferred | https://www.tenders.wa.gov.au/watenders/index.do |
| QLD | QTenders and eTender public listings; procurement pipeline open data is not current open tender notices | Deferred | https://www.business.qld.gov.au/running-business/marketing-sales/tendering/supply-queensland-government/find-tenders ; https://www.data.qld.gov.au/dataset/forward-procurement-pipeline |
| TAS | Government tenders public listing; current opportunity API not verified | Deferred | https://www.tenders.tas.gov.au/ |
| 360 Providers | Supplier portal, public API not verified | Deferred | https://360providers.apetsoftware.com.au/ |
| SL360 | Public portal and advertised requests; current opportunity API not verified | Deferred | https://public.sl360.au/ ; https://public.sl360.au/request/open |
| TenderLink Tamworth | Public notice summary page; API not verified | Deferred | https://portal.tenderlink.com/tamworth/alltenders/ |

## Evidence limits

No documented public REST API for current open notices was substantiated for the original 11 sources. Two official RSS feeds were identified instead. This is not a claim that all other APIs are nonexistent; ask providers for supported endpoints/terms before moving a source to V1. Current listings, third-party aggregators, awarded-contract datasets, and procurement planning pipelines do not meet the V1 criteria. No speculative paths are configured. The build environment could not resolve the actual live feed hosts; VendorPanel was previously reached by the user's own environment (HTTP 200 without a confirmed parsed result). Live feed field coverage and count remain unknown.

## Endpoint contracts to validate

- VendorPanel: GET `https://www.vendorpanel.com.au/PublicTendersRssV2.aspx?mode=all`; official linked feed. No login required for the public link; no verified category/state query parameters. XML/RSS expected. Actual count, identity, reference, buyer, date, description, category fields require the probe.
- AusTender: GET `https://www.tenders.gov.au/public_data/rss/rss.xml`; published Current ATM RSS. The Department of Finance dataset description says updated daily after business hours. No verified remote filtering. Standard RSS title/link/description/published date, plus explicitly present metadata only; closing dates, agency and category may be absent. Do not treat missing dates or fields as known. The separate OCDS API documentation is for awarded contract notices and is out of scope.

AusTender attribution: Contains AusTender data, Department of Finance, licensed under CC BY 3.0 AU, https://creativecommons.org/licenses/by/3.0/au/. VendorPanel terms are linked from its public page; review before reuse/redistribution.
