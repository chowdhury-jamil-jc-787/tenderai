
import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from app.http import FeedClient
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.adapters.base import Adapter
from app.errors import FetchError
from app.normalization import date_parts


HOST = "www.tenders.tas.gov.au"
BASE = f"https://{HOST}"
SEARCH_URL = f"{BASE}/OpenForBids/List/Public/ClosingDate"
TIMEZONE = "Australia/Hobart"


def detail_id(href):
    try:
        url = urlsplit(urljoin(BASE, href or ""))

        if (
            url.scheme != "https"
            or url.hostname != HOST
            or url.port not in (None, 443)
            or url.username is not None
            or url.password is not None
        ):
            return None

        match = re.fullmatch(
            r"/OpenForBids/Details/(\d+)/?",
            url.path,
            re.I
        )

        return match.group(1) if match else None

    except ValueError:
        return None


class TASHTMLAdapter(Adapter):

    accept = "text/html, application/xhtml+xml"

    def start_url(self):
        return SEARCH_URL

    def collect(self, cfg, client_factory=FeedClient, capture=None, validators=None):
        from app.services.filters import electrical_match
        end = time.monotonic()+cfg.fetch_budget
        result = super().collect(cfg,client_factory,capture,validators)
        if result.not_modified or not self.source.options.get('fetch_details',True):
            return result
        # Construction packages often describe trade scope only on the detail page.
        # Rotate through the remaining notices without exceeding either worker budget.
        day = datetime.now(timezone.utc).date().toordinal()
        priority = re.compile(r'works?|construct|building|renovat|upgrade|refurb|fit.?out|maintenance|installation|plant|replac|rectification|residences',re.I)
        pool = [r for r in result.records if not electrical_match(r,SimpleNamespace(categories=()))]
        if not pool:
            return result
        start = (day*7)%len(pool)
        pool = sorted(pool[start:]+pool[:start], key=lambda r:not priority.search(r['title']))
        attempts = min(16,len(pool),max(0,cfg.max_pages-result.pages))
        if attempts<len(pool):
            result.warnings.append('TAS description checks are budgeted. All listing titles are checked.')
        with client_factory(cfg,self.source) as client:
            client.deadline=end
            client.last_request=time.monotonic()
            for row in pool[:attempts]:
                if end-time.monotonic()<cfg.delay_ms/1000+3:
                    result.warnings.append('TAS description checks stopped at time budget.')
                    break
                try:
                    response=client.get(row['tender_url'],self.accept)
                except FetchError as exc:
                    if exc.retry_after or 'HTTP 429' in str(exc):
                        raise
                    result.warnings.append('TAS details unavailable. Using verified listing fields.')
                    break
                result.pages+=1
                if detail_id(response.url)!=row['external_id']:
                    result.warnings.append('Unexpected TAS detail redirect. Using listing fields.')
                    break
                doc=BeautifulSoup(response.body,'html.parser')
                ref=doc.select_one('ul[name="UniqueId"]')
                title=doc.select_one('ul[name="TRTitle"]')
                if not (ref and title and row['reference_no']
                        and ref.get_text(strip=True)==row['reference_no']
                        and ' '.join(title.stripped_strings).casefold()==row['title'].casefold()):
                    result.warnings.append('TAS detail identity could not be verified.')
                    continue
                label=doc.select_one('label[for="Description"]')
                parent=label.find_parent(class_='itemrow') if label else None
                desc=parent.select_one('.richTextDisplay') if parent else None
                if desc:
                    row['description']=' '.join(desc.stripped_strings)[:32000]
        return result

    def parse(self, body, base):

        soup = BeautifulSoup(body, "html.parser")

        records = {}
        closing_at = None
        closing_known = False
        perpetual = False

        expected_ids = {
            detail_id(a["href"])
            for a in soup.select("a[href]")
        } - {None}

        parsed_ids = set()

        for row in soup.find_all("tr"):

            text = row.get_text(" ", strip=True)

            # Closing date group
            if text.lower().startswith("closes:"):

                closing_text = text.split(":", 1)[1].strip()

                perpetual = (
                    closing_text.casefold() == "perpetually open"
                )

                closing_at = None if perpetual else re.sub(
                    r",?\s+at\s+",
                    " ",
                    closing_text,
                    flags=re.I
                )

                if not perpetual and date_parts(
                    closing_at, TIMEZONE
                )[1] is None:
                    raise FetchError("Invalid TAS closing date")

                closing_known = True
                continue

            cells = row.find_all("td", recursive=False)

            if len(cells) < 4:
                continue

            link = next(
                (
                    a for a in cells[1].select("a[href]")
                    if detail_id(a["href"])
                ),
                None
            )

            if not link:
                continue

            external_id = detail_id(link["href"])

            full_title = link.get_text(" ", strip=True)

            if not full_title:
                raise FetchError("Missing TAS tender title")

            match = re.search(r"\(([^()]*)\)\s*$", full_title)

            reference = match.group(1) if match else None

            title = (
                full_title[:match.start()].strip()
                if match else full_title
            )

            parsed_ids.add(external_id)

            # Exclude demonstration notices
            if (
                (reference or "").casefold() == "demotender"
                or "demonstration notice" in title.casefold()
            ):
                continue

            if not closing_known:
                raise FetchError("Missing TAS closing date group")

            # Extract UNSPSC category
            category_text = cells[1].get_text(" ", strip=True)

            category = re.search(
                r"UNSPSC Category:\s*(.*)",
                category_text,
                re.I
            )

            categories = (
                [category.group(1).strip()]
                if category else []
            )

            opening_date = cells[3].get_text(" ", strip=True)

            if date_parts(opening_date, TIMEZONE)[1] is None:
                raise FetchError("Invalid TAS opening date")

            record = {
                "external_id": external_id,
                "reference_no": reference,
                "title": title,
                "description": "",
                "organisation": cells[2].get_text(
                    " ", strip=True
                ),
                "country": "Australia",
                "state": "TAS",
                "location": None,
                "categories": categories,
                "published_at": opening_date,
                "closing_at": closing_at,
                "status": "open",
                "tender_url": (
                    f"{BASE}/OpenForBids/Details/{external_id}"
                ),
                "raw_payload": {
                    "listing_text": text,
                    "perpetually_open": perpetual
                }
            }

            if (
                external_id in records
                and records[external_id] != record
            ):
                raise FetchError("Conflicting TAS tender records")

            records[external_id] = record

        if parsed_ids != expected_ids:
            raise FetchError(
                "Unparsed TAS tenders; refusing partial save"
            )

        if not expected_ids:
            page_text = soup.get_text(" ", strip=True)

            if not re.search(
                r"\b(?:no (?:current |matching |open )?"
                r"(?:tenders|results|records)"
                r"(?: found| available)?|0 results found)\b",
                page_text,
                re.I
            ):
                raise FetchError(
                    "TAS listing not recognised. "
                    "Check portal access or HTML structure."
                )

        # Follow publicly exposed next-page links.
        next_urls = set()

        for anchor in soup.select("a[href]"):

            label = anchor.get_text(" ", strip=True).lower()
            rel = anchor.get("rel", [])

            if "next" not in rel and label not in (
                "next", "next page", "next »"
            ):
                continue

            next_url = urljoin(base, anchor["href"])
            parts = urlsplit(next_url)

            if (
                parts.scheme != "https"
                or parts.hostname != HOST
                or parts.path.rstrip("/").lower()
                != urlsplit(SEARCH_URL).path.lower()
            ):
                raise FetchError("Unexpected TAS pagination URL")

            next_urls.add(next_url)

        if len(next_urls) > 1:
            raise FetchError("Ambiguous TAS pagination")

        next_page = next(iter(next_urls), None)

        return list(records.values()), next_page
