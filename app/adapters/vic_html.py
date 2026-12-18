"""Public Buying for Victoria electrical/electronic tender search adapter.

Place at app/adapters/vic_html.py. Register as format 'vic_html' for
source_id 'vic_tenders'. Uses the existing collector and shared Tender model.
"""
import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from app.adapters.base import Adapter, FeedResult
from app.errors import FetchError
from app.http import FeedClient
from app.normalization import date_parts, plain_text

HOST = "www.tenders.vic.gov.au"
BASE = f"https://{HOST}"
SEARCH_PATH = "/tender/search"
DETAIL_PATH = "/tender/view"
TIMEZONE = "Australia/Melbourne"

# Exactly the two categories selected in the supplied VIC search.
CATEGORY_IDS = {"103416", "103311"}
CATEGORY_PREFIXES = ("39", "32")
SEARCH_PARAMS = [
    ("keywords", ""), ("tenderCode", ""), ("tenderTitle", ""),
    ("tenderState", "OPEN"), ("tenderType", ""),
    ("categories[0].fullTitle", "39000000 Electrical Systems and Lighting and Components and Accessories and Supplies"),
    ("categories[0].id", "103416"), ("categories[0].percentage", "100"),
    ("categories[1].fullTitle", "32000000 Electronic Components and Supplies"),
    ("categories[1].id", "103311"), ("categories[1].percentage", "100"),
    ("issuingBusinessId", ""), ("awardedSupplier.id", ""), ("awardedSupplier.name", ""),
    ("openThisWeek", "false"), ("openingDateFrom", ""), ("openingDateTo", ""),
    ("closeThisWeek", "false"), ("closingDateFrom", ""), ("closingDateTo", ""),
    ("awardedThisWeek", "false"), ("awardedDateFrom", ""), ("awardedDateTo", ""),
    ("groupBy", "NONE"), ("page", ""), ("searchTitle", ""),
]
SEARCH_URL = f"{BASE}{SEARCH_PATH}?{urlencode(SEARCH_PARAMS)}"
UNSPSC = re.compile(r"^UNSPSC\s*\d*:\s*(\d{8})\s*-\s*(.*?)\s*-\s*(\d+(?:\.\d+)?)\s*%$", re.I)
RECORDS = re.compile(r"\bRecords\s*:\s*([\d,]+)", re.I)
ROW_ID = re.compile(r"^tenderRow(\d+)$")
EMPTY = re.compile(r"\b(?:no (?:matching )?(?:tenders|records|results)(?: were)? (?:found|available)|no records to display)\b", re.I)


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def _allowed(url, path):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname == HOST
                and p.port in (None, 443) and not p.username and not p.password
                and p.path.rstrip("/") == path)
    except ValueError:
        return False


def _search_params(url):
    """Reject access/login redirects and unfiltered search requests."""
    if not _allowed(url, SEARCH_PATH):
        raise FetchError("VIC search redirected outside its public results endpoint")
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    category_ids = {v for k, vs in query.items()
                    if re.fullmatch(r"categories\[\d+\]\.id", k) for v in vs}
    if query.get("tenderState") != ["OPEN"] or category_ids != CATEGORY_IDS:
        raise FetchError("VIC search must select OPEN and electrical categories 103416/103311")
    return query


def detail_id(url, base=BASE):
    try:
        absolute = urljoin(base, url or "")
        if not _allowed(absolute, DETAIL_PATH):
            return None
        ids = parse_qs(urlsplit(absolute).query).get("id", [])
        return ids[0] if len(ids) == 1 and ids[0].isdigit() else None
    except ValueError:
        return None


