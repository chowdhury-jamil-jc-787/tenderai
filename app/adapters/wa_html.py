"""Tenders WA weekly notices with Perth release dates and optional public details.

WA_RELEASE_MODE=auto also checks the public one-day form when dates are missing.
WA_RELEASE_MODE=weekly uses only public GET listings and detail pages.
Only an explicit date or a unique intersection of official Release Date ranges
can date a listing. Never use document dates or collection timestamps.
--check-details reads live public detail links without the database or date form.
--check-saved reports the last committed WA collection without contacting WA.
--check-weekly previews evidence from today's listing and saved WA rows.
--check-release tests the direct form independently, without cached dates.
For a verified missing date, run python -m app.adapters.wa_html --help.
The manual repair is never invoked by scheduled collection.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import logging
import os
import re
import time as clock
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import Adapter, FeedResult
from app.config import WA_HOST, WA_URL
from app.errors import FetchError
from app.http import FeedClient, retry_after
from app.normalization import date_parts, iso

ZONE = 'Australia/Perth'
DETAIL_PATH = '/watenders/tender/display/tender-details.action'
DETAIL_BASE = 'https://' + WA_HOST + DETAIL_PATH
DETAIL_REFRESH = timedelta(hours=24)
MAX_DETAIL_REQUESTS = 50
DETAIL_INTERVAL = 4.0  # Seconds between WA request starts, including the first detail.
RESUME_LABEL = ' Resume after WA ID '

MAX_RELEASE_DAYS = 8  # "New This Week" includes both ends of the seven-day span.
SEARCH_BASE = WA_URL.split('?', 1)[0]
WEEKLY_RETURN = '/tender/search/tender-search.action?action=advanced-tender-search-new-tenders'
log = logging.getLogger(__name__)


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
    return _listing_rows(BeautifulSoup(body, 'html.parser'))


def _listing_rows(soup):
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


def _release_window(soup):
    """Read back the portal's actual Release Date criteria in Perth calendar days."""
    form = soup.select_one('form#searchCriteriaForm')
    if form is None:
        return None
    days = []
    for name in ('openingDateFromString', 'openingDateToString'):
        fields = form.select(f'input[name="{name}"]')
        if len(fields) != 1:
            return None
        try:
            days.append(datetime.strptime(fields[0].get('value', '').strip(), '%d/%m/%Y').date())
        except ValueError:
            return None
    if not 0 <= (days[1] - days[0]).days < MAX_RELEASE_DAYS:
        return None
    return tuple(days)


def _mode():
    value = os.getenv('WA_RELEASE_MODE', 'auto').strip().lower()
    if value not in ('auto', 'weekly'):
        raise FetchError('WA_RELEASE_MODE must be auto or weekly')
    return value


def _weekly_window(listing):
    """Accept only a current, complete Perth New This Week filter."""
    if len(listing.select('form#searchCriteriaForm')) != 1:
        return None
    selected = listing.select('form#searchCriteriaForm select[name="state"] option[selected]')
    if len(selected) != 1 or selected[0].get('value') != 'Open':
        return None
    bounds = _release_window(listing)
    if (not bounds or bounds[1] != datetime.now(ZoneInfo(ZONE)).date()
            or (bounds[1] - bounds[0]).days != MAX_RELEASE_DAYS - 1):
        return None
    return bounds


def _weekly_evidence(row, bounds, prior):
    """Store at most two positive observations for this exact WA notice.

    Each appearance proves that the release day lies within the displayed
    inclusive date range. The first and latest weekly ranges are sufficient.
    No inference from disappearance, first-seen time or a lone date range.
    """
    fields = row['raw_payload']
    if row.get('published_at') or not bounds:
        if isinstance(prior, dict):
            fields['wa_release_evidence'] = prior
        return
    lo, hi = bounds
    identity = [row['external_id'], row['reference_no'], row['organisation'], row['title']]
    current = [lo.isoformat(), hi.isoformat()]
    evidence = {'identity': identity, 'first': current, 'latest': current}
    fields['wa_release_evidence'] = evidence
    if not isinstance(prior, dict) or prior.get('identity') != identity:
        return
    try:
        first, last = prior['first'], prior['latest']
        if not all(isinstance(pair, list) and len(pair) == 2 for pair in (first, last)):
            return
        a, b = map(date.fromisoformat, first)
        c, d = map(date.fromisoformat, last)
    except (KeyError, ValueError, TypeError):
        return
    span = timedelta(days=MAX_RELEASE_DAYS - 1)
    if b - a != span or d - c != span or not a <= c <= lo <= b:
        return
    evidence['first'] = first
    if lo != b:
        return
    closing = date_parts(row['closing_at'], ZONE)[1]
    if closing is None or lo > closing:
        return
    row['published_at'] = lo.isoformat()
    fields['published_origin'] = 'WA overlapping weekly release filters'


def _day_url(day):
    value = day.strftime('%d/%m/%Y')
    query = urlencode(dict(action='do-advanced-tender-search', state='Open',
                           openingDateFromString=value, openingDateToString=value,
                           viaSearchButton='true'))
    return f'{SEARCH_BASE}?{query}'


def _key(row):
    return row['external_id'], row['reference_no']


