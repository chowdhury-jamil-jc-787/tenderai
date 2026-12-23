"""TenderMate public tender reader. Install beside local_tenders.py and app/.

    python live_tenders.py --check-direct           # offline, synthetic data
    python live_tenders.py --check-access           # HTTPS using environment settings only
    python live_tenders.py --check-worker-access --source aus  # HTTPS with saved settings
    python live_tenders.py --direct                 # in-memory Flask preview
    python live_tenders.py --direct --source aus    # or vic
    python live_tenders.py --browser                # existing browser preview
    python live_tenders.py --check-browser
    python live_tenders.py --check-db
    python live_tenders.py --aus austender.xml --vic victoria.html

Direct AusTender uses Stipple. Set AUSTENDER_PROVIDER=rss for the original feed.
Default live mode is direct HTTPS on Linux and the local browser on Mac/Windows.
The explicit --save flag inserts missing notices per source. If one source fails
the other is still attempted, successful inserts remain and exit status is 1.
Do not use --save as a second scheduler. Use DirectSource with collector.collect
for the worker so the existing source leases, retry delays and history apply.
No automatic transport switching, account login, challenge handling or mail.
The worker access check reads the configured database without changing notices,
leases, job history or the schedule. It does not start a second worker.
"""
from __future__ import annotations

import argparse
import io
import json
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

try:
    import local_tenders as local
except ModuleNotFoundError as exc:
    if exc.name == "local_tenders":
        raise SystemExit("Place live_tenders.py beside local_tenders.py in the tenderai folder.") from None
    raise

from app.config import Settings
from app.adapters.base import FeedResult
from app.adapters.vic_html import parse_listing
from app.http import FeedClient, retry_after
from app.db import Database
from app.errors import FetchError, safe_error
from app.models import now
from app.normalization import date_parts, iso, normalize
from app.services.filters import electrical_match
from app.services import collector, lifecycle, settings_service
from app.services.paged_tender_queries import mobile_page

AUS, VIC = local.AUS, local.VIC
URLS = {AUS: local.RSS, VIC: local.SEARCH_URL}
LIMIT = 10_000_000
VIEWER = ("This XML file does not appear to have any style information associated "
          "with it. The document tree is shown below.")
ITEM_FIELDS = ("title", "link", "description", "guid", "pubDate")


def original_rss(data):
    """Brave's XML tree copies decoded HTML entities. Escape only field text.

    Require a complete rendered tree and the exact five fields in each item.
    Other documents go straight to the original defusedxml-based RSS reader.
    """
    if not data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(VIEWER.encode("ascii")):
        return data
    try:
        text = data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise FetchError("Save the copied AusTender text as UTF-8 or save the original XML.") from None
    lines = [line.strip() for line in text[len(VIEWER):].splitlines() if line.strip()]
    if (len(lines) < 17 or not lines[0].startswith("<rss ") or lines[1] != "<channel>"
            or lines[-2:] != ["</channel>", "</rss>"] or "<item>" not in lines):
        raise FetchError("The copied AusTender tree is incomplete. Save the original RSS XML.")
    first = lines.index("<item>")
    head = lines[:first]
    if (first != 8 or not head[2].startswith("<atom:link ")
            or head[3] != "<title>AusTender Current ATM List</title>"
            or head[4] != "<language>en-AU</language>"
            or head[5] != "<link>https://www.tenders.gov.au/Atm/List</link>"
            or not re.fullmatch(r"<lastBuildDate>[^<>]+</lastBuildDate>", head[6])
            or head[7] != "<description>AusTender Current ATM List</description>"):
        raise FetchError("Unexpected AusTender viewer format. Save the original RSS XML.")
    out = ['<rss version="2.0">', "<channel>", *head[3:]]
    blocks = lines[first:-2]
    size = len(ITEM_FIELDS) + 2
    if len(blocks) % size:
        raise FetchError("A copied RSS item is incomplete. Save the original XML.")
    for index in range(0, len(blocks), size):
        block = blocks[index:index + size]
        if block[0] != "<item>" or block[-1] != "</item>":
            raise FetchError("Copied RSS item boundaries are missing.")
        out.append("<item>")
        for field, line in zip(ITEM_FIELDS, block[1:-1], strict=True):
            start, end = "<" + field + ">", "</" + field + ">"
            if not line.startswith(start) or not line.endswith(end):
                raise FetchError("Unexpected copied RSS fields. Save the original XML.")
            out.append(start + escape(line[len(start):-len(end)]) + end)
        out.append("</item>")
    out.extend(["</channel>", "</rss>"])
    print("AusTender | recognized copied XML viewer text")
    return "\n".join(out).encode("utf-8")


def brave_path():
    """Retain the existing Windows entry point used by the local worker."""
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(key)
        if root:
            path = Path(root) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
            if path.is_file():
                return str(path)
    raise FetchError("Brave was not found in a standard Windows folder. Use --aus and/or --vic with saved files.")


