"""TenderMate local import for the December 2026 Flask backend (place beside app/).

    python local_tenders.py --snapshot
    python local_tenders.py --snapshot --save
    python local_tenders.py --open
    python local_tenders.py --aus austender.xml --vic victoria.html

Preview uses a disposable in-memory database and the actual Flask API.
Only --save writes to the configured database. No migrations or live requests.
For a fresh import, use the original RSS XML and/or the HTML-only filtered
listing from a browser where you have access. A challenge page is not data.
The two dated records below are brief summaries, not a live source or a feed.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import webbrowser
from dataclasses import replace
from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.adapters.base import FeedResult
from app.adapters.registry import adapter_for
from app.adapters.vic_html import SEARCH_URL, parse_listing
from app.config import Settings
from app.db import Database
from app.errors import FetchError, safe_error
from app.models import FetchRun, SourceState, Tender, now
from app.services import collector, ingest, lifecycle, settings_service


AUS = "austender"
VIC = "vic_tenders"
RSS = "https://www.tenders.gov.au/public_data/rss/rss.xml"
LABEL = {AUS: "AusTender", VIC: "Victoria"}
AUS_LINK = re.compile(
    r"https://www\.tenders\.gov\.au/(?:Atm|Advert)/Show/"
    r"[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}"
)


def snapshot():
    """Public facts checked against the two official detail pages on 18 Dec."""
    url = "https://www.tenders.gov.au/Atm/Show/11422ffa-f8db-4084-bf15-422a8a9aa8dc"
    info = {"import_method": "public notice summary", "checked_on": "2026-12-18"}
    return {
        AUS: [{
            "external_id": url, "tender_url": url, "reference_no": "PSC002888-03",
            "title": "PSC002888-03: Campus Utilities Building (CUB)",
            "description": "ANSTO seeks expressions of interest for a utilities building "
                           "at Lucas Heights to house backup power supply and compressed air equipment.",
            "organisation": "Australian Nuclear Science and Technology Organisation",
            "country": "Australia", "state": "NSW", "location": "Lucas Heights, NSW",
            "categories": ["Building construction and support and maintenance and repair services"],
            "status": "open", "published_at": "Thu, 10 Dec 2026 00:00:00 GMT",
            "closing_at": "2027-01-21T12:00:00+11:00", "raw_payload": dict(info),
        }],
        VIC: [{
            "external_id": "343007", "reference_no": "ARV-26-12-MBAR Light",
            "tender_url": "https://www.tenders.vic.gov.au/tender/view?id=343007",
            "title": "Mt Buller Lighting Experience",
            "description": "Alpine Resorts Victoria invites experienced lighting designers "
                           "to propose a visitor lighting display at Mt Buller.",
            "organisation": "Alpine Resorts Victoria", "country": "Australia",
            "state": "VIC", "location": "Mt Buller, VIC",
            "categories": ["Electrical Systems and Lighting and Components and Accessories and Supplies",
                           "Exterior lighting fixtures and accessories", "Lighting Fixtures and Accessories",
                           "Public or outdoor artwork or decorative fixture installation and maintenance",
                           "Public artwork", "Sculpture supplies and accessories"],
            "status": "open", "published_at": "2026-12-11T17:00:00+11:00",
            "closing_at": "2027-01-22T17:00:00+11:00",
            "raw_payload": dict(info, category_filter_ids=["103311", "103416"],
                                unspsc_codes=["39000000", "39111600", "39110000",
                                              "82151509", "60121016", "60124500"]),
        }],
    }


def read_limited(path, cfg):
    if not path.is_file():
        raise FetchError(f"Local file missing: {path.name}")
    maximum = min(cfg.max_bytes, 16_000_000)
    with path.open("rb") as stream:
        body = stream.read(maximum + 1)
    if not body.strip() or len(body) > maximum:
        raise FetchError(f"Empty file or file larger than {maximum} bytes: {path.name}")
    return body


def read_aus(body, source):
    try:
        root = ElementTree.fromstring(body, forbid_dtd=True)
    except (ElementTree.ParseError, DefusedXmlException, ValueError, LookupError) as exc:
        raise FetchError("AusTender requires the original RSS XML. A saved error page will not work.") from exc
    channel = root.find("channel")
    if (root.tag != "rss" or channel is None or len(root.findall("channel")) != 1
            or channel.findtext("title", "").strip() != "AusTender Current ATM List"
            or channel.findtext("link", "").strip().rstrip("/") != "https://www.tenders.gov.au/Atm/List"):
        raise FetchError("Expected the AusTender Current ATM List RSS feed.")
    rows, more = adapter_for(source).parse(body, RSS)
    if more or len(rows) != len(channel.findall("item")):
        raise FetchError("Incomplete AusTender feed.")
    for row in rows:
        url = row.get("tender_url") or ""
        if (not AUS_LINK.fullmatch(url) or row.get("external_id") != url
                or row.get("documents")):
            raise FetchError("Unexpected AusTender notice link, ID or attachment. Check the original feed.")
        # Retain only recognized fields. No saved browser markup or arbitrary XML attributes.
        row["raw_payload"] = {"import_method": "saved RSS", "url": url}
    return rows


def read_vic(body):
    rows, more, total = parse_listing(body)
    if more or total is None or len(rows) != total:
        raise FetchError("Victoria requires one complete filtered search results page with its record count.")
    for row in rows:
        row["raw_payload"]["import_method"] = "saved Victoria listing"
    return rows


class LocalFeed:
    def __init__(self, rows):
        self.rows = rows

    def collect(self, cfg, capture=None):
        return FeedResult(records=self.rows, pages=1)


def local_day(utc, zone):
    return utc.replace(tzinfo=timezone.utc).astimezone(zone).date().isoformat()


def prepare_import(cfg, batches, at):
    prepared = {}
    for sid, rows in batches.items():
        src = collector.source_for(cfg, sid)
        if not src.enabled:
            raise FetchError(f"{LABEL[sid]} is disabled in this configuration.")
        if not rows or len(rows) > cfg.max_records:
            raise FetchError(f"{LABEL[sid]} has no rows or exceeds the configured limit.")
        records, _ = collector.pipeline(cfg, src, adapter=LocalFeed(rows))
        cutoff = lifecycle.release_cutoff(cfg, sid, at)
        zone = ZoneInfo(src.timezone)
        accepted = {}
        old = closed = 0
        for key, row in records.items():
            published = row["published_at"]
            if published and published > at:
                raise FetchError(f"{LABEL[sid]} contains a missing or future publication date.")
            if cutoff and row["expires_at"] and row["expires_at"] < cutoff:
                old += 1
                continue
            if row["status"] != "open" or (row["expires_at"] and row["expires_at"] <= at):
                closed += 1
                continue
            if not row["electrical_relevant"]:
                continue
            accepted[key] = row
        print(f"{LABEL[sid]} | input {len(rows)} | outside retention {old} | "
              f"closed {closed} | eligible {len(accepted)}")
        for row in accepted.values():
            end = row["closing_date"] or "not supplied"
            title = " ".join(row["title"].split())[:140]
            print(f"  {local_day(row['published_at'], zone) if row['published_at'] else 'undated'} -> {end}  {title}")
            print(f"  {row['tender_url']}")
        prepared[sid] = accepted
    return prepared


def insert_only(db, cfg, prepared, origin):
    """Use existing source locks and Tender revisions without marking a network fetch successful."""
    results = {}
    with db.transaction() as session:
        for sid in sorted(prepared):
            records = prepared[sid]
            if not records:
                results[sid] = (0, 0)
                continue
            state = session.scalar(select(SourceState).where(SourceState.id == sid).with_for_update())
            if state is None:
                raise FetchError(f"{LABEL[sid]} is not initialized in this database.")
            if state.active_run_id is not None:
                raise FetchError(f"{LABEL[sid]} has an active worker run. Retry after that run finishes.")
            keys = list(records)
            seen = set()
            for i in range(0, len(keys), cfg.batch_size):
                seen.update(session.scalars(select(Tender.identity_key).where(
                    Tender.source_id == sid, Tender.identity_key.in_(keys[i:i + cfg.batch_size])
                ).with_for_update()))
            fresh = {key: row for key, row in records.items() if key not in seen}
            if not fresh:
                results[sid] = (0, len(seen))
                continue
            at = now()
            run = FetchRun(source_id=sid, started_at=at, status="succeeded")
            session.add(run)
            session.flush()
            stats = ingest.persist(session, cfg, sid, run.id, fresh, at)
            if stats["new"] != len(fresh) or stats["updated"] or stats["unchanged"]:
                raise FetchError("The eligible rows changed during import. Repeat the preview.")
            run.result = dict(stats, origin=origin, existing_skipped=len(seen),
                              selected=stats["new"], full_fetch=False,
                              warnings=["Local insert only. No live source fetch was performed."])
            run.finished_at = now()
            results[sid] = (stats["new"], len(seen))
    return results


def verify_preview(db, cfg, prepared):
    from app.main import create_app
    client = create_app(cfg, db).test_client()
    headers = {"Authorization": "Bearer " + cfg.read_key}
    for sid, rows in prepared.items():
        params = {"source_id": sid, "tab": "opening"}
        response = client.post("/api/tenders/all", json=params, headers=headers)
        page = response.get_json(silent=True) or {}
        if (response.status_code != 200 or page.get("total") != len(rows)
                or bool(rows) != bool(page.get("results"))):
            raise FetchError(f"Local API check failed for {sid} (HTTP {response.status_code}).")
        print(f"  {sid}: {page['total']}")
    print("Local Flask /api/tenders/all preview passed. No configured database changes.")


def parse_args():
    parser = argparse.ArgumentParser(description="Preview or insert new TenderMate electrical notices.")
    parser.add_argument("--snapshot", action="store_true", help="Use two summaries checked on 18 December 2026")
    parser.add_argument("--open", action="store_true", help="Open the two public URLs in your default browser")
    parser.add_argument("--aus", type=Path, metavar="XML", help="Saved AusTender RSS XML file")
    parser.add_argument("--vic", type=Path, metavar="HTML", help="Saved Victoria filtered results HTML file")
    parser.add_argument("--save", action="store_true", help="Insert missing rows into the configured database")
    args = parser.parse_args()
    if sum((args.open, args.snapshot, bool(args.aus or args.vic))) != 1 or (args.open and args.save):
        parser.error("Choose --snapshot, --open, or one or both of --aus FILE and --vic FILE. "
                     "Use --save only with --snapshot or files.")
    return args


def main():
    args = parse_args()
    if args.open:
        for url in (RSS, SEARCH_URL):
            if not webbrowser.open_new_tab(url):
                print("Open in your browser:", url)
        print("If available, save the original RSS as austender.xml and the HTML-only listing as victoria.html.")
        print("If a site denies access, do not save its error or verification page.")
        return 0
    if not args.save:
        # This change lasts only for this Python process. Never initialize the user's DB.
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    cfg = replace(Settings.load(), geo_checks_per_run=0, electrical_ingest=True)
    if not args.save:
        cfg = replace(cfg, database_url=make_url("sqlite:///:memory:"))
        print("PREVIEW | in-memory SQLite | no network requests to the portals")
    else:
        print("SAVE | configured database | insert missing electrical notices only")
    if args.snapshot:
        print("Dated snapshot | 18 December 2026 | two public summaries | no live fetch")
        batches = snapshot()
        origin = "local_snapshot_2026-12-18"
    else:
        batches = {}
        if args.aus:
            batches[AUS] = read_aus(read_limited(args.aus, cfg), collector.source_for(cfg, AUS))
        if args.vic:
            batches[VIC] = read_vic(read_limited(args.vic, cfg))
        origin = "local_files"
    db = Database(cfg)
    try:
        if args.save:
            cfg = settings_service.effective_config(db, cfg)
        else:
            if db.engine.url.get_backend_name() != "sqlite" or db.engine.url.database != ":memory:":
                raise FetchError("Preview requires SQLite in memory.")
            db.initialize()
            collector.sync_sources(db, cfg)
        print(f"Electrical only | retention {cfg.retention_days or 'off'} days")
        prepared = prepare_import(cfg, batches, now())
        stats = insert_only(db, cfg, prepared, origin)
        if args.save:
            for sid, (added, existing) in stats.items():
                print(f"{LABEL[sid]} | inserted {added} | existing skipped {existing}")
            print("Save complete. Existing tenders and worker scheduling were left unchanged.")
        else:
            verify_preview(db, cfg, prepared)
    finally:
        db.engine.dispose()
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(main())
    except Exception as exc:
        print("Stopped:", safe_error(exc), file=sys.stderr)
        sys.exit(1)
