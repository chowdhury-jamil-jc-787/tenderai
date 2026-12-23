"""Scheduled portal listings. Never mark a login, block or partial result as empty."""
from datetime import datetime, timezone
import json
import os
import re
import time
from urllib.parse import urlsplit, urljoin, parse_qs

import httpx
from bs4 import BeautifulSoup
from app.adapters.base import Adapter, FeedResult
from app.errors import FetchError
from app.http import FeedClient
from app.normalization import date_parts, plain_text

SA = 'https://www.tenders.sa.gov.au'
TL = 'https://portal.tenderlink.com/tamworth/alltenders/'
SL = 'https://public.sl360.au'
PORTALS = {
    'sa_tenders': ('sa_html', SA+'/tender/search?preset=open', 'Australia/Adelaide'),
    'sl360': ('sl360_public', SL+'/request/all', 'Australia/Sydney'),
    'tenderlink_tamworth': ('tamworth_html', TL, 'Australia/Sydney'),
}


def _text(node):
    return ' '.join(node.stripped_strings) if node else ''


def _delay(client):
    wait = client.cfg.delay_ms/1000
    if wait >= client.remaining():
        raise FetchError('Portal request budget exhausted')
    time.sleep(wait)


_TL_COUNT = re.compile(r'\bfollowing\s+([\d,]+)\s+tender notices?\s+(?:are|is)\s+current\b',re.I)
_TL_EMPTY = re.compile(
    r'currently,? there are no open tenders for Tamworth Regional Council|'
    r'All Current Tenders.*?\b(?:no current tenders|no (?:current )?tender notices (?:are )?current|no tenders currently)',re.I)
_TL_REF = re.compile(r'\b(TAMW-\d+)\b',re.I)
_TL_DEADLINE = re.compile(
    r'(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM))\s*(AET|AEST|AEDT)\b',re.I)
_TL_BLOCK = re.compile(r'captcha|verify (?:that )?you are human|access denied|request unsuccessful|just a moment',re.I)


def wait_tamworth(browser):
    """Wait for the last announced row as well as the heading, without reloading."""
    end=time.monotonic()+browser.timeout()/1000
    while True:
        if browser.refused:
            raise browser.refused
        text=browser.page.evaluate("() => document.body ? document.body.innerText : ''")
        if len(text)>browser.cfg.max_bytes:
            raise FetchError('Tamworth listing exceeds byte limit')
        text=' '.join(text.split())
        if _TL_BLOCK.search(text):
            raise FetchError('Tamworth requires browser verification.',86400)
        count=_TL_COUNT.search(text)
        if count:
            expected=int(count[1].replace(',',''))
            if expected>browser.cfg.max_records:
                raise FetchError('Tamworth listing exceeds record limit')
            if len(_TL_REF.findall(text))>=expected and len(_TL_DEADLINE.findall(text))>=expected:
                return
        elif _TL_EMPTY.search(text):
            return
        if time.monotonic()>=end:
            raise FetchError('Incomplete Tamworth notice count' if count else
                             'Tamworth listing unavailable or requires verification.',86400)
        browser.page.wait_for_timeout(200)