def browser_environment():
    """Pass only system paths and locale settings to the browser process."""
    allowed = {"ALLUSERSPROFILE", "APPDATA", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
               "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "OS", "PATH", "PATHEXT",
               "PROCESSOR_ARCHITECTURE", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "PROGRAMW6432", "PUBLIC", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP",
               "USERDOMAIN", "USERNAME", "USERPROFILE", "WINDIR", "SESSIONNAME", "LANG", "HOME",
               "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
               "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "FONTCONFIG_PATH", "FONTCONFIG_FILE"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def _mac_brave():
    for folder in (Path("/Applications"), Path.home() / "Applications"):
        binary = folder / "Brave Browser.app/Contents/MacOS/Brave Browser"
        if binary.is_file() and os.access(binary, os.X_OK):
            return str(binary)
    return None


def browser_label():
    if sys.platform == "win32":
        return "Windows | visible Brave"
    if sys.platform == "darwin":
        return "macOS | visible Brave" if _mac_brave() else "macOS | visible Chromium"
    if sys.platform.startswith("linux"):
        return "Linux | headless Chromium"
    raise FetchError("The live browser supports Windows, macOS and Linux. Use --aus or --vic for files.")


def browser_options():
    """Shared by the reader, deployment check and scheduled browser adapter."""
    browser_label()  # Reject unsupported live platforms before starting a browser.
    options = {"chromium_sandbox": True, "env": browser_environment(), "timeout": 30000}
    if sys.platform == "win32":
        return dict(options, executable_path=brave_path(), headless=False)
    if sys.platform == "darwin":
        executable = _mac_brave()
        if executable:
            return dict(options, executable_path=executable, headless=False)
        return dict(options, channel="chromium", headless=False)

    binary = os.environ.get("TENDER_CHROMIUM_EXECUTABLE", "").strip()
    if binary:
        path = Path(binary)
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise FetchError("TENDER_CHROMIUM_EXECUTABLE must point to an executable Chromium file using an absolute path.")
        return dict(options, executable_path=str(path), headless=True)
    # The full Playwright browser also supports headless operation without a display.
    return dict(options, channel="chromium", headless=True)


def _playwright_api():
    try:
        from playwright import sync_api
    except ImportError:
        raise FetchError("Playwright is unavailable. Run python -m pip install -r requirements.txt in this environment.") from None
    return sync_api


def browser_preflight():
    """Check configuration and Python dependencies without opening a portal."""
    _playwright_api()
    browser_options()
    return browser_label()


def _launch_error(exc):
    """Give actionable diagnostics without printing browser launch arguments or environment."""
    message = str(exc).lower()
    if sys.platform == "win32":
        return "Brave could not start. Check the installation and the signed-in Windows desktop session."
    if sys.platform == "darwin":
        return ("Could not start a visible macOS browser. Check Brave, or run "
                "python -m playwright install chromium --no-shell if Brave is absent.")
    if "executable doesn't exist" in message or "executable does not exist" in message:
        return ("Chromium is missing. Run python -m playwright install chromium --no-shell "
                "as the worker user and check PLAYWRIGHT_BROWSERS_PATH.")
    if "error while loading shared libraries" in message or "missing dependencies" in message:
        return "Chromium needs additional Linux system libraries. Check the VPS browser installation step."
    if any(token in message for token in ("no usable sandbox", "sandboxing", "failed to move to new namespace",
                                          "running as root", "sandbox_host_linux")):
        return ("Chromium could not start its sandbox. Check that the VPS allows sandboxed Chromium "
                "under the non-root worker account.")
    return ("Chromium could not start. Check the Linux browser, shared libraries, sandbox support "
            "and permissions for the worker account.")


@contextmanager
def browser_session():
    """Open a fresh, sandboxed browser and close it even if a source fails."""
    api = _playwright_api()
    options = browser_options()
    try:
        with api.sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(**options)
            except api.Error as exc:
                raise FetchError(_launch_error(exc)) from None
            try:
                yield browser
            finally:
                browser.close()
    except api.Error:
        raise FetchError(f"{browser_label()} session failed. Run python live_tenders.py --check-browser.") from None
    except OSError:
        raise FetchError("Playwright could not run its local driver. Check the platform libraries and executable permissions.") from None


def check_browser():
    """Exercise the real browser and renderer without using a database or either portal."""
    print(f"CHECK | {browser_label()} | offline test page", flush=True)
    with browser_session() as browser:
        context = browser.new_context(accept_downloads=False, offline=True)
        try:
            page = context.new_page()
            page.set_content("<!doctype html><title>TenderMate</title><main>Ready</main>", timeout=10000)
            if page.title() != "TenderMate" or page.locator("main").inner_text(timeout=5000) != "Ready":
                raise FetchError("The browser did not render the test page.")
            version = browser.version
        finally:
            context.close()
    print(f"Browser check passed | {browser_label()} | engine {version}", flush=True)


def _access_error(label, response):
    """Report a refused request without logging response bodies, URLs or cookies."""
    headers = response.headers
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    code = response.status_code if hasattr(response, "status_code") else response.status
    fields = [f"{label} returned HTTP {code} or a verification page.", f"UTC={timestamp}"]
    if headers.get("cf-mitigated", "").lower() == "challenge":
        fields.append("verification=challenge")
    # Only copy provider-issued identifiers with known-safe formats. Keep
    # remote strings and all page text out of Actions output and job history.
    for key, pattern in (
        ("cf-ray", r"[0-9a-fA-F]{12,32}(?:-[A-Z]{3})?"),
        ("x-amz-cf-id", r"[A-Za-z0-9_-]{32,96}={0,2}"),
        ("x-amz-cf-pop", r"[A-Z]{3}[0-9]{1,3}-[A-Z][0-9]{1,3}"),
    ):
        value = headers.get(key, "")
        if re.fullmatch(pattern, value):
            fields.append(f"{key}={value}")
    wait = retry_after(headers.get("retry-after"))
    if wait is not None and 0 <= wait <= 31536000:
        fields.append(f"retry_after_seconds={wait}")
    message = " ".join(fields)
    # The check-only workflow filters listing data on stdout. This diagnostic
    # contains only the fixed portal label, status, time and fields above.
    print(f"Portal access | {message}", file=sys.stderr, flush=True)
    return FetchError(message, wait if wait is not None and 0 <= wait <= 31536000 else None)


def read_public_page(browser, sid, *, detail=None, timeout_ms=30000):
    """Read one main document. Do not interact with access-denied or verification pages."""
    if sid not in URLS:
        raise FetchError("Unknown browser source.")
    label, url = local.LABEL[sid], URLS[sid]
    if detail is not None:
        if sid == AUS:
            allowed = local.AUS_LINK.fullmatch(detail)
        else:
            allowed = re.fullmatch(r"https://www\.tenders\.vic\.gov\.au/tender/view\?id=[0-9]+", detail)
        if not allowed:
            raise FetchError("Unexpected public detail link.")
        label, url = label + " detail", detail
    context = browser.new_context(accept_downloads=False)
    try:
        page = context.new_page()
        response = page.goto(url, wait_until="commit", timeout=timeout_ms)
        if response is None:
            raise FetchError(f"{label} did not return a document.")
        print(f"{label} | HTTP {response.status}", flush=True)
        if response.status != 200 or response.headers.get("cf-mitigated", "").lower() == "challenge":
            raise _access_error(label, response)
        if response.request.redirected_from is not None or response.url != url:
            raise FetchError(f"{label} redirected away from the requested public listing.")
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        expected = ({"text/xml", "application/xml", "application/rss+xml"} if sid == AUS and detail is None
                    else {"text/html", "application/xhtml+xml"})
        if mime not in expected:
            raise FetchError(f"{label} returned an unexpected document type.")
        length = response.headers.get("content-length", "")
        if length.isdecimal() and (len(length) > 12 or int(length) > LIMIT):
            raise FetchError(f"{label} response is larger than allowed.")
        body = response.body()
        if not body.strip() or len(body) > LIMIT:
            raise FetchError(f"{label} returned an empty or oversized document.")
        if _is_block_page(body):
            raise _access_error(label, response)
        return body
    finally:
        context.close()


def live_data(selected):
    api = _playwright_api()
    data, problems = {}, []
    with browser_session() as browser:
        for sid in selected:
            try:
                data[sid] = read_public_page(browser, sid)
            except FetchError as exc:
                problems.append(str(exc))
            except api.TimeoutError:
                problems.append(f"{local.LABEL[sid]} timed out.")
            except api.Error:
                problems.append(f"{local.LABEL[sid]} could not load the public document.")
    if problems:
        raise FetchError(" ".join(problems) + " This source was not imported.")
    return data


def check_db(cfg):
    """Use the same read-only query as the mobile list. Never run schema setup here."""
    db = Database(cfg)
    try:
        print("READ ONLY | configured database | Opening tab | no portal requests")
        for sid in URLS:
            source = collector.source_for(cfg, sid)
            day = now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(source.timezone)).date()
            start = day - timedelta(days=cfg.retention_days or 10)
            query = {"tab": "opening", "source_id": sid, "published_from": start.isoformat(),
                     "published_to": day.isoformat(), "limit": min(cfg.page_size, 10)}
            result = mobile_page(db, cfg, query)
            today = mobile_page(db, cfg, {"source_id": sid, "tab": "opening", "published_date": "today"})
            print(f"{local.LABEL[sid]} | {start} through {day}: {result['total']} | Today: {today['total']}")
            for row in result["results"]:
                print("  " + " ".join(row["title"].split())[:160])
    finally:
        db.engine.dispose()