def _form_target(page):
    """Use only the official public search action, never an arbitrary form URL."""
    forms = page.select('form#searchCriteriaForm')
    if len(forms) != 1:
        raise FetchError('Missing or ambiguous WA search form')
    form = forms[0]
    method = form.get('method', 'get').strip().lower()
    try:
        target = urlsplit(urljoin(SEARCH_BASE, form.get('action', '')))
        params = parse_qs(target.query, keep_blank_values=True, max_num_fields=16)
    except (ValueError, TypeError):
        raise FetchError('Invalid WA search action') from None
    if target._replace(query='', fragment='').geturl() != SEARCH_BASE or target.fragment:
        raise FetchError('Unexpected WA search destination')
    if method == 'get' and 'CSRFNONCE' not in params:
        return None  # Older public forms without a session token.
    tokens = params.get('CSRFNONCE', [])
    if method != 'post' or len(tokens) != 1 or not re.fullmatch('[a-zA-Z0-9_-]{16,128}', tokens[0]):
        raise FetchError('WA search form or session token unavailable')
    # Rebuild from constants. Never store the temporary action with a tender.
    return SEARCH_BASE + '?' + urlencode({
        'CSRFNONCE': tokens[0], 'noreset': 'yes', 'action': 'do-advanced-tender-search',
    })


def _post_day(client, cfg, accept, target, day):
    """The public form is a read-only search. Keep cookies in this FeedClient only."""
    url = client.validate(target)
    value = day.strftime('%d/%m/%Y')
    fields = {
        'action': 'do-advanced-tender-search', 'state': 'Open',
        'openingDateFromString': value, 'openingDateToString': value,
        'viaSearchButton': 'true', 'type': 'Any', 'workType': 'any',
        'app': '2', 'dcsp': '2', 'groupBy': 'None', 'anyWord': 'exactMatch',
    }
    headers = {'Accept': accept, 'Origin': 'https://' + WA_HOST, 'Referer': WA_URL}
    # Keep the shared deadline and request spacing, even across GET/POST changes.
    if client.last_request is not None:
        delay = max(1.25, cfg.delay_ms / 1000)
        wait = max(0, client.last_request + delay - clock.monotonic())
        if wait >= client.remaining():
            raise FetchError('Fetch budget exceeded')
        clock.sleep(wait)
    client.last_request = clock.monotonic()
    if hasattr(client, 'wa_release'):
        return client.wa_release(url,fields,headers)
    try:
        with client.client.stream('POST', url, data=fields, headers=headers,
                                  follow_redirects=False,
                                  timeout=min(cfg.http_timeout, client.remaining())) as response:
            client.remaining()
            if response.status_code != 200:
                raise FetchError(f'WA release form HTTP {response.status_code}',
                                 retry_after(response.headers.get('retry-after')))
            media = response.headers.get('content-type', '').partition(';')[0].strip().lower()
            if media not in ('text/html', 'application/xhtml+xml'):
                raise FetchError('WA release search did not return HTML')
            size = response.headers.get('content-length', '')
            if size.isdigit() and (len(size) > 18 or int(size) > cfg.max_bytes):
                raise FetchError('WA release search exceeded byte limit')
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                client.remaining()
                if len(body) + len(chunk) > cfg.max_bytes:
                    raise FetchError('WA release search exceeded byte limit')
                body.extend(chunk)
            client.remaining()
            return bytes(body)
    except httpx.HTTPError as exc:
        # Do not put a session URL, cookie or portal body in job history.
        raise FetchError(f'WA search network error ({type(exc).__name__})') from None


def _release_dates(client, cfg, accept, result, window, listing):
    """Return False on network refusal so optional detail requests stop as well."""
    if not window:
        return True
    first, last = window
    wanted = {_key(row): row for row in result.records if not row.get('published_at')}
    if not wanted:
        return True
    matches = {}
    can_continue = True
    page = listing
    using_post = None
    for index in range((last - first).days + 1):
        # New notices usually appear in the last one or two Perth days.
        # Keep confirmed matches even if an older search becomes unavailable.
        day = last - timedelta(days=index)
        if result.pages >= cfg.max_pages:
            result.warnings.append('WA release search reached the configured page limit.')
            break
        try:
            if client.remaining() <= cfg.http_timeout + cfg.delay_ms / 1000 + 1:
                result.warnings.append('WA release search stopped at the fetch time budget.')
                can_continue = False
                break
            target = _form_target(page)
            if using_post is None:
                using_post = target is not None
            if using_post != (target is not None):
                raise FetchError('WA search form changed during collection')
            if target is None:
                response = client.get(_day_url(day), accept)
                if response.url.split('?', 1)[0] != SEARCH_BASE:
                    raise FetchError('WA redirected away from the release search')
                body = response.body
            else:
                body = _post_day(client, cfg, accept, target, day)
        except FetchError as exc:
            result.warnings.append(f'WA release search stopped on {day}: {exc}')
            can_continue = False
            break
        result.pages += 1
        # Read the next form from the response so rotating tokens remain valid.
        page = BeautifulSoup(body, 'html.parser')
        if _release_window(page) != (day, day):
            result.warnings.append(f'WA did not confirm the requested release date {day}.')
            can_continue = False
            break
        try:
            daily = _listing_rows(page)
        except FetchError as exc:
            result.warnings.append(f'WA release results for {day} unavailable: {exc}')
            continue
        for item in daily:
            key = _key(item)
            if key in wanted:
                matches.setdefault(key, set()).add(day)

    for key, days in matches.items():
        row = wanted[key]
        closing_day = date_parts(row['closing_at'], ZONE)[1]
        if len(days) != 1 or next(iter(days)) > closing_day:
            result.warnings.append(f'WA conflicting release dates for notice {key[0]}.')
            continue
        row['published_at'] = next(iter(days)).isoformat()
        row['raw_payload']['published_origin'] = (
            'WA single-day release form' if using_post else 'WA single-day release search'
        )
    return can_continue


