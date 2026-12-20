"""TenderMate public reader and optional, separate supplier-alert importer.
Place beside local_tenders.py and app/. The main worker owns the schedule.

    python live_tenders.py --check-browser
    python live_tenders.py --check-db
    python live_tenders.py
    python live_tenders.py --save
    python live_tenders.py --aus austender.xml --vic victoria.html
    python live_tenders.py --check-alerts
    python live_tenders.py --source aus --preview-alert notice.eml
    python live_tenders.py --alerts
    python live_tenders.py --alerts --save

For server-delivered alerts, configure one or both pairs in the private
ENV_FILE, never in Git. No login credentials are required by this importer.
    TENDER_AUS_ALERT_DIR  and TENDER_AUS_ALERT_FROM
    TENDER_VIC_ALERT_DIR  and TENDER_VIC_ALERT_FROM
Each directory must be a private, dedicated, absolute path outside this
application. Use a directory of .eml files or a Maildir with new/ and cur/.
Only route verified new-tender mail here. The receiving server must authenticate
the sender and filter out unverified mail BEFORE delivery. The exact From
address is a secondary filter, not proof of sender identity. Never use an
unfiltered inbox. The importer reads but never moves/deletes mail.

Only labelled notices with a direct official URL, reference, title and both
dates are accepted. Victoria also needs an explicit UNSPSC code in family
39 or 32. Test a real, redacted alert per portal before enabling.
Alerts are incremental, insert-only and never mark a portal fetch successful.
The --alerts command is one pass. run_alert_import() is the scheduler hook.

Windows opens a separate visible Brave window. macOS uses Brave when available,
otherwise the full Playwright Chromium. Linux uses Playwright's Chromium
in headless mode. Install the Linux browser as the service account with
python -m playwright install chromium --no-shell. Keep PLAYWRIGHT_BROWSERS_PATH
consistent between installation and the worker if you override it. An optional
TENDER_CHROMIUM_EXECUTABLE process variable selects an absolute Linux binary.

The browser check uses a local test page. It needs neither a configured
database nor access to tender portals. Only --save inserts missing notices.
No sign-in, profile reuse, challenge solving or browser retries.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
import os
from pathlib import Path
import re
import stat
import sys
import time
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

try:
    import local_tenders as local
except ModuleNotFoundError as exc:
    if exc.name == "local_tenders":
        raise SystemExit("Place live_tenders.py beside local_tenders.py in the tenderai folder.") from None
    raise

from app.config import Settings
from app.http import retry_after
from app.db import Database
from app.errors import FetchError, safe_error
from app.models import now
from app.normalization import date_parts
from app.services import collector, settings_service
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
    fields = [f"{label} returned HTTP {response.status} or a verification page.", f"UTC={timestamp}"]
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
    return FetchError(message, wait)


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
        if mime in {"text/html", "application/xhtml+xml"}:
            header = body[:65536].lower()
            if any(marker in header for marker in (
                b"<title>just a moment...", b"<title>access denied", b"window._cf_chl_opt",
                b"<title>attention required! | cloudflare", b"cloudfront wasn't able",
            )):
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
        raise FetchError(" ".join(problems) + " No database changes. Use --aus or --vic for a saved file.")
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


# Incremental alerts are not full listings. Keep them out of collector.collect()
# so that the live feed's last success, retry time and active lease stay intact.
_ALERT_PREFIX = {AUS: "TENDER_AUS_ALERT", VIC: "TENDER_VIC_ALERT"}
_ALERT_ZONE = {AUS: "Australia/Sydney", VIC: "Australia/Melbourne"}
_VIC_NOTICE = re.compile(r"https://www\.tenders\.vic\.gov\.au/tender/view\?id=([0-9]{1,18})")
_MAIL_LIMIT = 2_000_000
_LABELS = {
    "reference_no": ("atm id", "atm number", "reference", "reference no", "rfx number",
                     "tender number", "tender code", "tender id", "tender reference"),
    "title": ("title", "atm title", "tender title", "opportunity title", "name of tender"),
    "published_at": ("opening date", "opened", "open date", "release date", "published",
                     "publish date", "published date", "publication date", "date published"),
    "closing_at": ("close date", "closing date", "closing", "closes", "closing date and time",
                   "close date and time", "closing date & time", "close date & time"),
    "organisation": ("agency", "organisation", "issued by", "buyer", "issuing organisation"),
    "status": ("status", "tender status", "atm status"),
    "category": ("category", "unspsc", "categories", "unspsc category"),
    "link": ("link", "url", "details", "view tender", "view atm", "tender url"),
}
_FIELD = {label: field for field, labels in _LABELS.items() for label in labels}
_REQUIRED = {"reference_no", "title", "published_at", "closing_at", "link"}


def _notice_url(sid, url):
    if sid == AUS:
        return local.AUS_LINK.fullmatch(url)
    return _VIC_NOTICE.fullmatch(url)


def _alert_lines(sid, part):
    """Convert a plain or HTML body to lines without loading any remote resources."""
    text = part.get_content()
    if not isinstance(text, str) or len(text) > 500_000:
        raise FetchError("Unsupported or oversized message body.")
    if part.get_content_type() == "text/html":
        from bs4 import BeautifulSoup
        doc = BeautifulSoup(text, "html.parser")
        for node in doc.select("script, style, head, iframe, object, form, template"):
            node.decompose()
        for anchor in doc.find_all("a", href=True):
            href = str(anchor.get("href", "")).strip()
            if _notice_url(sid, href):
                anchor.insert_after("\n" + href + "\n")
        for node in doc.find_all(["br", "p", "div", "li", "tr", "td", "th", "h1", "h2", "h3"]):
            node.insert_before("\n")
            node.insert_after("\n")
        text = doc.get_text(" ")
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if len(lines) > 5000 or any(len(line) > 4096 for line in lines):
        raise FetchError("Alert exceeds safe parsing limits.")
    return lines


def _alert_date(value, zone):
    # Require an explicit day, month and four-digit year. Never infer release
    # time from the email delivery date. Leave date-only fields date-only.
    value = re.sub(r"\s*\((?:ACT Local Time|Melbourne time|local time)\)\s*$", "", value, flags=re.I)
    value = re.sub(r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+", "", value, flags=re.I)
    value = re.sub(r"\s+at\s+", " ", value, flags=re.I)
    if not re.fullmatch(
        r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[-/ ](?:\d{1,2}|[A-Za-z]{3,9})[-/ ]\d{4})"
        r"(?:[ T]\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?\s*(?:Z|AEDT|AEST|[+-]\d{2}:?\d{2})?)?",
        value, re.I
    ):
        raise FetchError("Unrecognised date in alert.")
    moment, day, end, _ = date_parts(value, zone)
    if day is None or end is None:
        raise FetchError("Invalid date in alert.")
    return value, moment, day, end


def _alert_row(sid, fields):
    if not _REQUIRED.issubset(fields):
        raise FetchError("Incomplete alert. Need reference, title, opening and closing dates and public link.")
    if fields.get("status", "open").casefold() not in {"open", "current", "active", "open for bids"}:
        raise FetchError("Alert is not an open notice.")
    link = fields["link"]
    match = _notice_url(sid, link)
    if not match:
        raise FetchError("No direct public notice URL.")
    for name, limit in (("reference_no", 255), ("title", 1024), ("organisation", 512)):
        value = fields.get(name, "")
        if len(value) > limit or re.search(r"@|https?://|[<>\x00-\x1f]|(?:token|password)\s*[:=]", value, re.I):
            raise FetchError("Unexpected text in a public field.")
    zone = _ALERT_ZONE[sid]
    opened, start, day, _ = _alert_date(fields["published_at"], zone)
    closes, _, last, end = _alert_date(fields["closing_at"], zone)
    if last < day or (start and end <= start):
        raise FetchError("Closing date precedes the opening date.")
    categories = fields.get("category", [])
    payload = {"import_method": "supplier_email_alert",
               "status_origin": "explicit" if "status" in fields else "new tender alert and dates"}
    if sid == VIC:
        codes = sorted(set(re.findall(r"\b(?:39|32)\d{6}\b", " ".join(categories))))
        if not codes:
            raise FetchError("Victoria alert needs a selected electrical or electronics UNSPSC code.")
        payload["unspsc_codes"] = codes
        payload["category_filter_ids"] = ["103311", "103416"]
    return dict(external_id=link if sid == AUS else match.group(1), tender_url=link,
                title=fields["title"], reference_no=fields["reference_no"],
                organisation=fields.get("organisation"), categories=categories, country="Australia",
                state="VIC" if sid == VIC else None, status="open", published_at=opened,
                closing_at=closes, raw_payload=payload)


def _alert_rows(sid, lines):
    fields, rows = {}, []
    pending = None
    first_field = None
    for line in lines:
        if re.search(r"\b(withdrawn|cancelled|canceled|cancellation|addendum|addenda|amendment)\b", line, re.I):
            raise FetchError("Amendment or cancellation alert requires review.")
        if pending:
            field, value = pending, line
            pending = None
            if line.partition(":")[0].strip().lower() in _FIELD:
                raise FetchError("Missing value after a label.")
        else:
            left, sep, right = line.partition(":")
            label = re.sub(r"\s+\d+$", "", left.strip().casefold().rstrip("."))
            field = _FIELD.get(label)
            if field is None:
                url = line.strip("<>")
                if not _notice_url(sid, url):
                    continue
                field, value = "link", url
            elif not sep or not right.strip():
                pending = field
                continue
            else:
                value = right.strip()
        if field == "link":
            value = value.strip("<>")
            if not _notice_url(sid, value):
                raise FetchError("Unsupported or private alert link.")
            if fields.get(field) == value:
                continue
        if first_field is None:
            first_field = field
        if field == first_field and field in fields and field != "category":
            # Only split a digest at the same first label in every notice.
            # Otherwise a missing field might be filled from the next notice.
            rows.append(_alert_row(sid, fields))
            fields = {}
        if field == "category":
            if len(value) > 512 or re.search(r"@|https?://|[<>\x00-\x1f]", value, re.I):
                raise FetchError("Invalid category.")
            fields.setdefault(field, []).append(value)
            continue
        if field in fields:
            raise FetchError("Ambiguous or incomplete alert layout.")
        fields[field] = value
    if pending or not fields:
        raise FetchError("Missing alert fields.")
    rows.append(_alert_row(sid, fields))
    return rows


def parse_alert(sid, data, *, sender=None):
    """Parse a message without using credentials or following links.

    With no sender this function is for local, read-only template previews.
    The scheduled importer always checks the configured sender separately.
    """
    if sid not in URLS or not data or len(data) > _MAIL_LIMIT:
        raise FetchError("Invalid alert source or message size.")
    try:
        msg = BytesParser(policy=policy.default).parsebytes(data)
        if sender is not None:
            origins = msg.get_all("From", [])
            if (len(origins) != 1 or origins[0].defects or len(origins[0].addresses) != 1
                    or origins[0].addresses[0].addr_spec.casefold() != sender.casefold()):
                raise FetchError("Unexpected alert sender.")
        if msg.defects or re.search(r"\b(cancelled|canceled|withdrawn|closed|amendment|addendum|addenda|cancellation|awarded)\b",
                                    str(msg.get("Subject", "")), re.I):
            raise FetchError("Unexpected message type or amendment.")
        part = msg.get_body(preferencelist=("html", "plain"))
        if part is None or part.get_content_type() not in {"text/html", "text/plain"}:
            raise FetchError("No usable alert body.")
        lines = _alert_lines(sid, part)
        if part.defects:
            raise FetchError("Invalid alert encoding.")
        return _alert_rows(sid, lines)
    except FetchError:
        raise
    except Exception:
        raise FetchError("Unrecognised email layout or encoding.") from None


def _read_message(path):
    # No links, devices, pipes, partial reads or changes while reading.
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MAIL_LIMIT:
        raise FetchError("Message must be a regular file smaller than 2 MB.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise FetchError("Message changed during read.")
        data = stream.read(_MAIL_LIMIT + 1)
        if len(data) != before.st_size or before.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
            raise FetchError("Incomplete message.")
    return data


def alerts_configured(sid):
    """True for partial settings too, so the caller can report misconfiguration."""
    prefix = _ALERT_PREFIX[sid]
    return any(os.getenv(prefix + suffix, "").strip() for suffix in ("_DIR", "_FROM"))


def _mail_paths(root, since):
    project = Path(__file__).resolve().parent
    if (not root.is_absolute() or root == Path(root.anchor)
            or root.resolve().is_relative_to(project) or project.is_relative_to(root.resolve())):
        raise FetchError("Use a private, absolute alert directory outside the deployment.")
    def check_directory(path):
        st = path.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise FetchError("Invalid alert directory or link.")
        if os.name == "posix" and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
            raise FetchError("The alert directory must be private and owned by the worker.")
    check_directory(root)
    maildir = (root / "new").exists() or (root / "cur").exists()
    paths = []
    examined = 0
    for folder in ((root / "new", root / "cur") if maildir else (root,)):
        check_directory(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                examined += 1
                if examined > 10000:
                    raise FetchError("Too many files in alert directory. Archive older messages.")
                if entry.name.startswith(".") or not (maildir or entry.name.lower().endswith(".eml")):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime >= since:
                    paths.append(Path(entry.path))
                    if len(paths) > 500:
                        raise FetchError("Too many recent messages. Use a dedicated alert folder.")
    return paths


def run_alert_import(cfg, sid, *, db=None):
    """Called once per source, outside its portal lease. Pass db only to insert.

    All input goes through the project's normalisation and electrical filters.
    Reject conflicting notices. Replays are safe because insert_only uses the
    same source lock and identities as live collection. No mailbox writes.
    """
    if sid not in URLS:
        raise FetchError("Unknown alert source.")
    source = collector.source_for(cfg, sid)
    if not source.enabled:
        raise FetchError("Source disabled.")
    prefix = _ALERT_PREFIX[sid]
    folder = os.getenv(prefix + "_DIR", "").strip()
    sender = os.getenv(prefix + "_FROM", "").strip()
    if not folder or not re.fullmatch(r"[^<>\s,@]+@[^<>\s,@]+\.[^<>\s,@]+", sender):
        raise FetchError(f"Configure {prefix}_DIR and {prefix}_FROM for trusted email delivery.")
    # Bounded replay window for mailbox scanning, separate from the release-date filter.
    since = time.time() - 86400 * min(31, max(2, (cfg.retention_days or 10) + 1))
    paths = _mail_paths(Path(folder), since)
    limit = time.monotonic() + min(30, cfg.fetch_budget)
    selected, conflicts = {}, set()
    rejected = Counter()
    consumed = 0
    at = now()
    for path in paths:
        if time.monotonic() > limit:
            raise FetchError("Alert read time budget exceeded.")
        try:
            body = _read_message(path)
        except (OSError, FetchError):
            rejected["unreadable"] += 1
            continue
        consumed += len(body)
        if consumed > 32_000_000:
            raise FetchError("Recent alert data exceeds 32 MB.")
        try:
            rows = parse_alert(sid, body, sender=sender)
        except FetchError as exc:
            rejected[str(exc)] += 1
            continue
        for row in rows:
            identity = row["external_id"]
            if identity in conflicts:
                continue
            if identity in selected and row != selected[identity]:
                conflicts.add(identity)
                del selected[identity]
                continue
            selected[identity] = row
            if len(selected) + len(conflicts) > cfg.max_records:
                raise FetchError("Alert record limit exceeded.")
    report = dict(source_id=sid, mode="insert" if db is not None else "preview",
                  messages=len(paths), rejected_messages=sum(rejected.values()),
                  reasons=dict(rejected), conflicting_notices=len(conflicts),
                  unique_notices=len(selected), eligible=0, inserted=0, existing_skipped=0)
    if not selected:
        return report
    isolated = replace(cfg, geo_checks_per_run=0, electrical_ingest=True)
    records, _ = collector.pipeline(isolated, source, adapter=local.LocalFeed(list(selected.values())))
    from app.services.lifecycle import release_cutoff
    cutoff = release_cutoff(isolated, sid, at)
    eligible = {k: r for k, r in records.items()
                if r["electrical_relevant"] and r["status"] == "open" and r["published_at"]
                and r["published_at"] <= at and (not cutoff or r["published_at"] >= cutoff)
                and r["expires_at"] and r["expires_at"] > at}
    report["eligible"] = len(eligible)
    if db is not None and eligible:
        result = local.insert_only(db, isolated, {sid: eligible}, "supplier_email_alert")
        report["inserted"], report["existing_skipped"] = result[sid]
    return report


def _check_alerts():
    """Exercise both parsers on synthetic MIME messages. Never open a database."""
    from email.message import EmailMessage
    for sid in URLS:
        msg = EmailMessage()
        msg["From"] = "fixture@example.invalid"
        msg["Subject"] = "New tender"
        if sid == AUS:
            msg.set_content("ATM ID: TEST01\nTitle: Electrical equipment\nPublished: 2026-01-01\n"
                            "Close Date: 2026-01-31\n"
                            "https://www.tenders.gov.au/Atm/Show/00000000-0000-0000-0000-000000000001")
        else:
            msg.set_content('<p>RFx Number: TEST02</p><p>Title: Lighting</p>'
                            '<p>Opened: 01/01/2026</p><p>Closing: 31/01/2026</p>'
                            '<p>UNSPSC: 39000000</p>'
                            '<a href="https://www.tenders.vic.gov.au/tender/view?id=1">Details</a>',
                            subtype="html")
        rows = parse_alert(sid, msg.as_bytes(), sender="fixture@example.invalid")
        if len(rows) != 1 or rows[0]["reference_no"] != ("TEST01" if sid == AUS else "TEST02"):
            raise FetchError("Offline alert parser check failed.")
        print(f"{local.LABEL[sid]} | synthetic alert parsed | no network or database")


def _alerts_command(args):
    import json
    if args.check_alerts:
        _check_alerts()
        return
    sid = {"aus": AUS, "vic": VIC}.get(args.source)
    if args.preview_alert:
        rows = parse_alert(sid, _read_message(args.preview_alert))
        print(f"{local.LABEL[sid]} | parsed {len(rows)} | layout preview only | sender not verified | no database")
        return
    if not args.save:
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    cfg = Settings.load()
    db = Database(cfg) if args.save else None
    issues = False
    try:
        if db is not None:
            cfg = settings_service.effective_config(db, cfg)
        targets = [sid] if sid else [k for k in URLS if alerts_configured(k)]
        if not targets:
            raise FetchError("No private alert folders configured. See the file header.")
        for key in targets:
            try:
                report = run_alert_import(cfg, key, db=db)
                print(json.dumps(report, sort_keys=True), flush=True)
                if report["rejected_messages"] or report["conflicting_notices"]:
                    issues = True
            except Exception as exc:
                print(f"{local.LABEL[key]} | {safe_error(exc)}", file=sys.stderr)
                issues = True
    finally:
        if db is not None:
            db.engine.dispose()
    if issues:
        raise FetchError("Review rejected alerts or errors above. Successful inserts are retained.")


def args_for_cli():
    parser = argparse.ArgumentParser(description="Preview fresh public listings or verify stored tenders.")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-db", action="store_true", help="Read current opening counts and titles")
    checks.add_argument("--check-browser", action="store_true", help="Launch the platform browser with an offline test page")
    checks.add_argument("--check-alerts", action="store_true", help="Run offline synthetic email parser checks")
    checks.add_argument("--preview-alert", type=Path, metavar="FILE", help="Privately test one .eml layout with --source")
    checks.add_argument("--alerts", action="store_true", help="Process configured trusted folders instead of live pages")
    parser.add_argument("--save", action="store_true", help="Insert missing records into the configured database")
    parser.add_argument("--source", choices=("aus", "vic"), help="Limit browser or email processing to one portal")
    parser.add_argument("--aus", type=Path, metavar="FILE", help="AusTender RSS XML or UTF-8 copied tree")
    parser.add_argument("--vic", type=Path, metavar="FILE", help="Victoria filtered results saved as HTML only")
    args = parser.parse_args()
    if (args.check_db or args.check_browser) and (args.save or args.aus or args.vic or args.source):
        parser.error("Run each check on its own, without a source, files or --save")
    if args.check_alerts and (args.source or args.save or args.aus or args.vic):
        parser.error("Run --check-alerts by itself")
    if args.preview_alert and (not args.source or args.save or args.aus or args.vic):
        parser.error("Use --preview-alert FILE with --source aus or --source vic only")
    if args.alerts and (args.aus or args.vic):
        parser.error("Do not mix email imports with saved listings")
    if args.source and (args.aus or args.vic):
        parser.error("Use --source for live reads, or --aus and/or --vic for files")
    return args


def main():
    args = args_for_cli()
    if args.alerts or args.preview_alert or args.check_alerts:
        _alerts_command(args)
        return
    if args.check_browser:
        check_browser()
        return
    if args.check_db:
        check_db(Settings.load())
        return
    if not args.save:
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    files = {sid: path for sid, path in ((AUS, args.aus), (VIC, args.vic)) if path}
    selected = [{"aus": AUS, "vic": VIC}[args.source]] if args.source else list(URLS)
    print("SAVE | missing notices only" if args.save else "PREVIEW | isolated in-memory SQLite", flush=True)
    # Finish browser work before loading any project credentials from .env.
    if not files:
        print(f"Opening public pages | {browser_label()}", flush=True)
        bodies = live_data(selected)
    cfg = replace(Settings.load(), geo_checks_per_run=0, electrical_ingest=True)
    if files:
        bodies = {sid: local.read_limited(path, cfg) for sid, path in files.items()}
    batches = {}
    for sid, body in bodies.items():
        if len(body) > cfg.max_bytes:
            raise FetchError(f"{local.LABEL[sid]} is larger than the configured limit.")
        if sid == AUS:
            rows = local.read_aus(original_rss(body), collector.source_for(cfg, AUS))
        else:
            rows = local.read_vic(body)
        if not rows:
            raise FetchError(f"{local.LABEL[sid]} returned no notices. No import.")
        for row in rows:
            row["raw_payload"]["import_method"] = "local public file" if files else "public browser listing"
        batches[sid] = rows
    db = Database(cfg)
    try:
        if args.save:
            cfg = settings_service.effective_config(db, cfg)
        else:
            if db.engine.url.get_backend_name() != "sqlite" or db.engine.url.database != ":memory:":
                raise FetchError("Preview must use SQLite in memory.")
            db.initialize()
            collector.sync_sources(db, cfg)
        prepared = local.prepare_import(cfg, batches, now())
        origin = "local_files" if files else "local_public_browser"
        stats = local.insert_only(db, cfg, prepared, origin)
        if args.save:
            for sid, (added, previous) in stats.items():
                print(f"{local.LABEL[sid]} | inserted {added} | existing skipped {previous}")
            print("Save complete. Existing notices, favorites and worker schedule unchanged.")
        else:
            local.verify_preview(db, cfg, prepared)
    finally:
        db.engine.dispose()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print("Stopped:", safe_error(exc), file=sys.stderr)
        sys.exit(1)