def _validate_source(source):
    sid = source.id
    if (sid not in URLS or source.url != URLS[sid]
            or source.format != ("rss" if sid == AUS else "vic_html")):
        raise FetchError("Expected the configured AusTender RSS or filtered Victoria open tender search.")
    if not source.enabled:
        raise FetchError(f"{local.LABEL[sid]} is disabled.")


def _is_block_page(data):
    start = data[:65536].lower()
    return any(marker in start for marker in (
        b"<title>just a moment", b"<title>access denied", b"window._cf_chl_opt",
        b"<title>attention required! | cloudflare", b"cloudfront wasn't able",
        b"<title>error: the request could not be satisfied", b"cf-chl-widget",
    ))


class _DocumentClient(FeedClient):
    """Reuse the backend's HTTPS allowlist, DNS checks, budget and rate limiting."""

    def document(self, url, *, detail=False):
        sid = self.source.id
        label = local.LABEL[sid] + (" detail" if detail else "")
        if detail:
            allowed = (local.AUS_LINK.fullmatch(url) if sid == AUS else
                       re.fullmatch(r"https://www\.tenders\.vic\.gov\.au/tender/view\?id=[0-9]+", url))
            if not allowed:
                raise FetchError("Unexpected public detail URL.")
        elif sid == VIC:
            # The parser rebuilds pagination from the original search parameters.
            # Never forward an arbitrary URL or altered filter from a listing.
            base = urlsplit(URLS[VIC])
            page = urlsplit(url)
            original = parse_qs(base.query, keep_blank_values=True)
            query = parse_qs(page.query, keep_blank_values=True)
            number = query.pop("page", None)
            original.pop("page", None)
            if (page[:3] != base[:3] or page.fragment or query != original
                    or not number or len(number) != 1 or not re.fullmatch(r"[0-9]{0,9}", number[0])):
                raise FetchError("Victoria pagination changed the configured search.")
        elif url != URLS[AUS]:
            raise FetchError("Unexpected RSS endpoint.")

        rss = sid == AUS and not detail
        types = (("application/rss+xml", "application/xml", "text/xml") if rss
                 else ("text/html", "application/xhtml+xml"))
        def inspect_headers(response):
            # Reject redirects and wrong document types before parsing any listing.
            status = response.status_code
            print(f"{label} | HTTP {status}", flush=True)
            if status != 200 or response.headers.get("cf-mitigated", "").lower() == "challenge":
                raise _access_error(label, response)
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if rss and mime in {"text/html", "application/xhtml+xml"}:
                raise FetchError("AusTender returned HTTP 200 with HTML instead of RSS. "
                                 "The feed could not be verified.")
            if mime not in types:
                raise FetchError(f"{label} returned an unexpected document type.")
            length = response.headers.get("content-length", "")
            if length.isdecimal() and (len(length) > 12 or int(length) > self.cfg.max_bytes):
                raise FetchError(f"{label} exceeded the document limit.")

        self.client.event_hooks["response"] = [inspect_headers]
        self.client.cookies.clear()
        response = self.get(url, ", ".join(types))
        body = response.body
        if not body.strip():
            raise FetchError(f"{label} returned an empty document.")
        if _is_block_page(body):
            raise FetchError(f"{label} returned a verification or access denied page.")
        return body