def _parse_row(row):
    match = ROW_ID.fullmatch(row.get("id", ""))
    title_link = row.select_one("a.tenderRowTitle[href]")
    ext = detail_id(title_link.get("href")) if title_link else None
    if not match or ext != match.group(1):
        raise FetchError("VIC tender ID or detail URL is invalid")

    reference = " ".join(row.get("data-tender-code", "").split())
    title = _text(title_link)
    status = _text(row.select_one(".tender-row-state")).casefold()
    opened = _text(row.select_one(".opening_date"))
    closing = _text(row.select_one(".closing_date"))
    if not title or not reference or status != "open":
        raise FetchError("VIC result missing tender title or reference, or not open")
    if date_parts(opened, TIMEZONE)[1] is None or date_parts(closing, TIMEZONE)[1] is None:
        raise FetchError("VIC opening/closing date missing or invalid")

    organisation = None
    categories = []
    codes = []
    allocations = []
    for item in row.select(".line-item-detail"):
        value = _text(item)
        if value.casefold().startswith("issued by:"):
            organisation = value.split(":", 1)[1].strip() or None
        elif value.casefold().startswith("unspsc"):
            category = UNSPSC.fullmatch(value)
            if not category:
                raise FetchError("VIC UNSPSC category format changed")
            code, name, percent = category.groups()
            codes.append(code)
            categories.append(name)
            allocations.append({"code": code, "title": name, "percentage": float(percent)})

    if not categories or not any(c.startswith(CATEGORY_PREFIXES) for c in codes):
        # A more restrictive check than title keyword filtering. Do not write
        # partial/unfiltered results if VIC changes its upstream category filter.
        raise FetchError("VIC result outside selected electrical/electronic categories")
    if not organisation:
        raise FetchError("VIC issuing organisation missing")

    return {
        "external_id": ext,
        "reference_no": reference,
        "title": title,
        "description": "",
        "organisation": organisation,
        "country": "Australia",
        "state": "VIC",
        "location": None,  # No project site address is asserted by the listing.
        "categories": categories,
        "status": "open",
        "published_at": opened,
        "closing_at": closing,
        "tender_url": f"{BASE}{DETAIL_PATH}?id={ext}",
        "raw_payload": {
            "category_filter_ids": sorted(CATEGORY_IDS),
            "unspsc_codes": codes,
            "unspsc": allocations,
            "opened": opened,
            "closing": closing,
        },
    }


def _next_url(doc, base):
    """Use a website-provided next-page link; preserve all search filters.

    Multi-page markup has not been observed with these two categories.
    Never guess an offset or silently save an incomplete result.
    """
    base_query = parse_qs(urlsplit(base).query, keep_blank_values=True)
    current_values = base_query.get("page", [""])
    # Empty page is the original search; numeric links may be zero- or one-based.
    current = int(current_values[0]) if current_values[0].isdigit() else None
    candidates = []
    for anchor in doc.select("a[href]"):
        href = anchor.get("href", "")
        absolute = urljoin(base, href)
        if not _allowed(absolute, SEARCH_PATH):
            continue
        q = parse_qs(urlsplit(absolute).query, keep_blank_values=True)
        page = q.get("page", [""])[0]
        if page == "" or page == current_values[0] or not page.isdigit():
            continue
        label = " ".join((_text(anchor), anchor.get("title", ""), anchor.get("aria-label", ""))).casefold()
        rel = anchor.get("rel", [])
        is_next = "next" in rel or bool(re.search(r"\bnext\b", label)) or _text(anchor) in ("›", "»", ">", ">>")
        if is_next:
            candidates.append((0, int(page), page))
        elif current is not None and int(page) > current:
            candidates.append((1, int(page), page))
    if not candidates:
        return None
    _, _, page = min(candidates)
    parts = urlsplit(base)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    query.append(("page", page))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def parse_listing(body, base=SEARCH_URL):
    """Return (records, next_page_url, reported_total)."""
    _search_params(base)
    doc = BeautifulSoup(body, "html.parser")
    content = doc.select_one("#content") or doc
    rows = content.select("tr[id^='tenderRow']")
    totals = {int(x.replace(",", "")) for item in content.select(".paging")
              for x in RECORDS.findall(_text(item))}
    if not totals:
        totals = {int(x.replace(",", "")) for x in RECORDS.findall(_text(content))}
    if len(totals) > 1:
        raise FetchError("VIC search contains inconsistent record totals")
    total = next(iter(totals)) if totals else None

    if not rows:
        if total == 0 or (total is None and EMPTY.search(_text(content))):
            return [], None, 0
        raise FetchError("VIC listing not recognised; check public HTML or access restrictions")

    parsed = [_parse_row(row) for row in rows]
    if len({r["external_id"] for r in parsed}) != len(parsed):
        raise FetchError("VIC duplicate tender rows in a page")
    if total is not None and len(parsed) > total:
        raise FetchError("VIC page contains more rows than reported")
    return parsed, _next_url(content, base), total