def _in_scope(cfg, row):
    """Check the same electrical scope used by the collector."""
    from types import SimpleNamespace
    from app.services.filters import electrical_match
    return not cfg.electrical_ingest or electrical_match(row, SimpleNamespace(categories=()))


def _needs_release_date(cfg, row):
    return not row.get('published_at') and _in_scope(cfg, row)


def parse_detail(body, reference):
    doc = BeautifulSoup(body, 'html.parser')
    title = doc.select_one('#tbtitle')
    table = title.find_next('table') if title else None
    if not table:
        raise FetchError('WA public tender details unavailable')
    fields = {}
    for tr in table.select('tr'):
        cells = tr.find_all(['th', 'td'], recursive=False)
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
    for label in ('release date', 'opening date', 'published date', 'date published',
                  'date released', 'advertised date', 'date advertised'):
        value = clean(fields.get(label))
        if value and date_parts(value, ZONE)[1] is not None:
            published = value
            break
    description = doc.select_one('#description')
    scope = '\n'.join(clean(td) for td in description.select('tr > td') if not td.find_parent('td')) if description else ''
    documents = doc.select_one('#documents')
    files = documents.find_next('table') if documents else None
    names = None
    if files and 'nospace2' in files.get('class', []):
        # Names only. The supplier download links may require a login.
        names = [clean(item) for item in files.select('.LIST_TITLE') if clean(item)]
    count = len(names) if names is not None else None
    briefings = []
    for section in doc.select('table#briefing'):
        dates = []
        for item in section.select('td > b'):
            stamp = date_parts(clean(item), ZONE)[0]
            if stamp:
                dates.append(iso(stamp))
        briefings.append({'type': clean(section.find('th')), 'starts_at': dates})
    return dict(regions=regions, unspsc=unspsc, briefings=briefings, description=scope,
                published_at=published, specification_document_count=count,
                specification_document_names=names)


def _detail_links(listing):
    """Reproduce the official weekly navigation without persisting session URLs.

    Use the portal's return path only when it exactly matches the known weekly
    search. Never follow arbitrary query parameters or cross-origin URLs.
    """
    links = {}
    for tr in listing.select('#tenderSearchResultsTable tbody > tr'):
        cells = tr.find_all('td', recursive=False)
        anchor = cells[3].select_one('a[href]') if len(cells) >= 4 else None
        if anchor is None:
            continue
        href = anchor['href']
        key = detail_id(href)
        try:
            args = parse_qs(urlsplit(href).query, keep_blank_values=True, max_num_fields=16)
        except ValueError:
            continue
        if (args.get('action') == ['display-tender-details']
                and args.get('returnUrl') == [WEEKLY_RETURN]):
            links[key] = DETAIL_BASE + '?' + urlencode({
                'id': key, 'action': 'display-tender-details', 'returnUrl': WEEKLY_RETURN,
            })
    return links


class _SavedDetails(dict):
    """Existing ID -> (timestamp, detail) mapping with optional job progress."""
    resume_after = None


def _resume_id(summary):
    # The collector already commits warnings with the data in one transaction.
    # Only a public numeric position is needed. No unrelated tender is cached.
    if not isinstance(summary, dict) or not isinstance(summary.get('warnings'), list):
        return None
    for item in summary['warnings']:
        if isinstance(item, str) and item.startswith('WA details:'):
            position = item.partition(RESUME_LABEL)[2]
            if re.fullmatch(r'[0-9]{1,32}', position):
                return position
    return None


def _queue(cfg, pending, resume_after=None):
    """Prioritise relevant notices, then rotate ties when a list spans several runs."""
    if not pending:
        return []
    groups = {}
    day = datetime.now(ZoneInfo(ZONE)).date().toordinal()
    for checked, row in pending:
        # A retained notice may have qualified through its detail categories.
        stored = 'detail' in row['raw_payload']
        priority = (not (stored or _in_scope(cfg, row)), stored, checked)
        groups.setdefault(priority, []).append(row)
    ordered = []
    for priority in sorted(groups):
        rows = sorted(groups[priority], key=lambda item: item['external_id'])
        # Rotate a bounded batch so a long list does not always end at the same IDs.
        step = MAX_DETAIL_REQUESTS if len(rows) > MAX_DETAIL_REQUESTS else 1
        start = (day * step) % len(rows)
        # Rotate within a priority group only. A checkpoint can never replace
        # a listing URL or move unrelated records ahead of electrical leads.
        if resume_after:
            for index, item in enumerate(rows):
                if item['external_id'] == resume_after:
                    start = index + 1
                    break
        ordered.extend(rows[start:] + rows[:start])
    return ordered


def _pause_before_detail(client, cfg):
    previous = getattr(client, 'last_request', None)
    interval = max(DETAIL_INTERVAL, cfg.delay_ms / 1000)
    pause = 0 if previous is None else max(0, interval - (clock.monotonic() - previous))
    # Reserve a full request timeout and some time to finish parsing.
    if client.remaining() <= cfg.http_timeout + pause + 1:
        return False
    if pause:
        clock.sleep(pause)
    return True