def _direct_listing(client, source, cfg, capture):
    """Require a complete listing before returning any tender to the collector."""
    sid = source.id
    if sid == AUS:
        body = client.document(URLS[AUS])
        rows = local.read_aus(body, source)
        if not rows or len(rows) > cfg.max_records:
            raise FetchError("Empty or oversized AusTender feed. Existing notices retained.")
        if capture:
            capture(1, body)
        return FeedResult(records=rows, pages=1)

    rows, seen, ids = [], set(), set()
    url, expected = URLS[VIC], None
    while url:
        if url in seen or len(seen) >= cfg.max_pages:
            raise FetchError("Victoria pagination loop or page limit. No partial save.")
        seen.add(url)
        body = client.document(url)
        page, following, total = parse_listing(body, url)
        if total is None or total > cfg.max_records or (expected is not None and total != expected):
            raise FetchError("Victoria count missing, inconsistent or too large.")
        expected = total
        if not page:
            # Only an explicit zero on the public search results counts as an empty day.
            if (len(seen) != 1 or expected != 0 or following
                    or not re.search(rb"Records\s*:\s*0\b", body, re.I)
                    or not re.search(rb"Search Results", body, re.I)):
                raise FetchError("Victoria returned an unverified empty search.")
        for row in page:
            if row["external_id"] in ids:
                raise FetchError("Duplicate Victoria notice across search pages.")
            ids.add(row["external_id"])
            rows.append(row)
        if len(rows) > expected or (len(rows) == expected and following):
            raise FetchError("Victoria listing count mismatch.")
        if capture:
            capture(len(seen), body)
        url = following
    if len(rows) != expected:
        raise FetchError("Incomplete Victoria listing. No partial save.")
    return FeedResult(records=rows, pages=len(seen))


