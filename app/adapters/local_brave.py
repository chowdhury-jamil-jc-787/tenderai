"""TenderMate's public listing adapter for Windows Brave and Linux Chromium.

The original module name keeps the existing --brave CLI compatible.
live_tenders owns platform selection, browser setup and cleanup.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta, timezone
import logging
import re
import time
from types import SimpleNamespace

from bs4 import BeautifulSoup
from sqlalchemy import select

from app.adapters.base import FeedResult
from app.adapters.vic_html import enrich_detail
from app.errors import FetchError
from app.models import SourceState, Tender, now
from app.normalization import date_parts, iso, normalize
from app.services import collector, lifecycle
from app.services.filters import electrical_match

log = logging.getLogger(__name__)
SOURCES = ('austender', 'vic_tenders')


def _reader():
    """Report missing deployment files before the standalone reader can exit."""
    try:
        import local_tenders  # noqa: F401
        import live_tenders as live
    except ModuleNotFoundError as exc:
        if exc.name in ('local_tenders', 'live_tenders'):
            raise FetchError(f'Missing {exc.name}.py. Deploy both reader files beside the app directory.') from None
        raise FetchError(f'Missing browser reader dependency: {exc.name}. Check requirements.txt.') from None
    required = ('browser_label', 'browser_preflight', 'browser_session', 'read_public_page')
    if not all(callable(getattr(live, name, None)) for name in required):
        raise FetchError('Update live_tenders.py in the project root to the Windows and Linux version.')
    return live


def preflight():
    """Check Python dependencies and OS configuration without launching a browser."""
    return _reader().browser_preflight()


def _validate(source):
    live = _reader()
    if (source.id not in SOURCES or source.url != live.URLS[source.id]
            or source.format != ('rss' if source.id == live.AUS else 'vic_html')):
        raise FetchError('The browser adapter accepts only the configured public AusTender RSS and Victoria search.')


def print_schedule(db, cfg):
    """Report the same daily, interval, retry and lease limits used by collector.claim."""
    at = now()
    start = lifecycle.daily_start(at)
    print(f'{_reader().browser_label()} | AusTender and Victoria only', flush=True)
    print('Daily collection from 14:00 Asia/Dhaka' if cfg.daily_collection else
          'Daily collection is disabled. The configured source intervals apply.', flush=True)
    with db.transaction() as s:
        for sid in SOURCES:
            source = cfg.sources.get(sid)
            if not source or not source.enabled:
                print(f'{sid} | disabled', flush=True)
                continue
            _validate(source)
            state = s.get(SourceState, sid)
            if state is None:
                print(f'{sid} | source missing from the configured database', flush=True)
                continue
            due = max(at, state.next_fetch_at)
            if state.last_attempt_at:
                due = max(due, state.last_attempt_at + timedelta(seconds=source.interval_seconds))
            if state.active_run_id and state.lease_until:
                due = max(due, state.lease_until)
            if cfg.daily_collection:
                if state.last_success_at and state.last_success_at >= start:
                    due = max(due, start + timedelta(days=1))
                else:
                    due = max(due, start)
                due = max(due, lifecycle.daily_start(due))
            stamp = due.replace(tzinfo=timezone.utc).astimezone(lifecycle.DHAKA)
            label = 'due now' if due <= at else 'eligible from ' + stamp.strftime('%Y-%m-%d %H:%M:%S Dhaka')
            print(f'{sid} | enabled | {label}', flush=True)
    print('Schedule check complete.', flush=True)


def _field(doc, name):
    node = doc.select_one(f'label[for="{name}"]')
    parent = node.find_parent(class_='list-desc') if node else None
    value = parent.select_one('.list-desc-inner') if parent else None
    return ' '.join(value.stripped_strings) if value else ''


def _detail(sid, raw, body):
    """Only use metadata from the expected notice, never a login or challenge page."""
    doc = BeautifulSoup(body, 'html.parser')
    ref = ' '.join((raw.get('reference_no') or '').split())
    if sid == 'vic_tenders':
        heading = doc.select_one('[name="page-title"]') or doc.select_one('h1')
        title = ' '.join(heading.get_text(' ', strip=True).split()) if heading else ''
        if not ref or title.casefold() != ('Display Tender ' + ref).casefold():
            return False
        detail = enrich_detail(dict(raw), body)
        if not detail.get('description'):
            return False
        raw['description'] = detail['description']
        return True
    actual = _field(doc, 'AtmId')
    if not actual or (ref and ref.casefold() != actual.casefold()):
        return False
    if not ref and not raw['title'].casefold().startswith(actual.casefold() + ':'):
        return False
    text = _field(doc, 'CloseDate')
    match = re.match(r'^(\d{1,2}-[a-z]{3}-\d{4}\s+\d{1,2}:\d{2}\s*[ap]m)\s*\(ACT Local Time\)', text, re.I)
    if not match:
        return False
    # The portal explicitly labels this time as Canberra local time, including DST.
    closing = date_parts(match[1], 'Australia/Sydney')[0]
    opened = date_parts(raw['published_at'], 'Australia/Sydney')[0]
    if closing is None or (opened and closing <= opened):
        return False
    raw['reference_no'] = actual
    raw['closing_at'] = iso(closing)
    agency = _field(doc, 'Agency')
    if agency:
        raw['organisation'] = agency
    return True


def _existing(db, source, keys, batch_size):
    if db is None:
        return {}
    previous = {}
    with db.transaction() as s:
        for index in range(0, len(keys), batch_size):
            stmt = select(Tender.identity_key, Tender.reference_no, Tender.description,
                          Tender.organisation, Tender.state, Tender.location, Tender.categories,
                          Tender.closing_at, Tender.closing_date, Tender.documents,
                          Tender.specification_document_count).where(
                Tender.source_id == source.id,
                Tender.identity_key.in_(keys[index:index + batch_size]))
            for item in s.execute(stmt):
                previous[item.identity_key] = item
    return previous


def _fill_missing(raw, saved, zone):
    """Partial feeds must not clear previously captured deadline or detail fields."""
    if saved is None:
        return
    for field in ('reference_no', 'description', 'organisation', 'state', 'location', 'categories', 'documents'):
        if not raw.get(field) and getattr(saved, field):
            raw[field] = getattr(saved, field)
    if raw.get('specification_document_count') is None:
        raw['specification_document_count'] = saved.specification_document_count
    if not date_parts(raw.get('closing_at'), zone)[1]:
        value = iso(saved.closing_at) or iso(saved.closing_date)
        if value:
            raw['closing_at'] = value
            raw['raw_payload']['closing_origin'] = 'previously recorded'


class BrowserSource:
    """Acquire a source only after the original collector has claimed its lease."""

    def __init__(self, source, db=None):
        _validate(source)
        self.source = source
        self.db = db

    def collect(self, cfg, capture=None):
        live = _reader()
        end = time.monotonic() + cfg.fetch_budget
        with live.browser_session() as browser:
            from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

            def read(detail=None):
                left = end - time.monotonic()
                if left < 1:
                    raise FetchError('Browser collection time budget reached.')
                try:
                    data = live.read_public_page(
                        browser, self.source.id, detail=detail,
                        timeout_ms=int(1000 * min(left, cfg.http_timeout)),
                    )
                except BrowserTimeout:
                    raise FetchError(f'{self.source.id} timed out while loading a public page.') from None
                except BrowserError:
                    raise FetchError(f'Could not load the public page using {live.browser_label()}.') from None
                if len(data) > cfg.max_bytes:
                    raise FetchError('Document exceeds the configured size limit.')
                return data

            return self.parse_documents(cfg, read, end)

    def parse_documents(self, cfg, read, end):
        import local_tenders as local
        source = self.source
        body = read()
        if source.id == local.AUS:
            rows = local.read_aus(body, source)
        else:
            rows = local.read_vic(body)
        if len(rows) > cfg.max_records:
            raise FetchError('Record limit exceeded.')
        if not rows:
            raise FetchError('Empty listing. Previous successful collection retained.')
        result = FeedResult(records=rows, pages=1)
        candidates = {}
        browser = _reader().browser_label()
        for raw in rows:
            raw['raw_payload']['import_method'] = 'scheduled public browser listing'
            raw['raw_payload']['browser'] = browser
            normalized = normalize(raw, source)
            if cfg.electrical_ingest and not electrical_match(normalized, SimpleNamespace(categories=())):
                continue
            if normalized['published_at'] is None:
                raise FetchError('Missing publication date. Previous collection retained.')
            key = normalized['identity_key']
            if key in candidates:
                raise FetchError('Duplicate public tender identity.')
            candidates[key] = (raw, normalized)
        previous = _existing(self.db, source, list(candidates), cfg.batch_size)
        cutoff = lifecycle.release_cutoff(cfg, source.id, now())
        remaining = max(0, cfg.max_pages - 1)
        details = source.options.get('fetch_details', True)
        checked = enriched = missing = retained = unverified = 0
        # New and undated notices first. Never visit every unrelated ATM in the RSS.
        order = sorted(candidates, key=lambda k: (k in previous and previous[k].closing_date is not None,
                                                  -candidates[k][1]['published_at'].toordinal()))
        for key in order:
            raw, normalized = candidates[key]
            saved = previous.get(key)
            if cutoff and normalized['published_at'] < cutoff and saved is None:
                continue
            url = raw['tender_url']
            wanted = source.id == local.VIC or ('/Atm/Show/' in url and not normalized['closing_date'])
            if wanted and details and remaining > 0 and end - time.monotonic() > 3 + cfg.delay_ms/1000:
                time.sleep(cfg.delay_ms / 1000)
                remaining -= 1
                checked += 1
                try:
                    payload = read(url)
                except FetchError as exc:
                    # A refused optional detail stops further detail requests for this source.
                    # Do not discard the verified listing or erase an earlier known deadline.
                    details = False
                    result.warnings.append(f'Detail checks stopped. {str(exc)[:160]}')
                else:
                    result.pages += 1
                    if _detail(source.id, raw, payload):
                        enriched += 1
                    else:
                        missing += 1
            _fill_missing(raw, saved, source.timezone)
            if raw['raw_payload'].get('closing_origin'):
                retained += 1
            if not date_parts(raw.get('closing_at'), source.timezone)[1]:
                unverified += 1
        if missing:
            result.warnings.append(f'{missing} detail pages did not match a notice or expected fields.')
        if retained:
            result.warnings.append(f'Kept {retained} previously recorded closing dates.')
        if unverified:
            result.warnings.append(f'{unverified} notices still have no confirmed closing date.')
        if checked:
            log.info('%s public details matched %d/%d', source.id, enriched, checked)
        for warning in result.warnings:
            log.warning('%s: %s', source.id, warning)
        return result


def preview(cfg, source_id):
    import local_tenders as local
    source = collector.source_for(cfg, source_id)
    cfg = replace(cfg, geo_checks_per_run=0)
    result = BrowserSource(source).collect(cfg)
    prepared = local.prepare_import(cfg, {source_id: result.records}, now())
    return {'source_id': source_id, 'received': len(result.records), 'eligible': len(prepared[source_id]),
            'warnings': result.warnings, 'database_changes': False}


def scheduled_collect(db, cfg, source_id):
    source = collector.source_for(cfg, source_id)
    return collector.collect(db, cfg, source_id, scheduled=True, adapter=BrowserSource(source, db))