def _read_details(client, cfg, accept, listing, pending, result, *, saved=None):
    """Read each distinct public notice at most once, within the shared budget.

    A missing or forbidden individual record need not invalidate another one.
    Stop on rate limits, explicit retry delays, gateway blocks or repeated
    refusals. Never replay a refused request or try a different route for it.
    """
    links = _detail_links(listing)
    queue = _queue(cfg, pending, getattr(saved, 'resume_after', None))
    attempted = denied = 0
    matched = []
    stopped = False
    for row in queue[:MAX_DETAIL_REQUESTS]:
        key = row['external_id']
        target = links.get(key, row['tender_url'])
        status = None
        gateway = False

        def observe(response):
            nonlocal status, gateway
            status = response.status_code
            headers = response.headers
            gateway = (headers.get('cf-mitigated', '').lower() == 'challenge'
                       or (status == 403 and (
                           'application-gateway' in headers.get('server', '').lower()
                           or 'cloudfront' in headers.get('x-cache', '').lower())))

        session = getattr(client, 'client', None)
        hooks = session.event_hooks['response'] if isinstance(session, httpx.Client) else None
        try:
            if not _pause_before_detail(client, cfg):
                result.warnings.append('WA detail fetch reached its time budget.')
                stopped = True
                break
            if hooks is not None:
                hooks.append(observe)
            attempted += 1
            page = client.get(target, accept)
        except FetchError as exc:
            match = re.match(r'HTTP (\d{3})\b', str(exc))
            if match:
                status = int(match[1])
            reason = f'HTTP {status}' if status and status >= 400 else 'request failed'
            if gateway:
                reason += ' (gateway or verification required)'
            result.warnings.append(f'WA detail {key} unavailable: {reason}.')
            if status == 403:
                denied += 1
            if (exc.retry_after is not None or gateway or denied >= 2
                    or status not in (403, 404, 410)):
                stopped = True
                break
            continue
        finally:
            if hooks is not None and observe in hooks:
                hooks.remove(observe)
        if gateway:
            result.warnings.append(f'WA detail {key} requires verification.')
            stopped = True
            break
        try:
            if detail_id(page.url) != key:
                raise FetchError('WA detail redirected to a different record')
            detail = parse_detail(page.body, row['reference_no'])
        except FetchError as exc:
            result.warnings.append(f'WA detail {key} skipped: {exc}')
            if str(exc) == 'WA public tender details unavailable':
                stopped = True
                break
            continue
        # A truncated page must not replace a previously useful record.
        old = row['raw_payload'].get('detail') or {}
        if any(old.get(k) and not detail.get(k) for k in ('regions', 'unspsc', 'description')):
            result.warnings.append(f'WA detail {key} incomplete. Saved detail retained.')
            continue
        matched.append((row, detail))
        if saved is None and (len(matched) == 1 or len(matched) % 5 == 0):
            print(f'Live details matched {len(matched)}/{len(queue)}', flush=True)

    if attempted < len(queue):
        note = (f'WA details: {attempted} attempted, {len(matched)} refreshed, '
                f'{len(queue) - attempted} deferred to a later collection.')
        if isinstance(saved, _SavedDetails):
            last = queue[attempted - 1]['external_id'] if attempted else saved.resume_after
            if last:
                note += RESUME_LABEL + last
        result.warnings.append(note)
    log.info('WA public details: queued=%d attempted=%d refreshed=%d denied=%d',
             len(queue), attempted, len(matched), denied)
    return matched, not stopped


def _merge_details(records):
    incomplete = 0
    for row in records:
        detail = row['raw_payload'].get('detail')
        if detail is None:
            incomplete += 1
            continue
        row['categories'] = list(dict.fromkeys(row['categories'] + [
            u['description'] for u in detail['unspsc'] if u.get('description')]))
        row['location'] = ', '.join(detail['regions']) or None
        row['description'] = detail['description'] or row['description']
        if detail.get('published_at') and detail.get('published_origin', 'WA detail') == 'WA detail':
            row['published_at'] = detail['published_at']
            row['raw_payload']['published_origin'] = 'WA detail'
        row['specification_document_count'] = detail['specification_document_count']
    return incomplete


WA_HOME = 'https://' + WA_HOST + '/watenders/index.do'


def _weekly_page(client, accept):
    """Use the current public menu in the same cookie jar as the listing."""
    try:
        home = client.get(WA_HOME, accept)
    except FetchError as exc:
        if str(exc).startswith('HTTP 403'):
            raise FetchError('HTTP 403 at WA landing page. Use the authorised WA listing import.',max(86400,exc.retry_after or 0)) from None
        raise
    if home.url.split('?', 1)[0] != WA_HOME:
        raise FetchError('WA landing page redirected. Previous notices retained.')
    soup = BeautifulSoup(home.body, 'html.parser')
    for anchor in soup.select('a[href]'):
        try:
            link = urljoin(WA_HOME, anchor['href'])
            if link.partition('?')[0] != SEARCH_BASE or '#' in link:
                continue
            params = parse_qs(urlsplit(link).query, keep_blank_values=True,
                              max_num_fields=2, strict_parsing=True)
        except ValueError:
            continue
        if (params.get('action') != ['advanced-tender-search-new-tenders']
                or set(params) - {'action', 'CSRFNONCE'}):
            continue
        if 'CSRFNONCE' in params and not re.fullmatch('[a-zA-Z0-9_-]{1,160}', params['CSRFNONCE'][0]):
            continue
        # No second attempt or alternate endpoint on refusal. Never save the menu URL.
        # Supply the actual navigation source, never a session-bearing URL.
        if isinstance(client, FeedClient):
            client.client.headers['Referer'] = WA_HOME
        try:
            return client.get(link, accept)
        except FetchError as exc:
            if str(exc).startswith('HTTP 403'):
                raise FetchError('HTTP 403 at WA weekly listing. Use the authorised WA listing import.',max(86400,exc.retry_after or 0)) from None
            raise
    raise FetchError('WA New This Week link missing. Previous notices retained.')