def _add_details(result, client, source, cfg, db):
    # Share the project's existing identity matching and date extraction.
    # These helpers parse HTML without launching Playwright.
    from app.adapters.local_brave import _detail, _existing, _fill_missing
    sid = source.id
    at = now()
    cutoff = lifecycle.release_cutoff(cfg, sid, at)
    candidates = {}
    seen = set()
    for row in result.records:
        row["raw_payload"]["import_method"] = "direct public HTTPS"
        record = normalize(row, source)
        key = record["identity_key"]
        if not key or key in seen:
            raise FetchError("Missing or duplicate notice identity.")
        seen.add(key)
        if record["published_at"] and record["published_at"] > at:
            raise FetchError("Future publication date.")
        if electrical_match(record, SimpleNamespace(categories=())):
            candidates[key] = row, record

    previous = _existing(db, source, list(candidates), cfg.batch_size)
    order = sorted(candidates, key=lambda key: (
        key in previous and previous[key].closing_date is not None,
        -(candidates[key][1]["published_at"] or datetime.min).toordinal()))
    details = source.options.get("fetch_details", True)
    missed = retained = undated = 0
    for key in order:
        row, record = candidates[key]
        old = previous.get(key)
        recent = not cutoff or not record["expires_at"] or record["expires_at"] >= cutoff
        wanted = sid == VIC or ("/Atm/Show/" in row["tender_url"] and not record["closing_date"])
        if (recent and wanted and details and result.pages < cfg.max_pages
                and client.deadline - time.monotonic() > 3 + cfg.delay_ms / 1000):
            try:
                payload = client.document(row["tender_url"], detail=True)
                result.pages += 1
                if not _detail(sid, row, payload):
                    missed += 1
            except FetchError as exc:
                # Stop optional enrichment for this run. Never discard a valid listing
                # or erase a known deadline because a detail request failed.
                details = False
                result.warnings.append(f"Detail checks stopped. {safe_error(exc)[:180]}")
        _fill_missing(row, old, source.timezone)
        if row["raw_payload"].get("closing_origin"):
            retained += 1
        if recent and not date_parts(row.get("closing_at"), source.timezone)[1]:
            undated += 1
    if missed:
        result.warnings.append(f"{missed} detail pages did not match the listing.")
    if retained:
        result.warnings.append(f"Kept {retained} previously recorded deadlines.")
    if undated:
        result.warnings.append(f"{undated} electrical notices have no confirmed closing date.")


STIPPLE_API = "https://www.stipple.sh/v1/tenders"
STIPPLE_LIMIT = 100


def austender_provider():
    """The scheduled direct reader uses the public Stipple API by default."""
    provider = os.getenv("AUSTENDER_PROVIDER", "stipple").strip().lower()
    if provider not in ("stipple", "rss"):
        raise FetchError("AUSTENDER_PROVIDER must be stipple or rss.")
    return provider


def _stipple_response(response):
    status = response.status_code
    print(f"AusTender | HTTP {status}", flush=True)
    if status != 200:
        raise FetchError(f"Stipple HTTP {status} fetching AusTender notices.",
                         retry_after(response.headers.get("retry-after")))
    if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise FetchError("Stipple did not return JSON.")


def _stipple_page(body, offset, at, maximum):
    try:
        page = json.loads(body)
    except (ValueError, RecursionError):
        raise FetchError("Invalid Stipple JSON.") from None
    if not isinstance(page, dict) or page.get("sandbox") or page.get("stale") is not False:
        raise FetchError("Stipple snapshot is stale, synthetic or missing freshness data.")
    try:
        stamp = datetime.fromisoformat(page["as_of"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        age = at - stamp.astimezone(timezone.utc).replace(tzinfo=None)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise FetchError("Invalid Stipple refresh timestamp.") from None
    if not -timedelta(minutes=10) <= age <= timedelta(hours=72):
        raise FetchError("Stipple snapshot is over 72 hours old or dated in the future.")
    coverage = page.get("coverage") or {}
    if not isinstance(coverage, dict) or not isinstance(coverage.get("sources_empty") or [], list) or any(
            (item.get("source") if isinstance(item, dict) else item) == AUS
            for item in (coverage.get("sources_empty") or [])):
        raise FetchError("Stipple reported no AusTender coverage.")
    total, items = page.get("total"), page.get("results")
    if (type(total) is not int or not 0 < total <= maximum or page.get("offset") != offset
            or not isinstance(items, list) or not 0 < len(items) <= min(STIPPLE_LIMIT, total - offset)):
        raise FetchError("Empty, incomplete or oversized Stipple page.")
    return (total, page["as_of"], coverage.get("run_id")), items


def _stipple_day(value):
    if value in (None, ""):
        return None
    try:
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise FetchError("Invalid Stipple notice date.")


def _stipple_notice(item, stamp, today):
    if (not isinstance(item, dict) or item.get("source_id", item.get("source")) != AUS
            or item.get("kind") != "tender" or item.get("jurisdiction", "AU") != "AU"):
        raise FetchError("Unexpected source or notice type in Stipple results.")
    key = item.get("page_key")
    link = item.get("stipple_url")
    if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32,64}", key)
            or not isinstance(link, str) or len(link) > 2048
            or not re.fullmatch(r"https://www\.stipple\.sh/tenders/au/[a-z0-9-]+-" + key +
                                r"(?:\?[A-Za-z0-9_.%&=+-]*)?", link)):
        raise FetchError("Invalid Stipple notice identity or detail link.")
    title = item.get("title")
    categories = item.get("categories") or []
    if (not isinstance(title, str) or not title.strip()
            or not isinstance(categories, list) or not all(isinstance(v, str) for v in categories)
            or any(item.get(k) is not None and not isinstance(item[k], str)
                   for k in ("ref", "buyer", "description"))):
        raise FetchError("Invalid Stipple notice fields.")
    published = _stipple_day(item.get("published_date"))
    closing = _stipple_day(item.get("closing_date"))
    if published and published > today:
        raise FetchError("Future Stipple publication date.")
    return {
        "external_id": "stipple:" + key, "reference_no": (item.get("ref") or "").strip() or None,
        "title": title, "organisation": item.get("buyer"), "description": item.get("description"),
        "country": "Australia", "categories": categories, "tender_url": link,
        "published_at": iso(published), "closing_at": iso(closing),
        "status": "closed" if closing and closing < today else "open",
        "raw_payload": {"import_method": "Stipple public API", "page_key": key,
                        "stipple_url": link, "as_of": stamp},
    }


