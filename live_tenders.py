"""One-shot TenderMate reader. Place beside local_tenders.py and app/.

    python live_tenders.py --check-browser
    python live_tenders.py --check-db
    python live_tenders.py
    python live_tenders.py --save
    python live_tenders.py --aus austender.xml --vic victoria.html

Windows opens a separate visible Brave window. Linux uses Playwright's Chromium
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
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta, timezone
import os
from pathlib import Path
import re
import sys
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


def browser_label():
    if sys.platform == "win32":
        return "Windows | visible Brave"
    if sys.platform.startswith("linux"):
        return "Linux | headless Chromium"
    raise FetchError("The live browser supports Windows and Linux. Saved files can be used with --aus or --vic.")


def browser_options():
    """Shared by the reader, deployment check and scheduled browser adapter."""
    browser_label()  # Reject unsupported live platforms before starting a browser.
    options = {"chromium_sandbox": True, "env": browser_environment(), "timeout": 30000}
    if sys.platform == "win32":
        return dict(options, executable_path=brave_path(), headless=False)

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


def read_public_page(browser, sid, *, detail=None, timeout_ms=30000):
    """Read one main document. Do not interact with access-denied or verification pages."""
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
            raise FetchError(f"{label} returned HTTP {response.status} or a verification page.",
                             retry_after(response.headers.get("retry-after")))
        if response.request.redirected_from is not None or response.url != url:
            raise FetchError(f"{label} redirected away from the requested public listing.")
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        expected = ({"text/xml", "application/xml", "application/rss+xml"} if sid == AUS and detail is None
                    else {"text/html", "application/xhtml+xml"})
        if mime not in expected:
            raise FetchError(f"{label} returned an unexpected document type.")
        length = response.headers.get("content-length", "")
        if length.isdecimal() and int(length) > LIMIT:
            raise FetchError(f"{label} response is larger than allowed.")
        body = response.body()
        if not body.strip() or len(body) > LIMIT:
            raise FetchError(f"{label} returned an empty or oversized document.")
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


def args_for_cli():
    parser = argparse.ArgumentParser(description="Preview fresh public listings or verify stored tenders.")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-db", action="store_true", help="Read current opening counts and titles")
    checks.add_argument("--check-browser", action="store_true", help="Launch the platform browser with an offline test page")
    parser.add_argument("--save", action="store_true", help="Insert missing records into the configured database")
    parser.add_argument("--source", choices=("aus", "vic"), help="Read one public portal in the platform browser")
    parser.add_argument("--aus", type=Path, metavar="FILE", help="AusTender RSS XML or UTF-8 copied tree")
    parser.add_argument("--vic", type=Path, metavar="FILE", help="Victoria filtered results saved as HTML only")
    args = parser.parse_args()
    if (args.check_db or args.check_browser) and (args.save or args.aus or args.vic or args.source):
        parser.error("Run each check on its own, without a source, files or --save")
    if args.source and (args.aus or args.vic):
        parser.error("Use --source for live reads, or --aus and/or --vic for files")
    return args


def main():
    args = args_for_cli()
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
