"""Import approved notice data. The worker never signs in to a supplier portal."""
import csv
from dataclasses import replace
from io import StringIO
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from app.adapters.base import FeedResult
from app.errors import FetchError, safe_error
from app.normalization import date_parts, plain_text, prepare, STATES, STATUS

log = logging.getLogger(__name__)
PORTALS = {
    'sa_tenders': ('Australia/Adelaide', {'www.contracts.sa.gov.au', 'www.tenders.sa.gov.au'}),
    'sl360': ('Australia/Sydney', {'public.sl360.au', '360providers.apetsoftware.com.au'}),
    'tenderlink_tamworth': ('Australia/Sydney', {'portal.tenderlink.com'}),
}
ALIASES = {'sa': 'sa_tenders', 'providers360': 'sl360', '360': 'sl360',
           'tamworth': 'tenderlink_tamworth', 'tenderlink': 'tenderlink_tamworth'}
NAMES = {'source':'source_id', 'reference':'reference_no', 'notice_id':'reference_no',
         'tender_code':'reference_no', 'buyer':'organisation', 'agency':'organisation',
         'organization':'organisation', 'summary':'description', 'category':'categories',
         'closing_date':'closing_at', 'close_date':'closing_at', 'published_date':'published_at',
         'opening_at':'published_at', 'url':'tender_url', 'project_location':'location'}
COLUMNS = ('source_id', 'reference_no', 'title', 'organisation', 'state', 'location',
           'closing_at', 'published_at', 'tender_url', 'description', 'categories', 'status',
           'external_id')
REQUIRED = set(COLUMNS[:3])


def _column(name):
    key = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
    return NAMES.get(key, key)


def _source(cfg, sid):
    spec = cfg.sources.get(sid)
    if not spec or sid not in PORTALS or spec.format not in ('deferred','sa_html','sl360_public','tamworth_html'):
        raise FetchError('Import requires a supported portal catalogue entry.')
    # This transient object cannot be scheduled or passed to the network registry.
    return replace(spec, format='authorised_csv', enabled=True, timezone=PORTALS[sid][0])


def _record(row, spec, line):
    def fail(reason):
        raise FetchError(f'CSV line {line} ({spec.id}) {reason}')
    if not plain_text(row.get('reference_no')) or not plain_text(row.get('title')):
        fail('needs a reference and title.')
    for key, limit in [('reference_no',255), ('external_id',512), ('title',1024),
                       ('organisation',512), ('location',512), ('description',32000),
                       ('categories',2048), ('tender_url',2000)]:
        if len(row.get(key,'')) > limit:
            fail('field too long - ' + key)
    link = row.get('tender_url')
    if link:
        try:
            u = urlsplit(link)
            valid = (u.scheme == 'https' and u.netloc.lower() in PORTALS[spec.id][1]
                     and not u.fragment and not re.search(r'[\s\\]', link)
                     and not re.search(r'token|secret|password|session|nonce|signature|api.key', link, re.I))
        except ValueError:
            valid = False
        if not valid:
            fail('use a permanent public HTTPS link for this portal or leave it blank.')
    state = row.get('state','')
    if state and STATES.get(state.casefold(), state.upper()) not in STATES.values():
        fail('invalid state.')
    row['status'] = (row.get('status') or 'open').lower()
    if row['status'] not in STATUS:
        fail('invalid status.')
    for field in ['closing_at','published_at']:
        value = row.get(field)
        if not value:
            continue
        if spec.id == 'tenderlink_tamworth':
            value = re.sub(r'\s+AET$', '', value, flags=re.I)
        if not re.search(r'\b\d{1,2}[/-]\d{1,2}[/-]\d{4}\b|^\d{4}-\d\d-\d\d',value):
            fail('use YYYY-MM-DD or DD/MM/YYYY for ' + field)
        _, day, _, precision = date_parts(value, spec.timezone)
        if not day or not 1900 <= day.year <= 2200:
            fail('invalid ' + field)
        if spec.id == 'sl360' and precision == 'assumed_timezone':
            fail('include the UTC offset on SL360 times, e.g. +08:00 for Perth.')
        row[field] = value
    row['external_id'] = row.get('external_id') or row['reference_no']
    if not plain_text(row['external_id']):
        fail('invalid external ID.')
    row['categories'] = [v.strip() for v in row.get('categories','').split('|') if v.strip()]
    row['raw_payload'] = {'origin':'authorised_csv'}
    return row


def parse_export(cfg, path):
    with Path(path).open('rb') as stream:
        data = stream.read(cfg.max_bytes + 1)
    if len(data) > cfg.max_bytes or b'\0' in data:
        raise FetchError('Invalid or oversized CSV file.')
    groups = {}
    try:
        reader = csv.reader(StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        header = [_column(x) for x in next(reader, [])]
        if len(set(header)) != len(header) or not REQUIRED <= set(header) <= set(COLUMNS):
            raise FetchError('CSV header is invalid. Use the supplied notice template.')
        count = 0
        for values in reader:
            if not any(v.strip() for v in values):
                continue
            count += 1
            if len(values) != len(header) or count > cfg.max_records:
                raise FetchError(f'Wrong CSV field count or too many records at line {reader.line_num}.')
            row = dict(zip(header, [v.strip() for v in values]))
            sid = row.pop('source_id').lower()
            sid = ALIASES.get(sid, sid)
            spec = _source(cfg, sid)
            groups.setdefault(sid, []).append(_record(row, spec, reader.line_num))
    except (UnicodeError, csv.Error):
        raise FetchError('Expected a UTF-8 comma-separated notice export.') from None
    if not groups:
        raise FetchError('Empty export. Previous notices retained.')
    # Validate every group and conflicting duplicate before the first write.
    for sid, records in groups.items():
        prepare(FeedResult(records=records), _source(cfg, sid))
    return groups


class _Export:
    def __init__(self, records):
        self.records = records

    def collect(self, cfg, capture=None):
        return FeedResult(records=self.records, pages=1,
                          warnings=['Authorised CSV import. No portal request was made.'])


def import_file(db, cfg, path):
    from app.services import collector
    groups = parse_export(cfg, path)
    jobs = []
    from app.services import post_fetch
    with post_fetch.stage(db,cfg):
        for sid, rows in groups.items():
            local = replace(cfg, sources={**cfg.sources, sid:_source(cfg, sid)})
            job = collector.collect(db, local, sid, adapter=_Export(rows))
            jobs.append(job)
            if job['status'] != 'succeeded':
                raise FetchError(f'Import failed for {sid}. See job history. Safe to re-import stable IDs.')
    return jobs


def poll_inbox(db, cfg, folder=None):
    """Pick up at most one completed export per poll. Never follow symlinks."""
    root = Path(folder) if folder else Path.home() / '.tenderai-inbox'
    if root.is_symlink() or not root.is_dir():
        return
    info = root.stat()
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise FetchError('The import inbox must be worker-owned and private (0700).')
    for path in sorted(root.glob('*.csv')):
        if path.is_symlink() or not path.is_file() or path.stat().st_mtime > time.time()-30:
            continue
        claimed = root / (path.name + '.' + uuid4().hex + '.processing')
        try:
            path.rename(claimed)
        except FileNotFoundError:
            continue
        try:
            jobs = import_file(db, cfg, claimed)
        except Exception as exc:
            claimed.rename(claimed.with_suffix('.failed'))
            log.error('Notice import failed (%s). Inspect the private inbox.', safe_error(exc))
        else:
            claimed.rename(claimed.with_suffix('.done'))
            log.info('Imported notice export. Job IDs %s', [j['id'] for j in jobs])
        break