def _stipple_existing(db, source, rows, batch_size):
    """Match saved page IDs first, then unambiguous legacy AusTender notices."""
    if db is None:
        return
    from sqlalchemy import or_, select
    from app.models import Tender
    from app.adapters.local_brave import _fill_missing

    zone = ZoneInfo(source.timezone)
    saved = {}
    with db.transaction() as session:
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            ids = [r["external_id"] for r in batch]
            refs = [r["reference_no"] for r in batch if r["reference_no"]]
            matches = select(Tender).where(Tender.source_id == AUS, or_(
                Tender.external_id.in_(ids), Tender.reference_no.in_(refs)))
            for old in session.scalars(matches):
                saved[old.id] = old

    by_key, by_ref = {}, {}
    for old in saved.values():
        fields = (old.raw_payload or {}).get("fields") or {}
        page_key = fields.get("page_key")
        if page_key:
            by_key.setdefault("stipple:" + page_key, []).append(old)
        elif (old.external_id or "").startswith("stipple:"):
            by_key.setdefault(old.external_id, []).append(old)
        elif old.reference_no and old.published_at and local.AUS_LINK.fullmatch(old.external_id or ""):
            by_ref.setdefault((old.reference_no.casefold(), local.local_day(old.published_at, zone)), []).append(old)

    used = set()
    for row in rows:
        matches = by_key.get(row["external_id"], [])
        if not matches and row["reference_no"]:
            same_ref = by_ref.get((row["reference_no"].casefold(), row["published_at"]), [])
            matches = [old for old in same_ref if old.title.casefold() == row["title"].casefold()
                       or (old.organisation and old.organisation.casefold() ==
                           (row["organisation"] or "").casefold())]
        if not matches:
            continue
        if len(matches) != 1 or matches[0].id in used:
            raise FetchError("Ambiguous AusTender notice match. No changes saved.")
        old = matches[0]
        used.add(old.id)
        row["external_id"] = old.external_id
        if local.AUS_LINK.fullmatch(old.tender_url or ""):
            row["tender_url"] = old.tender_url
        if old.published_at and not row["published_at"]:
            row["published_at"] = iso(old.published_at)
        elif old.published_at and local.local_day(old.published_at, zone) == row["published_at"]:
            if (old.raw_payload or {}).get("normalization", {}).get("published_precision") != "date":
                row["published_at"] = iso(old.published_at)
        if old.closing_at and iso(old.closing_date) == row["closing_at"]:
            row["closing_at"] = iso(old.closing_at)
        _fill_missing(row, old, source.timezone)


def _stipple_collect(cfg, source, db, capture):
    # Never send portal cookies, validators or credentials to this provider.
    endpoint = replace(source, url=STIPPLE_API, allowed_hosts=("www.stipple.sh",))
    at = now()
    today = at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(source.timezone)).date()
    result = FeedResult()
    snapshot = None
    seen = set()
    with FeedClient(cfg, endpoint) as client:
        client.client.event_hooks["response"].append(_stipple_response)
        while snapshot is None or len(seen) < snapshot[0]:
            if result.pages >= cfg.max_pages:
                raise FetchError("Stipple pagination exceeds the configured page limit.")
            offset = len(seen)
            url = f"{STIPPLE_API}?source=austender&kind=tender&limit={STIPPLE_LIMIT}&offset={offset}"
            client.client.cookies.clear()
            body = client.get(url, "application/json").body
            header, items = _stipple_page(body, offset, at, cfg.max_records)
            if snapshot is not None and snapshot != header:
                raise FetchError("Stipple snapshot changed between pages. No partial save.")
            snapshot = header
            result.pages += 1
            for item in items:
                row = _stipple_notice(item, header[1], today)
                if row["external_id"] in seen:
                    raise FetchError("Repeated Stipple page or notice. No partial save.")
                seen.add(row["external_id"])
                result.records.append(row)
            if capture:
                capture(result.pages, body)
            client.remaining()
    undated = sum(not row["published_at"] for row in result.records)
    if undated:
        result.warnings.append(f"Kept {undated} notice(s) without a publication date.")
    print(f"Stipple | total {len(seen)} | pages {result.pages} | refreshed {snapshot[1]}", flush=True)
    _stipple_existing(db, source, result.records, cfg.batch_size)
    return result