class Tamworth(Adapter):
    accept = 'text/html'

    def parse(self, body, base):
        if base.rstrip('/') != TL.rstrip('/'):
            raise FetchError('TenderLink redirected outside its public Tamworth listing', 86400)
        soup=BeautifulSoup(body,'html.parser')
        text=' '.join(_text(soup).split())
        if _TL_BLOCK.search(text):
            raise FetchError('Tamworth requires browser verification.',86400)
        count=_TL_COUNT.search(text)
        if not count:
            if _TL_EMPTY.search(text) and not _TL_REF.search(text):
                return [], None
            if soup.select_one('[src*="_Incapsula_Resource"]'):
                raise FetchError('Tamworth requires browser verification.',86400)
            raise FetchError('TenderLink public listing unavailable or changed. Check portal access.',86400)
        expected=int(count[1].replace(',',''))
        # Use table boundaries when present so column headings and footer
        # dates cannot become part of a notice. Text-only listings still work.
        rows=[' '.join(_text(tr).split()) for tr in soup.select('tr') if not tr.find('tr')]
        entries=[r for r in rows if _TL_REF.search(r)]
        if (len(entries)==expected and len(_TL_REF.findall(text))==expected and
                all(_TL_DEADLINE.search(r) for r in entries)):
            text=' '.join(entries)
        parts=_TL_REF.split(text)
        records={}
        for ref, detail in zip(parts[1::2], parts[2::2]):
            ref=ref.upper()
            match=_TL_DEADLINE.search(detail)
            if not match or not detail[:match.start()].strip():
                raise FetchError('Incomplete Tamworth notice')
            closing=match[1]+('' if match[2].upper()=='AET' else ' '+match[2].upper())
            if date_parts(closing, 'Australia/Sydney')[0] is None or ref in records:
                raise FetchError('Invalid Tamworth deadline or duplicate reference')
            records[ref]=dict(external_id=ref,reference_no=ref,
                title=detail[:match.start()].strip(),closing_at=closing,status='open',
                tender_url=TL,organisation='Tamworth Regional Council')
        if len(records)!=expected:
            raise FetchError('Incomplete Tamworth notice count')
        return list(records.values()), None


def _sa_login(client, doc):
    """One normal supplier sign-in, only when configured by the operator."""
    username = (os.getenv('SA_TENDERS_USERNAME') or '').strip()
    password = os.getenv('SA_TENDERS_PASSWORD')
    if not username or not password:
        raise FetchError('SA requires supplier access. Set SA_TENDERS_USERNAME and SA_TENDERS_PASSWORD in the private server environment or use an approved export.', 86400)
    form = doc.select_one('form#supplierLoginForm[action="/login"][method="post" i]')
    token = form.select_one('input[name="_csrf"]') if form else None
    if (not token or not token.get('value') or not form.select_one('input[name="password"]')
            or not form.select_one('input[name="username"]')
            or {x.get('value') for x in form.select('input[name="tenantCode"]')}!={'sa'}
            or not form.select_one('input[name="businessType"][value="SUPPLIER"]')):
        raise FetchError('SA sign-in form changed. Check supplier access.', 86400)
    if hasattr(client, 'supplier_login'):
        _delay(client)
        return client.supplier_login(dict(businessType='SUPPLIER',tenantCode='sa',
            username=username,password=password,_csrf=token['value']))
    target = client.validate(SA+'/login')
    _delay(client)
    try:
        with client.client.stream('POST',target, data=dict(businessType='SUPPLIER',tenantCode='sa',
                username=username,password=password,_csrf=token['value']),
                headers={'Origin':SA,'Referer':SA+'/login'},
                timeout=min(client.cfg.http_timeout,client.remaining()),follow_redirects=False) as r:
            if r.status_code not in (302,303) or not r.headers.get('location'):
                raise FetchError('SA supplier sign-in needs attention. Check account or MFA.', 86400)
            redirect = urlsplit(urljoin(SA, r.headers['location']))
            if redirect.scheme!='https' or redirect.netloc!='www.tenders.sa.gov.au' or 'login' in redirect.path.lower():
                raise FetchError('SA sign-in incomplete. Check supplier account or MFA.',86400)
    except httpx.HTTPError:
        raise FetchError('SA supplier session could not be established.',86400) from None
    client.last_request = time.monotonic()


