
"""
Queensland QTenders integration installer.

Run from the TenderAI backend root:
    python install_qld_adapter.py

Preserves existing TAS integration.
Does not modify the database or .env file.
"""

from pathlib import Path
import ast
import shutil
import datetime


ADAPTER = '''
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
        raise FetchError("QTenders timestamp missing")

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
        raise FetchError(
            "Invalid QTenders pagination metadata"
        )

    expected_pages = (
        total + PAGE_SIZE - 1
    ) // PAGE_SIZE

    if (
        pages != expected_pages
        and not (total == 0 and pages == 1)
    ):
        raise FetchError(
            "QTenders page count mismatch"
        )

    expected_rows = max(
        0,
        min(
            PAGE_SIZE,
            total - (page - 1) * PAGE_SIZE
        )
    )

    if (
        data["hasNextPage"] != (page < pages)
        or len(rows) != expected_rows
    ):
        raise FetchError(
            "Incomplete QTenders page"
        )

    records = []

    for raw in rows:

        if not isinstance(raw, dict):
            raise FetchError(
                "Invalid QTenders record"
            )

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
                "Unexpected QTenders identity or status"
            )

        categories = []

        for key in (
            "categories",
            "productsServices"
        ):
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
                "QTenders public preview URL missing"
            )

        record = {
            "external_id": str(ident),
            "title": title,

            "reference_no": (
                raw.get("buyersReference")
                or raw.get("vpReference")
            ),

            "organisation": (
                raw.get("businessName")
                or raw.get("issuerName")
            ),

            "description": (
                raw.get("details") or ""
            ),

            "country": "Australia",
            "state": "QLD",

            # Region labels are not verified site addresses.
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
                key: value
                for key, value in raw.items()
                if key != "tenderAccessUrl"
            }
        }

        records.append(record)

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
                "Naive API timestamps interpreted as UTC.",
                "Region labels retained in raw data."
            ]
        )

        ids = set()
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
                    capture(
                        page,
                        response.body
                    )

                rows, total, pages = parse_page(
                    response.body,
                    page
                )

                if expected is None:
                    expected = (total, pages)

                if expected != (total, pages):
                    raise FetchError(
                        "QTenders results changed "
                        "during paging; retry later"
                    )

                if (
                    total > cfg.max_records
                    or pages > cfg.max_pages
                ):
                    raise FetchError(
                        "QTenders collection limit exceeded"
                    )

                for row in rows:

                    ident = row["external_id"]

                    if ident in ids:
                        raise FetchError(
                            "Duplicate QTenders IDs "
                            "across pages"
                        )

                    ids.add(ident)

                    result.records.append(row)

                result.pages += 1

                if page >= pages:

                    if len(ids) != total:
                        raise FetchError(
                            "Incomplete QTenders collection"
                        )

                    return result

        raise FetchError(
            "QTenders page limit reached"
        )
'''


def replace_once(text, old, new, label):

    if text.count(old) != 1:
        raise RuntimeError(
            "Unexpected source version: " + label
        )

    return text.replace(old, new, 1)