class DirectSource:
    """Pass as adapter=DirectSource(source, db) to the existing leased collector."""

    def __init__(self, source, db=None):
        self.source = source
        self.db = db

    def collect(self, cfg, capture=None):
        _validate_source(self.source)
        bounded = replace(cfg, max_bytes=min(cfg.max_bytes, LIMIT))
        if self.source.id == AUS and austender_provider() == "stipple":
            return _stipple_collect(bounded, self.source, self.db, capture)
        with _DocumentClient(bounded, self.source) as client:
            result = _direct_listing(client, self.source, bounded, capture)
            _add_details(result, client, self.source, bounded, self.db)
        return result


def direct_preview(cfg, source_id, *, db=None):
    """Read one listing. An optional worker database supplies previous details only."""
    cfg = replace(cfg, geo_checks_per_run=0, electrical_ingest=True)
    result = DirectSource(collector.source_for(cfg, source_id), db).collect(cfg)
    with redirect_stdout(io.StringIO()):
        prepared = local.prepare_import(cfg, {source_id: result.records}, now()) if result.records else {}
    report = dict(source_id=source_id, received=len(result.records), eligible=len(prepared.get(source_id, {})),
                  warnings=result.warnings, database_changes=False)
    if source_id == AUS:
        report.update(provider=austender_provider(), pages=result.pages)
    return report


def _check_direct():
    """Offline parser self-test for CI. Never load credentials or connect to any host."""
    from app.config import Source
    link = "https://www.tenders.gov.au/Atm/Show/00000000-0000-0000-0000-000000000001"
    feed = f"""<rss version="2.0"><channel><title>AusTender Current ATM List</title>
    <link>https://www.tenders.gov.au/Atm/List</link><item><title>TEST01: Electrical supply</title>
    <description>Lighting</description><link>{link}</link><guid>{link}</guid>
    <pubDate>Thu, 01 Jan 2026 00:00:00 GMT</pubDate></item></channel></rss>"""
    listing = b"""<main id="content"><h2>Search Results</h2><table>
    <tr id="tenderRow1" data-tender-code="TEST02"><td>
    <a class="tenderRowTitle" href="/tender/view?id=1">Lighting</a>
    <span class="tender-row-state">Open</span><span class="opening_date">01/01/2026</span>
    <span class="closing_date">31/01/2026</span>
    <div class="line-item-detail">Issued by: Test agency</div>
    <div class="line-item-detail">UNSPSC 1: 39000000 - Electrical Systems - 100%</div>
    </td></tr></table><div class="paging">Records: 1</div></main>"""
    key = "a" * 32
    item = dict(source_id=AUS, kind="tender", page_key=key, title="Lighting",
                published_date="2026-01-01", closing_date="2026-01-31",
                stipple_url="https://www.stipple.sh/tenders/au/lighting-" + key)
    payload = dict(total=1, offset=0, results=[item], stale=False, as_of="2026-01-02T00:00:00Z")
    header, items = _stipple_page(json.dumps(payload), 0, datetime(2026, 1, 2), 10)
    row = _stipple_notice(items[0], header[1], date(2026, 1, 2))
    if row["external_id"] != "stipple:" + key or row["published_at"] != "2026-01-01":
        raise FetchError("Offline Stipple parser check failed.")
    print("Stipple | synthetic listing parsed | no network or database")
    for sid, body in ((AUS, feed.encode()), (VIC, listing)):
        source = Source(sid, local.LABEL[sid], "rss" if sid == AUS else "vic_html",
                        website=URLS[sid], url=URLS[sid], enabled=True, default_status="open")
        fixture = SimpleNamespace(document=lambda url: body)
        result = _direct_listing(fixture, source, SimpleNamespace(max_pages=2, max_records=10), None)
        if len(result.records) != 1 or result.records[0]["external_id"] != (link if sid == AUS else "1"):
            raise FetchError("Offline direct parser check failed.")
        print(f"{source.name} | synthetic listing parsed | no network or database")


def args_for_cli():
    parser = argparse.ArgumentParser(description="TenderMate direct public tender collection")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-db", action="store_true", help="Read current opening counts and titles")
    checks.add_argument("--check-browser", action="store_true", help="Offline browser smoke test")
    checks.add_argument("--check-direct", action="store_true", help="Offline Stipple, RSS and Victoria parser checks")
    checks.add_argument("--check-access", action="store_true",
                        help="Probe with environment settings only, without database access")
    checks.add_argument("--check-worker-access", action="store_true",
                        help="Probe using the worker's saved settings and existing details (read only)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--direct", action="store_true", help="Use direct HTTPS (default on Linux)")
    mode.add_argument("--browser", action="store_true", help="Use the existing public browser reader")
    parser.add_argument("--source", choices=("aus", "vic"), help="Limit live reads to one source")
    parser.add_argument("--save", action="store_true", help="Insert missing notices into the configured database")
    parser.add_argument("--aus", type=Path, metavar="FILE", help="Saved AusTender RSS XML or copied viewer")
    parser.add_argument("--vic", type=Path, metavar="FILE", help="Saved filtered Victoria results HTML")
    args = parser.parse_args()
    files = args.aus or args.vic
    if (args.check_db or args.check_browser or args.check_direct) and (
            files or args.source or args.direct or args.browser or args.save):
        parser.error("Run each offline or database check on its own.")
    if (args.check_access or args.check_worker_access) and (files or args.save or args.browser):
        parser.error("Access checks use direct HTTPS and cannot save notices or read files.")
    if files and (args.direct or args.browser or args.source):
        parser.error("Choose saved files or live collection, not both.")
    return args


