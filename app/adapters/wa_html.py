"""Public Tenders WA New This Week listing and optional public notice details."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from app.adapters.base import Adapter, FeedResult
from app.config import WA_HOST, WA_URL
from app.errors import FetchError
from app.http import FeedClient
from app.normalization import date_parts, iso

ZONE = 'Australia/Perth'
DETAIL_PATH = '/watenders/tender/display/tender-details.action'
DETAIL_BASE = 'https://' + WA_HOST + DETAIL_PATH
DETAIL_REFRESH = timedelta(hours=24)
MAX_DETAIL_REQUESTS = 50


def clean(element):
    return ' '.join(element.get_text(' ', strip=True).split()) if element else ''


def detail_id(href):
    """Never follow a scraped URL. Take only the ID and construct a public URL."""
    try:
        url = urlsplit(urljoin(WA_URL, href))
        if (url.scheme == 'https' and url.hostname == WA_HOST and url.port in (None, 443)
                and not url.username and not url.password and url.path == DETAIL_PATH):
            ids = parse_qs(url.query).get('id', [])
            if len(ids) == 1 and re.fullmatch(r'[0-9]{1,32}', ids[0]):
                return ids[0]
    except (ValueError, TypeError):
        pass
    raise FetchError('WA notice does not have a valid public tender ID')


def parse_listing(body):
    soup = BeautifulSoup(body, 'html.parser')
    table = soup.select_one('#tenderSearchResultsTable')
    message = clean(soup.select_one('.searchResultsMessage'))
    if re.search(r'truncat|too many|limit exceeded', message, re.I):
        raise FetchError('WA search results truncated, refusing partial save')
    rows = table.select('tbody > tr') if table else []
    if not rows:
        if re.search(r'\bno (?:matching )?(?:records|results|tenders)\b', message, re.I):
            return []
        raise FetchError('WA search table missing or unrecognized, keeping previous collection')

    # The server sends the whole table, including rows paginated in the browser.
    for name in ('agency', 'category'):
        counts = [re.search(r'\((\d+)\)$', clean(option))
                  for option in soup.select(f'#{name} option:not([value="all"])')]
        if counts and all(counts) and sum(int(m[1]) for m in counts) != len(rows):
            raise FetchError('WA listing row count does not match search filters')

    seen, records = set(), []
    for tr in rows:
        cells = tr.find_all('td', recursive=False)
        if len(cells) < 5:
            raise FetchError('WA listing row is incomplete')
        agency, category, number, details, deadline = cells[:5]
        link = details.select_one('a[href]')
        external = detail_id(link['href'] if link else '')
        if external in seen:
            raise FetchError('Duplicate WA ID in listing')
        seen.add(external)
        ref = clean(number.find('b'))
        status = clean(number.select_one('.tenderState'))
        parts = list(number.stripped_strings)
        closing = clean(deadline.select_one('.SUMMARY_CLOSINGDATE'))
        if (not ref or not clean(link) or not clean(agency) or status != 'Current'
                or status not in parts or parts.index(status) + 1 >= len(parts)
                or date_parts(closing, ZONE)[0] is None):
            raise FetchError('Unrecognized WA reference, status, title, agency or closing time')

        summary = clean(details.select_one('.SUMMARY_SMALL'))
        metadata = {
            'request_type': parts[parts.index(status) + 1],
            'invited_only': 'limited sourcing - invited' in clean(number).casefold(),
            'dcsp_flag': 'DCSP' in parts,
            'mandatory_briefing_flag': 'briefing/site visit is mandatory' in summary.casefold(),
            'qualification_notes': [' '.join(t.split()) for t in list(details.stripped_strings)[1:]
                                    if re.search(r'pre-qualification|restricted to', t, re.I)],
        }
        records.append(dict(
            external_id=external, reference_no=ref, title=clean(link),
            organisation=clean(agency), categories=[clean(category)], state='WA',
            country='Australia', status='open', closing_at=closing,
            tender_url=f'{DETAIL_BASE}?id={external}&action=display-tender-details',
            description=summary, raw_payload={'listing': metadata},
        ))
    return records


def parse_detail(body, reference):
    doc = BeautifulSoup(body, 'html.parser')
    title = doc.select_one('#tbtitle')
    table = title.find_next('table') if title else None
    if not table:
        raise FetchError('WA public tender details unavailable')
    fields = {}
    for tr in table.select('tr'):
        cells = tr.find_all('td', recursive=False)
        if len(cells) == 2:
            fields[clean(cells[0]).rstrip(':').casefold()] = cells[1]
    if clean(fields.get('number')) != reference or clean(fields.get('status')) != 'Current':
        raise FetchError('WA detail reference or status does not match the listing')
    regions = list(fields['region/s'].stripped_strings) if 'region/s' in fields else []
    unspsc = []
    for k, value in fields.items():
        if k.startswith('unspsc'):
            match = re.fullmatch(r'(.+?)\s*-\s*\((\d+)%\)', clean(value))
            if match:
                unspsc.append({'description': match[1].strip(), 'percentage': int(match[2])})

    # Search-window boundaries and specification version dates are NOT release dates.
    published = None
    for label in ('release date', 'opening date', 'published date', 'date published'):
        value = clean(fields.get(label))
        if value and date_parts(value, ZONE)[1] is not None:
            published = value
            break
    description = doc.select_one('#description')
    scope = '\n'.join(clean(td) for td in description.select('tr > td') if not td.find_parent('td')) if description else ''
    documents = doc.select_one('#documents')
    files = documents.find_next('table') if documents else None
    count = len(files.select('.LIST_TITLE')) if files and 'nospace2' in files.get('class', []) else None
    briefings = []
    for section in doc.select('table#briefing'):
        dates = []
        for item in section.select('td > b'):
            stamp = date_parts(clean(item), ZONE)[0]
            if stamp:
                dates.append(iso(stamp))
        briefings.append({'type': clean(section.find('th')), 'starts_at': dates})
    return dict(regions=regions, unspsc=unspsc, briefings=briefings, description=scope,
                published_at=published, specification_document_count=count)


class WAHTMLAdapter(Adapter):
    accept = 'text/html, application/xhtml+xml'
    load_details = None

    def parse(self, body, base):
        return parse_listing(body), None

    def collect(self, cfg, client_factory=FeedClient, capture=None, validators=None):
        # Always refresh the rolling search, even when yesterday's listing had an ETag.
        result = FeedResult()
        with client_factory(cfg, self.source) as client:
            response = client.get(WA_URL, self.accept)
            if urlsplit(response.url).path != urlsplit(WA_URL).path:
                raise FetchError('WA redirected away from the tender search')
            result.records = parse_listing(response.body)
            result.pages = 1
            if len(result.records) > cfg.max_records:
                raise FetchError('WA record limit exceeded')
            if capture:
                # Public HTML contains transient session data. Save sanitized data only.
                import json
                capture(1, json.dumps(result.records, ensure_ascii=False).encode())
            if not result.records:
                result.warnings.append('Empty WA search. Previous records retained.')
                return result

            cache = self.load_details([r['external_id'] for r in result.records]) if self.load_details else {}
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - DETAIL_REFRESH
            pending = []
            for row in result.records:
                checked, detail = cache.get(row['external_id'], (None, None))
                if detail:
                    row['raw_payload']['detail'] = detail
                    if checked:
                        row['raw_payload']['detail_checked_at'] = checked.isoformat()
                if not checked or checked <= cutoff:
                    pending.append((checked or datetime.min, row))
            pending.sort(key=lambda pair: pair[0])
            # Keep a valid listing usable even if an optional detail page is unavailable.
            for _, row in pending[:MAX_DETAIL_REQUESTS]:
                try:
                    if client.remaining() <= cfg.http_timeout + cfg.delay_ms / 1000 + 1:
                        break
                    detail_page = client.get(row['tender_url'], self.accept)
                    if detail_id(detail_page.url) != row['external_id']:
                        raise FetchError('WA detail redirected to a different record')
                except FetchError as exc:
                    result.warnings.append(f"WA detail {row['external_id']} unavailable: {exc}")
                    # Avoid further requests after a refusal or network error.
                    break
                try:
                    detail = parse_detail(detail_page.body, row['reference_no'])
                except FetchError as exc:
                    result.warnings.append(f"WA detail {row['external_id']} skipped: {exc}")
                    continue
                row['raw_payload'].update(detail=detail, detail_checked_at=datetime.now(
                    timezone.utc).replace(tzinfo=None).isoformat())

        incomplete = 0
        for row in result.records:
            detail = row['raw_payload'].get('detail')
            if detail is None:
                incomplete += 1
                continue
            row['categories'] = list(dict.fromkeys(row['categories'] + [
                u['description'] for u in detail['unspsc'] if u.get('description')]))
            row['location'] = ', '.join(detail['regions']) or None
            row['description'] = detail['description'] or row['description']
            row['published_at'] = detail['published_at']
            row['specification_document_count'] = detail['specification_document_count']
        if incomplete:
            result.warnings.append(f'{incomplete} WA notices have listing data only. Details pending.')
        if any(not r.get('published_at') for r in result.records):
            result.warnings.append('WA release dates missing where the public notice has no explicit release field.')
        return result


def saved_details(db, ids):
    """Reuse public WA details on brief failures, with no dedicated WA table."""
    from sqlalchemy import select
    from app.models import Tender
    found = {}
    with db.transaction() as session:
        for offset in range(0, len(ids), 250):
            rows = session.execute(select(Tender.external_id, Tender.raw_payload).where(
                Tender.source_id == 'wa_tenders',
                Tender.external_id.in_(ids[offset:offset+250])))
            for external, payload in rows:
                fields = (payload or {}).get('fields', {})
                if not isinstance(fields, dict) or not isinstance(fields.get('detail'), dict):
                    continue
                try:
                    checked = datetime.fromisoformat(fields.get('detail_checked_at', ''))
                    if checked.tzinfo is not None:
                        checked = checked.astimezone(timezone.utc).replace(tzinfo=None)
                except (ValueError, TypeError):
                    checked = None
                found[external] = checked, fields['detail']
    return found
