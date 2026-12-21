
import json
from datetime import datetime, timezone

from app.adapters.base import Adapter, FeedResult, public_url
from app.errors import FetchError
from app.http import FeedClient


HOST = "qtenders.hpw.qld.gov.au"

SEARCH_URL = (
    "https://qtenders.hpw.qld.gov.au/api/search/tenders"
)

PAGE_SIZE = 20


def payload(page):

    return {
        "agencyIds": [],
        "categoryIds": ["106", "57"],
        "keywords": "",
        "locationIds": [],
        "pageNumber": page,
        "pageSize": PAGE_SIZE,
        "productServiceIds": [],
        "sortBy": "Opens",
        "tenderStatusIds": ["1"]
    }


def timestamp(value):

    if not isinstance(value, str):
        raise FetchError("Missing QTenders timestamp")

    try:
        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if "T" not in value:
            raise ValueError()

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(
            timezone.utc
        ).isoformat()

    except ValueError:
        raise FetchError(
            "Invalid QTenders timestamp"
        ) from None


def parse_page(body, page):

    try:
        data = json.loads(body)

    except (ValueError, UnicodeError):
        raise FetchError(
            "Expected QTenders JSON response"
        ) from None

    if not isinstance(data, dict):
        raise FetchError("Invalid QTenders response")

    rows = data.get("tenders")
    total = data.get("totalCount")
    pages = data.get("totalPages")

    if (
        not isinstance(rows, list)
        or type(total) is not int
        or total < 0
        or type(pages) is not int
        or pages < 0
        or data.get("pageNumber") != page
        or data.get("pageSize") != PAGE_SIZE
        or type(data.get("hasNextPage")) is not bool
    ):
        raise FetchError("Invalid QTenders pagination")

    expected_pages = (
        total + PAGE_SIZE - 1
    ) // PAGE_SIZE

    if (
        pages != expected_pages
        and not (total == 0 and pages == 1)
    ):
        raise FetchError("QTenders page count mismatch")

    expected_rows = max(
        0,
        min(
            PAGE_SIZE,
            total - (page - 1) * PAGE_SIZE
        )
    )

    if (
        len(rows) != expected_rows
        or data["hasNextPage"] != (page < pages)
    ):
        raise FetchError("Incomplete QTenders page")

    records = []

    for raw in rows:

        if not isinstance(raw, dict):
            raise FetchError("Invalid QTenders record")

        ident = raw.get("id")

        title = raw.get("title")

        if (
            type(ident) is not int
            or ident <= 0
            or not isinstance(title, str)
            or not title.strip()
            or raw.get("isOpen") is not True
        ):
            raise FetchError(
                "Invalid QTenders tender identity or status"
            )

        categories = []

        for key in ("categories", "productsServices"):

            values = raw.get(key, [])

            if (
                not isinstance(values, list)
                or any(
                    not isinstance(v, str)
                    for v in values
                )
            ):
                raise FetchError(
                    "Invalid QTenders categories"
                )

            categories.extend(values)

        tender_url = public_url(
            raw.get("tenderPreviewUrl"),
            SEARCH_URL
        )

        if not tender_url:
            raise FetchError(
                "Missing QTenders tender URL"
            )

        records.append({

            "external_id": str(ident),

            "reference_no": (
                raw.get("buyersReference")
                or raw.get("vpReference")
            ),

            "title": title,

            "description": raw.get("details") or "",

            "organisation": (
                raw.get("businessName")
                or raw.get("issuerName")
            ),

            "country": "Australia",

            "state": "QLD",

            "location": None,

            "categories": list(
                dict.fromkeys(categories)
            ),

            "published_at": timestamp(
                raw.get("opens")
            ),

            "closing_at": timestamp(
                raw.get("closes")
            ),

            "status": "open",

            "tender_url": tender_url,

            "raw_payload": {
                k: v
                for k, v in raw.items()
                if k != "tenderAccessUrl"
            }
        })

    return records, total, pages


class QLDJSONAdapter(Adapter):

    accept = "application/json"

    def collect(
        self,
        cfg,
        client_factory=FeedClient,
        capture=None,
        validators=None
    ):

        result = FeedResult(
            warnings=[
                "QTenders public JSON search.",
                "Cross-source duplication with VendorPanel "
                "is possible.",
                "Naive API timestamps interpreted as UTC."
            ]
        )

        seen = set()
        expected = None

        with client_factory(
            cfg, self.source
        ) as client:

            for page in range(
                1, cfg.max_pages + 1
            ):

                response = client.post_json(
                    self.source.url,
                    self.accept,
                    payload(page)
                )

                if capture:
                    capture(page, response.body)

                rows, total, pages = parse_page(
                    response.body,
                    page
                )

                if expected is None:
                    expected = (total, pages)

                if expected != (total, pages):
                    raise FetchError(
                        "QTenders count changed during paging"
                    )

                if (
                    pages > cfg.max_pages
                    or total > cfg.max_records
                ):
                    raise FetchError(
                        "QTenders collection limit exceeded"
                    )

                for row in rows:

                    ident = row["external_id"]

                    if ident in seen:
                        raise FetchError(
                            "Duplicate QTenders record"
                        )

                    seen.add(ident)

                    result.records.append(row)

                result.pages += 1

                if page >= pages:

                    if len(seen) != total:
                        raise FetchError(
                            "Incomplete QTenders collection"
                        )

                    return result

        raise FetchError(
            "QTenders pagination limit exceeded"
        )