def _probes(cfg, selected, *, db=None):
    failed = False
    for sid in selected:
        try:
            report = direct_preview(cfg, sid, db=db)
        except Exception as exc:
            failed = True
            report = dict(source_id=sid, error=safe_error(exc), database_changes=False)
            if isinstance(exc, FetchError):
                # app.http labels explicit refusal messages without logging provider HTML.
                reason = re.search(r"\bdenial=([a-z-]+)\b", report["error"])
                if reason and reason[1] in {"country-restriction", "verification-required",
                                            "access-denied", "request-blocked", "unspecified"}:
                    report["denial"] = reason[1]
                if exc.retry_after is not None:
                    report["retry_after_seconds"] = exc.retry_after
        print(json.dumps(report, indent=2), flush=True)
    return int(failed)


def check_worker_access(base, selected):
    """Apply the same database overrides as the scheduler before validating each source."""
    db = Database(base)
    try:
        # Never initialize a schema or fall back to .env on a database failure.
        cfg = settings_service.effective_config(db, base)
        print("READ ONLY | worker settings | direct HTTPS | no job or schedule changes", flush=True)
        for sid in selected:
            initial = base.sources.get(sid)
            effective = cfg.sources.get(sid)
            print(f"{local.LABEL[sid]} | environment enabled={bool(initial and initial.enabled)}"
                  f" | worker enabled={bool(effective and effective.enabled)}", flush=True)
        return _probes(cfg, selected, db=db)
    finally:
        db.engine.dispose()


def _batch(cfg, sid, files, direct, db):
    source = collector.source_for(cfg, sid)
    if not source.enabled:
        raise FetchError(f"{local.LABEL[sid]} is disabled.")
    if direct:
        result = DirectSource(source, db).collect(cfg)
        for warning in result.warnings:
            print(f"{local.LABEL[sid]} | warning | {warning}", flush=True)
        return result.records
    if files:
        data = local.read_limited(files[sid], cfg)
    else:
        _validate_source(source)
        data = live_data([sid])[sid]
    if len(data) > cfg.max_bytes:
        raise FetchError("Document exceeds configured limit.")
    rows = local.read_aus(original_rss(data), source) if sid == AUS else local.read_vic(data)
    if not rows:
        raise FetchError("No notices found in the supplied listing.")
    for row in rows:
        row["raw_payload"]["import_method"] = "local public file" if files else "public browser listing"
    return rows


def main():
    args = args_for_cli()
    if args.check_direct:
        _check_direct()
        return 0
    if args.check_browser:
        check_browser()
        return 0
    if args.check_db:
        check_db(Settings.load())
        return 0
    files = {sid: path for sid, path in ((AUS, args.aus), (VIC, args.vic)) if path}
    selected = list(files) or ([{"aus": AUS, "vic": VIC}[args.source]] if args.source else list(URLS))
    if args.check_worker_access:
        # Read production settings before any isolated preview database is selected.
        return check_worker_access(Settings.load(), selected)
    if not args.save:
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    cfg = Settings.load()
    if args.check_access:
        print("Environment settings only | use --check-worker-access for saved overrides", flush=True)
        return _probes(cfg, selected)
    direct = not files and (args.direct or (not args.browser and sys.platform.startswith("linux")))
    origin = "local_files" if files else ("direct_public_https" if direct else "local_public_browser")
    print("SAVE | missing notices only" if args.save else "PREVIEW | isolated in-memory SQLite", flush=True)
    print("Reading saved documents" if files else ("Direct HTTPS" if direct else browser_label()), flush=True)
    db = Database(cfg)
    failed = False
    try:
        if args.save:
            cfg = settings_service.effective_config(db, cfg)
        else:
            if db.engine.url.get_backend_name() != "sqlite" or db.engine.url.database != ":memory:":
                raise FetchError("Preview must use SQLite in memory.")
            db.initialize()
            collector.sync_sources(db, cfg)
        cfg = replace(cfg, geo_checks_per_run=0, electrical_ingest=True)
        for sid in selected:
            try:
                rows = _batch(cfg, sid, files, direct, db if args.save else None)
                if not rows:
                    print(f"{local.LABEL[sid]} | confirmed empty listing | existing records retained")
                    continue
                prepared = local.prepare_import(cfg, {sid: rows}, now())
                added, previous = local.insert_only(db, cfg, prepared, origin)[sid]
                if args.save:
                    print(f"{local.LABEL[sid]} | inserted {added} | existing skipped {previous}", flush=True)
                else:
                    local.verify_preview(db, cfg, prepared)
            except Exception as exc:
                failed = True
                print(f"{local.LABEL[sid]} | failed | {safe_error(exc)}", file=sys.stderr, flush=True)
        if args.save:
            print("Successful inserts are retained. Existing notices, favourites and schedule unchanged.")
        return int(failed)
    finally:
        db.engine.dispose()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print("Stopped:", safe_error(exc), file=sys.stderr)
        sys.exit(1)