def enrich_detail(row, body):
    """Read the public description. Never log in or download protected files."""
    doc = BeautifulSoup(body, "html.parser")
    heading = doc.select_one("[name='page-title']") or doc.select_one("h1")
    if not _text(heading).casefold().startswith("display tender"):
        raise FetchError("VIC detail page not recognised")

    for h in doc.select("h2"):
        if _text(h).casefold() != "description":
            continue
        section = h.find_parent("section")
        if section is not None:
            header = h.find_parent("div", class_="container-fluid")
            body_section = header.find_next_sibling("div") if header else None
            if body_section is not None:
                row["description"] = plain_text(str(body_section), multiline=True)
        break
    return row


class VICHTMLAdapter(Adapter):
    accept = "text/html, application/xhtml+xml"

    def start_url(self):
        url = self.source.url or SEARCH_URL
        _search_params(url)
        return url

    def parse(self, body, base):
        rows, next_page, _ = parse_listing(body, base)
        return rows, next_page

    def collect(self, cfg, client_factory=FeedClient, capture=None, validators=None):
        result = FeedResult(warnings=[
            "VIC public HTML search; missing results do not imply closure."
        ])
        seen_urls, seen_ids = set(), set()
        url = self.start_url()
        expected = None

        with client_factory(cfg, self.source) as client:
            while url:
                if url in seen_urls or result.pages >= cfg.max_pages:
                    raise FetchError("VIC pagination loop/limit; no partial save")
                seen_urls.add(url)
                # Always fetch the public HTML; there is no verified feed validator.
                response = client.get(url, self.accept)
                _search_params(response.url)
                result.pages += 1
                if capture:
                    capture(result.pages, response.body)
                rows, next_page, total = parse_listing(response.body, response.url)
                if total is not None:
                    if expected is not None and expected != total:
                        raise FetchError("VIC record count changed during pagination")
                    expected = total
                for row in rows:
                    if row["external_id"] in seen_ids:
                        raise FetchError("VIC duplicate across pages; no partial save")
                    seen_ids.add(row["external_id"])
                    result.records.append(row)
                    if len(seen_ids) > cfg.max_records:
                        raise FetchError("VIC record limit exceeded")
                if expected is not None and len(seen_ids) > expected:
                    raise FetchError("VIC result count mismatch")
                if expected is not None and len(seen_ids) == expected:
                    break
                if not next_page and expected is not None:
                    raise FetchError("VIC incomplete pagination; no partial save")
                url = next_page

            if expected is not None and len(result.records) != expected:
                raise FetchError("VIC incomplete search result")

            # The listing already supplies all dates and source metadata.
            # Public detail enrichment adds descriptions; turn off with
            # source.options.fetch_details=false if needed.
            if self.source.options.get("fetch_details", True):
                for row in result.records:
                    response = client.get(row["tender_url"], self.accept)
                    if detail_id(response.url) != row["external_id"]:
                        raise FetchError("VIC detail redirected away from expected tender")
                    enrich_detail(row, response.body)

        if not result.records:
            result.warnings.append("Valid but empty VIC listing; previous records retained.")
        return result


# Also support the common class spelling used by the adapter registry.
VicHTMLAdapter = VICHTMLAdapter