class WAHTMLAdapter(Adapter):
    accept = 'text/html, application/xhtml+xml'
    load_details = None
    # The public browser reader only uses the weekly listing and public GET
    # details. A date form refusal previously cancelled the whole detail queue.
    weekly_only = False

    def parse(self, body, base):
        return parse_listing(body), None

    def collect(self, cfg, client_factory=FeedClient, capture=None, validators=None):
        # Always refresh the rolling search, even when yesterday's listing had an ETag.
        result = FeedResult()
        direct = not self.weekly_only and _mode() == 'auto'
        with client_factory(cfg, self.source) as client:
            response = _weekly_page(client, self.accept)
            if response.url.split('?', 1)[0] != SEARCH_BASE:
                raise FetchError('WA redirected away from the tender search')
            listing = BeautifulSoup(response.body, 'html.parser')
            result.records = _listing_rows(listing)
            result.pages = 1
            if len(result.records) > cfg.max_records:
                raise FetchError('WA record limit exceeded')
            if not result.records:
                if capture:
                    capture(1, b'[]')
                result.warnings.append('Empty WA search. Previous records retained.')
                return result

            cache = self.load_details([r['external_id'] for r in result.records]) if self.load_details else {}
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - DETAIL_REFRESH
            pending = []
            saved_days = {}
            bounds = _weekly_window(listing)
            if not bounds and not direct:
                result.warnings.append('WA weekly release filter missing or stale. No range evidence added.')
            for row in result.records:
                checked, detail = cache.get(row['external_id'], (None, None))
                detail = dict(detail or {})
                prior = detail.pop('_weekly_evidence', None)
                if detail and detail.get('published_at'):
                    value = detail['published_at']
                    saved_day = date_parts(value, ZONE)[1]
                    if saved_day is not None:
                        saved_days[_key(row)] = saved_day
                        row['published_at'] = value
                        row['raw_payload']['published_origin'] = detail.get('published_origin', 'WA detail')
                _weekly_evidence(row, bounds, prior)
                if detail and 'unspsc' in detail:
                    row['raw_payload']['detail'] = detail
                    if checked:
                        row['raw_payload']['detail_checked_at'] = checked.isoformat()
                if not checked or checked <= cutoff:
                    pending.append((checked or datetime.min, row))
            window = _release_window(listing) if direct else None
            searched = bool(window and any(_needs_release_date(cfg, row) for row in result.records))
            if searched and not _release_dates(client, cfg, self.accept, result, window, listing):
                pending.clear()
            # Keep verified data for any notice whose refresh is deferred or refused.
            details, details_available = _read_details(
                client, cfg, self.accept, listing, pending, result, saved=cache)
            for row, detail in details:
                # A conflicting refreshed detail must not silently move an existing
                # release day or change its retention cutoff.
                previous = saved_days.get(_key(row))
                if (not previous and row['raw_payload'].get('published_origin')
                        == 'WA overlapping weekly release filters' and detail.get('published_at')
                        and date_parts(detail['published_at'], ZONE)[1] != date_parts(row['published_at'], ZONE)[1]):
                    # Do not make a retention decision on conflicting evidence.
                    row.pop('published_at', None)
                    row['raw_payload'].pop('published_origin', None)
                    row['raw_payload'].pop('wa_release_evidence', None)
                    detail['published_at'] = None
                    result.warnings.append(f"WA conflicting release evidence for {row['external_id']}.")
                if (previous and detail.get('published_at')
                        and date_parts(detail['published_at'], ZONE)[1] != previous):
                    result.warnings.append(
                        f"WA detail conflicts with saved release date for {row['external_id']}. Kept saved date."
                    )
                    detail['published_at'] = None
                row['raw_payload'].update(detail=detail, detail_checked_at=datetime.now(
                    timezone.utc).replace(tzinfo=None).isoformat())

            incomplete = _merge_details(result.records)
            # An electrical category can be visible only in the detail table.
            if (window and not searched and details_available
                    and any(_needs_release_date(cfg, row) for row in result.records)):
                _release_dates(client, cfg, self.accept, result, window, listing)

        if incomplete:
            result.warnings.append(f'{incomplete} WA notices have listing data only. Details pending.')
        missing = 0
        for row in result.records:
            if row.get('published_at'):
                row['raw_payload']['published_at'] = row['published_at']
            elif _needs_release_date(cfg, row):
                missing += 1
        if missing:
            result.warnings.append(f'{missing} WA candidates have no verified release date.')
        if capture:
            # Never save HTML, session URLs or cookies in probe output.
            import json
            capture(1, json.dumps(result.records, ensure_ascii=False).encode())
        return result