def sa_page(body, url):
    path = urlsplit(url)
    if path.scheme!='https' or path.netloc!='www.tenders.sa.gov.au' or path.path.rstrip('/')!='/tender/search':
        raise FetchError('SA supplier access or additional verification required.', 86400)
    doc = BeautifulSoup(body, 'html.parser')
    text = ' '.join(_text(doc).split())
    count = re.search(r'\bRecords\s*:\s*([\d,]+)',text,re.I)
    rows = []
    for row in doc.select('[id^="tenderRow"][data-tender-code]'):
        a = row.select_one('a.tenderRowTitle[href]')
        link = urlsplit(urljoin(SA,a['href'])) if a else None
        ids = parse_qs(link.query).get('id',[]) if link else []
        if (not link or link.netloc!='www.tenders.sa.gov.au' or link.path!='/tender/view'
                or len(ids)!=1 or not ids[0].isdigit() or not _text(a)):
            raise FetchError('Invalid SA listing identity')
        state = _text(row.select_one('.tender-row-state')).casefold()
        if state!='open':
            raise FetchError('SA current search returned a non-open listing')
        reference = row['data-tender-code'].strip()
        close = _text(row.select_one('.closing_date'))
        if not reference or (close and not date_parts(close,'Australia/Adelaide')[1]):
            raise FetchError('Invalid SA reference or closing date')
        items = [_text(x) for x in row.select('.line-item-detail')]
        buyer = next((v.partition(':')[2].strip() for v in items if v.lower().startswith('issued by:')),None)
        rows.append(dict(external_id=reference, reference_no=reference, title=_text(a),
            organisation=buyer, categories=[v for v in items if v.lower().startswith('unspsc')],
            closing_at=close or None, published_at=_text(row.select_one('.opening_date')) or None,
            tender_url=SA+'/tender/view?id='+ids[0],status='open'))
    if not count or (not rows and int(count[1].replace(',',''))):
        raise FetchError('SA current tenders not recognised. Verify supplier access and listing format.',86400)
    following = set()
    for a in doc.select('a[href]'):
        if 'next' in a.get('rel',[]) or 'next' in (_text(a)+' '+a.get('title','')+' '+a.get('aria-label','')).lower():
            dest = urljoin(url,a['href'])
            u = urlsplit(dest)
            if u.scheme=='https' and u.netloc=='www.tenders.sa.gov.au' and u.path=='/tender/search':
                following.add(dest)
    if len(following)>1:
        raise FetchError('Ambiguous SA pagination')
    return rows,int(count[1].replace(',','')),next(iter(following),None)


class SouthAustralia(Adapter):
    def collect(self,cfg,client_factory=FeedClient,capture=None,validators=None):
        # Do not capture private portal pages or session information.
        result = FeedResult()
        url = self.source.url
        seen, refs, total = set(), set(), None
        with client_factory(cfg,self.source) as client:
            while url:
                if url in seen or len(seen)>=cfg.max_pages:
                    raise FetchError('Incomplete SA pagination')
                seen.add(url)
                response = client.get(url,'text/html')
                page = urlsplit(response.url)
                if (len(seen)==1 and page.scheme=='https' and page.netloc=='www.tenders.sa.gov.au'
                        and (page.path.rstrip('/')=='/login' or
                             (b'supplierLoginForm' in response.body and b'data-tender-code' not in response.body
                              and b'Records:' not in response.body))):
                    _sa_login(client,BeautifulSoup(response.body,'html.parser'))
                    response = client.get(url,'text/html')
                rows,count,url = sa_page(response.body,response.url)
                if count>cfg.max_records or (total is not None and total!=count):
                    raise FetchError('SA result size changed or too large')
                total = count
                for row in rows:
                    if row['external_id'] in refs:
                        raise FetchError('Duplicate SA reference')
                    refs.add(row['external_id'])
                    result.records.append(row)
                result.pages+=1
                if len(refs)==total:
                    break
        if len(refs)!=total:
            raise FetchError('Incomplete SA results. No partial save.')
        return result