def prepare(root):

    patches = {}

    def read(name):
        return (
            root / name
        ).read_text(encoding="utf-8")

    if (
        root / "app/adapters/qld_json.py"
    ).exists():

        raise RuntimeError(
            "QLD adapter already exists; "
            "no changes made."
        )

    # =============================================
    # 1. MODIFY HTTP CLIENT
    # =============================================

    name = "app/http.py"

    s = read(name)

    s = replace_once(
        s,
        "def _stream(self, target, headers):",
        'def _stream(self, target, headers, '
        'method="GET", payload=None):',
        name
    )

    s = replace_once(
        s,

        'with self.client.stream("GET", target, '
        'headers=headers, timeout=timeout) as response:',

        'with self.client.stream(method, target, '
        'headers=headers, timeout=timeout, '
        '**({"json": payload} if method == "POST" '
        'else {})) as response:',

        name
    )

    s = replace_once(
        s,

        "def get(self, url, accept, validators=None):",

        """def get(self, url, accept, validators=None):
        return self._request(
            url, accept, validators=validators
        )

    def post_json(self, url, accept, payload):
        return self._request(
            url, accept, method="POST", payload=payload
        )

    def _request(
        self, url, accept, validators=None,
        method="GET", payload=None
    ):""",

        name
    )

    s = replace_once(
        s,

        "with self._stream(target, headers) as response:",

        "with (self._stream(target, headers) "
        "if method == 'GET' else "
        "self._stream(target, headers, method, payload)) "
        "as response:",

        name
    )

    s = replace_once(
        s,

        "if status in {301,302,303,307,308}:",

        """if status in {301,302,303,307,308}:
                        if method == 'POST':
                            raise FetchError(
                                'Unexpected redirect from public POST endpoint'
                            )""",

        name
    )

    patches[name] = s

    # =============================================
    # 2. MODIFY ADAPTER REGISTRY
    # =============================================

    name = "app/adapters/registry.py"

    s = read(name)

    s = replace_once(
        s,

        "from app.adapters.json_api import JSONAdapter",

        "from app.adapters.json_api import JSONAdapter\n"
        "from app.adapters.qld_json import QLDJSONAdapter",

        name
    )

    s = replace_once(
        s,

        "elif source.format=='json':",

        "elif source.format == 'qld_json' "
        "and source.id == 'qld_tenders':\n"
        "        cls = QLDJSONAdapter\n"
        "    elif source.format=='json':",

        name
    )

    patches[name] = s

    # =============================================
    # 3. MODIFY CONFIGURATION VALIDATION
    # =============================================

    name = "app/config.py"

    s = read(name)

    s = replace_once(
        s,

        "                'deferred'\n",

        "                'qld_json',\n"
        "                'deferred'\n",

        name
    )

    s = replace_once(
        s,

        "            if obj.format == 'vic_html':",

        """            if obj.format == 'qld_json':
                from app.adapters.qld_json import SEARCH_URL, HOST

                if (
                    obj.id != 'qld_tenders'
                    or obj.url != SEARCH_URL
                    or obj.timezone != 'Australia/Brisbane'
                    or obj.default_status != 'open'
                    or any(
                        host != HOST
                        for host in obj.allowed_hosts
                    )
                ):
                    raise ValueError(
                        'QLD requires the public JSON search endpoint'
                    )

            if obj.format == 'vic_html':""",

        name
    )

    patches[name] = s

    # =============================================
    # 4. MODIFY SWAGGER SCHEMA
    # =============================================

    name = "app/openapi_schema.py"

    s = read(name)

    line = next(
        (
            x for x in s.splitlines()
            if "'format': string(enum=" in x
        ),
        None
    )

    if line is None or "'deferred'" not in line:

        raise RuntimeError(
            "Unexpected OpenAPI source enum"
        )

    s = replace_once(
        s,

        line,

        line.replace(
            "'deferred'",
            "'qld_json', 'deferred'"
        ),

        name
    )

    patches[name] = s

    # =============================================
    # 5. CREATE QUEENSLAND ADAPTER
    # =============================================

    patches[
        "app/adapters/qld_json.py"
    ] = ADAPTER

    # Validate all Python files before writing.
    for name, source in patches.items():

        ast.parse(
            source,
            filename=name
        )

    return patches


def main():

    root = Path.cwd()

    if not (root / "app" / "cli.py").exists():

        raise RuntimeError(
            "Run this installer from the "
            "TenderAI backend directory."
        )

    patches = prepare(root)

    # =============================================
    # BACKUP EXISTING FILES
    # =============================================

    backup = root / (
        "qld-backup-"
        + datetime.datetime.now().strftime(
            "%Y%m%d-%H%M%S"
        )
    )

    backup.mkdir()

    for name in patches:

        original = root / name

        if original.exists():

            target = backup / name

            target.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            shutil.copy2(
                original,
                target
            )

    # =============================================
    # APPLY ALL CHANGES
    # =============================================

    try:

        for name, source in patches.items():

            (root / name).write_text(
                source,
                encoding="utf-8"
            )

            print("Updated:", name)

    except Exception:

        # Restore original files on installation failure.
        for name in patches:

            target = backup / name
            original = root / name

            if target.exists():

                shutil.copy2(
                    target,
                    original
                )

            elif original.exists():

                original.unlink()

        raise

    print()
    print("Queensland adapter installed successfully!")
    print("Backup folder:", backup.name)
    print("Category filter: 106, 57")
    print("No database or .env changes were made.")
    print("Existing TAS adapter preserved.")
    print("Configure qld_tenders in .env before testing.")


if __name__ == "__main__":

    try:

        main()

    except (RuntimeError, OSError, SyntaxError) as exc:

        raise SystemExit(str(exc))