def saved_details(db, ids):
    """Reuse public WA details on brief failures, with no dedicated WA table."""
    from sqlalchemy import select
    from app.models import FetchRun, SourceState, Tender
    found = _SavedDetails()
    with db.transaction() as session:
        summary = session.scalar(select(FetchRun.result).join(
            SourceState, SourceState.last_success_run_id == FetchRun.id).where(
                SourceState.id == 'wa_tenders', FetchRun.source_id == 'wa_tenders',
                FetchRun.status == 'succeeded'))
        found.resume_after = _resume_id(summary)
        for offset in range(0, len(ids), 250):
            rows = session.execute(select(Tender.external_id, Tender.raw_payload, Tender.published_at).where(
                Tender.source_id == 'wa_tenders',
                Tender.external_id.in_(ids[offset:offset+250])))
            for external, payload, published in rows:
                fields = (payload or {}).get('fields', {})
                if not isinstance(fields, dict):
                    continue
                detail = dict(fields['detail']) if isinstance(fields.get('detail'), dict) else {}
                value = fields.get('published_at') or detail.get('published_at') or iso(published)
                if value:
                    detail['published_at'] = value
                    detail['published_origin'] = fields.get('published_origin', 'WA detail')
                evidence = fields.get('wa_release_evidence')
                if isinstance(evidence, dict):
                    # Private cache key is removed before merging public details.
                    detail['_weekly_evidence'] = evidence
                if not detail:
                    continue
                try:
                    checked = datetime.fromisoformat(fields.get('detail_checked_at', ''))
                    if checked.tzinfo is not None:
                        checked = checked.astimezone(timezone.utc).replace(tzinfo=None)
                except (ValueError, TypeError):
                    checked = None
                found[external] = checked if 'unspsc' in detail else None, detail
    return found


class _RepairError(ValueError):
    """An operator-safe validation error."""


def _verified_dates(db, specs, *, apply=False):
    """Repair missing WA dates from independently verified daily results.

    This is a separate operator action. Never run it from the collector.
    Each row is bound to the WA portal ID, reference and closing date.
    """
    from sqlalchemy import select
    from app.models import SourceState, Tender, now
    from app.normalization import digest
    from app.services.ingest import record_revision, snapshot

    zone = ZoneInfo(ZONE)
    today = now().replace(tzinfo=timezone.utc).astimezone(zone).date()
    requested = {}
    for external, ref, release, deadline in specs:
        day, end = date.fromisoformat(release), date.fromisoformat(deadline)
        if (not re.fullmatch(r'[0-9]{1,32}', external) or external in requested
                or not ref.strip() or day > today or day > end):
            raise _RepairError('Invalid or duplicated WA date input.')
        requested[external] = (ref, day, end)
    if not requested:
        raise _RepairError('No WA notices specified.')

    report = []
    with db.transaction() as session:
        source = session.get(SourceState, 'wa_tenders', with_for_update=apply)
        if source is None or source.active_run_id is not None:
            raise _RepairError('WA is unregistered or has an active collection.')
        query = select(Tender).where(
            Tender.source_id == 'wa_tenders', Tender.external_id.in_(list(requested))
        ).order_by(Tender.id)
        rows = list(session.scalars(query.with_for_update() if apply else query))
        if len(rows) != len(requested) or {r.external_id for r in rows} != set(requested):
            raise _RepairError('Expected one existing WA row per requested ID.')
        for row in rows:
            ref, day, end = requested[row.external_id]
            if (row.reference_no != ref or row.closing_date != end
                    or detail_id(row.tender_url) != row.external_id):
                raise _RepairError(f'WA notice {row.external_id} no longer matches the evidence.')
            if row.published_at is not None:
                local = row.published_at.replace(tzinfo=timezone.utc).astimezone(zone)
                if local.date() != day:
                    raise _RepairError(f'WA notice {row.external_id} already has a different date.')
                report.append((ref, day, 'already correct'))
                continue
            payload = dict(row.raw_payload or {})
            fields = dict(payload.get('fields') or {})
            for cached in (fields.get('published_at'), (fields.get('detail') or {}).get('published_at')):
                if cached and date_parts(cached, ZONE)[1] != day:
                    raise _RepairError(f'Conflicting cached date for {ref}.')
            report.append((ref, day, 'updated' if apply else 'would update'))
            if not apply:
                continue
            before = snapshot(row)
            row.published_at = datetime.combine(day, time.min, zone).astimezone(
                timezone.utc).replace(tzinfo=None)
            fields.update(published_at=day.isoformat(), published_origin='Verified WA daily search',
                          release_search_url=_day_url(day))
            metadata = dict(payload.get('normalization') or {})
            metadata.update(published_precision='date', timezone=ZONE)
            row.raw_payload = dict(payload, fields=fields, normalization=metadata)
            row.updated_at = now()
            # Same normalized fields as the collector, excluding database bookkeeping.
            excluded = {'id', 'source_id', 'raw_payload', 'content_hash', 'first_seen_at',
                        'last_seen_at', 'last_seen_run_id', 'updated_at'}
            row.content_hash = digest({c.name: getattr(row, c.name) for c in Tender.__table__.columns
                                       if c.name not in excluded})
            record_revision(session, row, before, kind='wa_release_backfill')
    return report