def sl_page(payload, at, offset, previous=None):
    """Only public production requests. The portal displays local times, use UTC fields."""
    rows = payload.get('value') if isinstance(payload,dict) else None
    total = payload.get('odata.count') if isinstance(payload,dict) else None
    if (not isinstance(rows,list) or type(total)!=int or total<offset+len(rows)
            or (not rows and offset<total)):
        raise FetchError('Incomplete SL360 listing')
    result = []
    past = False
    for row in rows:
        if not isinstance(row,dict) or type(row.get('JobID'))!=int:
            raise FetchError('Invalid SL360 notice')
        if row.get('IsPublic') is not True or row.get('IsSandpit') is not False:
            raise FetchError('SL360 response outside public production listings')
        close = row.get('UtcClosingDate')
        opened = row.get('UtcReleaseDate')
        instant,_,_,precision = date_parts(close,'UTC')
        if not instant or precision!='datetime' or (previous and instant>previous):
            raise FetchError('Invalid SL360 order or deadline')
        previous = instant
        if instant<=at:
            past=True
            continue
        if opened:
            released,_,_,precision=date_parts(opened,'UTC')
            if not released or precision!='datetime':
                raise FetchError('Invalid SL360 release date')
            if released>at:
                continue
        key=str(row['JobID'])
        result.append(dict(external_id=key,reference_no=key,title=plain_text(row.get('JobName')),
            description=plain_text(row.get('JobDetails'),multiline=True)[:32000],
            organisation=plain_text(row.get('AccountName')),published_at=opened,
            closing_at=close,status='open',tender_url=SL+'/request/'+key))
    return result, total, offset+len(rows), previous, past or offset+len(rows)==total


class SL360(Adapter):
    """Read the normal public page in a fresh browser session with no account."""
    def collect(self,cfg,client_factory=FeedClient,capture=None,validators=None):
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError:
            raise FetchError('SL360 requires the Playwright runtime.',86400) from None
        end=time.monotonic()+cfg.fetch_budget
        def timeout():
            budget=end-time.monotonic()
            if budget<=0:
                raise FetchError('SL360 time budget exceeded')
            return min(90000,int(budget*1000)+1)
        def listing(response):
            url=urlsplit(response.url)
            return (url.scheme=='https' and url.netloc=='public.sl360.au' and url.path=='/api/job'
                    and response.request.method=='GET')
        def allow(route):
            request=route.request
            if (request.url.startswith(SL+'/') and request.method=='GET'
                    and request.resource_type not in ('image','media','font')):
                route.continue_()
            else:
                route.abort()
        try:
            with sync_playwright() as p:
                env={k:v for k,v in os.environ.items() if k in
                     ('PATH','HOME','LANG','TMPDIR','LD_LIBRARY_PATH','SYSTEMROOT','TEMP','TMP')}
                b=p.chromium.launch(headless=True,chromium_sandbox=True,env=env,timeout=timeout())
                try:
                    page=b.new_page(accept_downloads=False,service_workers='block')
                    page.route('**/*',allow)
                    result=FeedResult()
                    at=datetime.now(timezone.utc).replace(tzinfo=None)
                    offset,previous,total=0,None,None
                    ids=set()
                    for _ in range(cfg.max_pages):
                        with page.expect_response(listing,timeout=timeout()) as event:
                            if not offset:
                                page.goto(SL+'/request/all',wait_until='domcontentloaded',timeout=timeout())
                            else:
                                page.wait_for_timeout(cfg.delay_ms)
                                page.locator('.Job.spa-listItemView').last.scroll_into_view_if_needed(timeout=timeout())
                        resp=event.value
                        query=parse_qs(urlsplit(resp.url).query)
                        if (resp.status!=200 or query.get('$skip')!=[str(offset)]
                                or query.get('$orderby')!=['UtcClosingDate desc']
                                or query.get('spa-query')!=['All']):
                            raise FetchError('SL360 listing inaccessible or order changed.',86400)
                        raw=resp.body()
                        if len(raw)>cfg.max_bytes:
                            raise FetchError('SL360 response too large')
                        rows,count,offset,previous,done=sl_page(json.loads(raw),at,offset,previous)
                        if total is not None and total!=count:
                            raise FetchError('SL360 listing changed during pagination')
                        total=count
                        result.pages+=1
                        for row in rows:
                            if row['external_id'] in ids or len(ids)>=cfg.max_records:
                                raise FetchError('Repeated SL360 request or record limit reached')
                            ids.add(row['external_id'])
                            result.records.append(row)
                        if done:
                            return result
                    raise FetchError('SL360 page limit exceeded')
                finally:
                    b.close()
        except (Error,ValueError, OSError):
            raise FetchError('SL360 public page unavailable. Check Playwright Chromium installation, sandbox support and portal availability.',86400) from None