def _check_details(cfg):
    """No cached rows, saved dates, POST requests, writes or job changes."""
    print('WA details | live public GET | no database or cached details', flush=True)
    print(f'Minimum interval {max(DETAIL_INTERVAL, cfg.delay_ms / 1000):g}s | '
          f'fetch budget {cfg.fetch_budget}s', flush=True)
    accept = WAHTMLAdapter.accept
    with FeedClient(cfg, cfg.sources['wa_tenders']) as client:
        response = _weekly_page(client, accept)
        if response.url.split('?', 1)[0] != SEARCH_BASE:
            raise FetchError('WA redirected away from the tender search')
        listing = BeautifulSoup(response.body, 'html.parser')
        rows = _listing_rows(listing)
        if not rows or len(rows) > cfg.max_records:
            raise FetchError('Empty or oversized WA listing. No detail check performed.')
        result = FeedResult(records=rows, pages=1)
        pending = [(datetime.min, row) for row in rows]
        print(f'Weekly listing | {len(rows)} notices', flush=True)
        details, _ = _read_details(client, cfg, accept, listing, pending, result)
        for row, detail in details:
            row['raw_payload']['detail'] = detail
    missing = _merge_details(rows)
    for row in rows:
        if _in_scope(cfg, row) or 'detail' not in row['raw_payload']:
            status = 'matched' if 'detail' in row['raw_payload'] else 'pending'
            print(f"{row['external_id']} | {row['reference_no']} | {status}")
    for warning in result.warnings:
        print('WARNING |', warning)
    relevant = [r for r in rows if _in_scope(cfg, r)]
    print(f'In scope after parsing: {len(relevant)} | '
          f'matched: {sum("detail" in r["raw_payload"] for r in relevant)}')
    print('INCOMPLETE' if missing else 'PASS',
          f'| {len(rows) - missing}/{len(rows)} live WA detail pages matched')
    return int(bool(missing))


def _check_saved(db):
    """Read committed rows for the latest successful job, separate from live coverage."""
    from sqlalchemy import select
    from app.models import FetchRun, SourceState, Tender

    print('WA | read only | configured database | no portal requests')
    with db.transaction() as session:
        state = session.get(SourceState, 'wa_tenders')
        if not state or not state.last_success_run_id:
            print('No successful WA job recorded.')
            return 1
        run = session.get(FetchRun, state.last_success_run_id)
        if not run or run.source_id != 'wa_tenders' or run.status != 'succeeded':
            print('Successful WA job history unavailable.')
            return 1
        summary = run.result or {}
        print(f'Last successful WA job #{run.id} | finished {iso(run.finished_at)}')
        if state.active_run_id:
            print(f'Job #{state.active_run_id} still running. Showing previous commit.')
        if state.last_error:
            print('WARNING | A more recent attempt failed. Check job history.')
        print(' | '.join(f'{k}={summary.get(k, "-")}' for k in
                         ('received', 'selected', 'new', 'updated', 'unchanged')))
        for warning in summary.get('warnings', []):
            if str(warning).startswith('WA ') or re.match(r'^\d+ WA ', str(warning)):
                print('WARNING |', warning)

        rows = session.execute(select(Tender.external_id, Tender.reference_no,
            Tender.published_at, Tender.closing_date, Tender.raw_payload).where(
                Tender.source_id == 'wa_tenders', Tender.last_seen_run_id == run.id
            ).order_by(Tender.external_id)).all()
        fresh = cached = 0
        for external, ref, opened, closing, payload in rows:
            fields = (payload or {}).get('fields') or {}
            detail = fields.get('detail') or {}
            status = 'listing only'
            if isinstance(detail, dict) and 'unspsc' in detail:
                try:
                    stamp = datetime.fromisoformat(fields.get('detail_checked_at', ''))
                    if stamp.tzinfo:
                        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
                except (TypeError, ValueError):
                    stamp = None
                if stamp and run.finished_at and run.started_at <= stamp < run.finished_at + timedelta(seconds=1):
                    fresh += 1
                    status = 'refreshed'
                else:
                    cached += 1
                    status = 'saved earlier or time unknown'
            day = opened.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(ZONE)).date() if opened else '-'
            print(f'{external} | {ref} | opening {day} | closing {closing or "-"} | {status}')
        expected = sum(summary.get(k, 0) for k in ('new', 'updated', 'unchanged'))
        print(f'Job rows {len(rows)}/{expected} | refreshed {fresh} | cached {cached} | '
              f'listing only {len(rows) - fresh - cached}')
        return int(len(rows) != expected or fresh + cached != len(rows))


def _check_weekly(cfg, db):
    """Check one public listing and read stored dates. No form, detail or write."""
    print(f'WA weekly preview | configured mode={_mode()} | read only', flush=True)
    with FeedClient(cfg, cfg.sources['wa_tenders']) as client:
        response = _weekly_page(client, WAHTMLAdapter.accept)
    if response.url.split('?', 1)[0] != SEARCH_BASE:
        raise FetchError('WA redirected away from the tender search')
    listing = BeautifulSoup(response.body, 'html.parser')
    bounds = _weekly_window(listing)
    if not bounds:
        raise FetchError('WA weekly release filter missing or stale')
    rows = _listing_rows(listing)
    if len(rows) > cfg.max_records:
        raise FetchError('WA record limit exceeded')
    print(f'GET 200 | {bounds[0]} through {bounds[1]} Perth | notices={len(rows)}')
    cache = saved_details(db, [r['external_id'] for r in rows])
    saved = resolved = pending = 0
    for row in rows:
        _, detail = cache.get(row['external_id'], (None, None))
        detail = dict(detail or {})
        prior = detail.pop('_weekly_evidence', None)
        if 'unspsc' in detail:
            row['raw_payload']['detail'] = detail
            _merge_details([row])
        if not _in_scope(cfg, row):
            continue
        day = date_parts(detail.get('published_at'), ZONE)[1]
        if day is not None:
            saved += 1
            print(row['reference_no'], '| saved', day)
            continue
        _weekly_evidence(row, bounds, prior)
        if row.get('published_at'):
            resolved += 1
            print(row['reference_no'], '| new overlap', row['published_at'])
        else:
            pending += 1
            print(row['reference_no'], '| pending')
    print(f'Listing scope | saved={saved} newly_resolved={resolved} pending={pending}')
    print('Preview only. No dates or observations saved.')
    if not rows:
        print('No current listings to check.')
        return 1
    return int(bool(pending))


def _check_release(cfg):
    """Exercise the live release search even if all saved rows already have dates."""
    print('WA release check | read only | no database, cached dates or detail pages', flush=True)
    source = cfg.sources['wa_tenders']
    accept = WAHTMLAdapter.accept
    with FeedClient(cfg, source) as client:
        response = _weekly_page(client, accept)
        if response.url.split('?', 1)[0] != SEARCH_BASE:
            raise FetchError('WA redirected away from the tender search')
        listing = BeautifulSoup(response.body, 'html.parser')
        window = _release_window(listing)
        if not window:
            raise FetchError('WA did not provide a valid weekly release window')
        result = FeedResult(records=_listing_rows(listing), pages=1)
        if not result.records:
            print('No WA listings available to verify.')
            return 1
        if len(result.records) > cfg.max_records:
            raise FetchError('WA record limit exceeded')
        method = 'POST' if _form_target(listing) else 'GET'
        print(f'WA {method} | {window[0]} through {window[1]} Perth', flush=True)
        _release_dates(client, cfg, accept, result, window, listing)
    dated = 0
    for row in result.records:
        value = row.get('published_at')
        dated += int(bool(value))
        if not value or _in_scope(cfg, row):
            print(row['reference_no'], '|', value or 'unverified')
    for warning in result.warnings:
        print('WARNING |', warning)
    passed = dated == len(result.records) and not result.warnings
    print('PASS' if passed else 'INCOMPLETE', f'| {dated}/{len(result.records)} WA release dates verified')
    return 0 if passed else 1


def _main():
    import argparse
    from app.config import settings
    from app.db import Database
    from app.errors import safe_error

    parser = argparse.ArgumentParser(description='Check WA details and release dates or repair verified dates')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-details', action='store_true',
                      help='Check live WA public detail pages, without MySQL or date searches')
    mode.add_argument('--check-saved', action='store_true',
                      help='Read last committed WA rows and distinguish cached details')
    mode.add_argument('--check-weekly', action='store_true',
                      help='Read current WA window and stored release evidence without writing')
    mode.add_argument('--check-release', action='store_true',
                      help='Live WA opening-date test without database access')
    mode.add_argument('--verified', action='append', nargs=4,
                        metavar=('WA_ID', 'REFERENCE', 'RELEASE', 'CLOSING'))
    parser.add_argument('--apply', action='store_true', help='Commit all checked dates in one transaction')
    args = parser.parse_args()
    if args.apply and not args.verified:
        parser.error('--apply requires --verified')
    db = None
    try:
        cfg = settings()
        if args.check_details:
            return _check_details(cfg)
        if args.check_release:
            return _check_release(cfg)
        if args.check_saved:
            db = Database(cfg)
            return _check_saved(db)
        if args.check_weekly:
            db = Database(cfg)
            return _check_weekly(cfg, db)
        if cfg.database_url.get_backend_name() != 'mysql':
            raise _RepairError('Expected the configured MySQL database.')
        db = Database(cfg)
        report = _verified_dates(db, args.verified, apply=args.apply)
        print('Committed' if args.apply else 'Preview only')
        for ref, day, status in report:
            print(f'{ref} | {day} Perth | {status}')
        if args.apply:
            # Re-read committed values through a new session, not the write session.
            from sqlalchemy import select
            from app.models import Tender
            with db.transaction() as session:
                rows = session.execute(select(Tender.external_id, Tender.reference_no, Tender.published_at)
                    .where(Tender.source_id == 'wa_tenders',
                           Tender.external_id.in_([x[0] for x in args.verified]))).all()
            confirmed = {(key, ref, stamp.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(ZONE)).date())
                         for key, ref, stamp in rows if stamp}
            if confirmed != {(key, ref, date.fromisoformat(day)) for key, ref, day, _ in args.verified}:
                print('Committed, but database verification failed. Check WA records.')
                return 1
            print(f'Verified {len(confirmed)} WA release dates in MySQL.')
        return 0
    except _RepairError as exc:
        print('WA date check stopped:', exc)
        return 1
    except ValueError:
        print('WA date check stopped: invalid settings or dates. Use YYYY-MM-DD.')
        return 1
    except Exception as exc:
        print('WA check stopped:', safe_error(exc))
        return 1
    finally:
        if db is not None:
            db.engine.dispose()


if __name__ == '__main__':
    raise SystemExit(_main())
