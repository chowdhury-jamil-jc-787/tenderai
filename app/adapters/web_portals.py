"""One reader per scheduled job. Never retry a refusal through a different reader."""
from dataclasses import replace
import os
import re
import time
from urllib.parse import urlsplit, urljoin

from app.adapters.base import FeedResult
from app.adapters.portal_notices import SA, TL
from app.config import https_host, WA_HOST
from app.errors import FetchError
from app.http import FeedClient, Response, retry_after

SOURCES = {'wa_tenders': ('WA', WA_HOST), 'sa_tenders': ('SA', urlsplit(SA).netloc),
           'tenderlink_tamworth': ('TAMWORTH', urlsplit(TL).netloc)}


def feed_url(sid):
    return os.getenv(SOURCES[sid][0] + '_APPROVED_FEED_URL', '').strip()


def reader(sid):
    if sid not in SOURCES:
        return None
    if feed_url(sid):
        return 'approved_https_csv'
    return 'portal_browser' if os.getenv(SOURCES[sid][0] + '_PORTAL_READER', 'browser').strip().lower() == 'browser' else 'portal_http'


def collect(adapter, cfg, capture=None):
    source = adapter.source
    mode = reader(source.id)
    if mode == 'portal_http':
        if os.getenv(SOURCES[source.id][0] + '_PORTAL_READER', '').strip().lower() != 'http':
            raise FetchError('Invalid portal reader. Choose browser or http.')
        return adapter.collect(cfg, capture=capture)
    if mode == 'approved_https_csv':
        # Only an explicitly configured provider export, never a link from a notice.
        url = feed_url(source.id)
        try:
            host = https_host(url)
            if not host or any(c in url for c in ('?', '#', '\\')) or not urlsplit(url).path.strip('/'):
                raise ValueError
        except (TypeError, ValueError):
            raise FetchError('Configure a permanent HTTPS feed without credentials or query strings.') from None
        with FeedClient(cfg, replace(source, url=url, allowed_hosts=(host,))) as client:
            response = client.get(url, 'text/csv')
        from app.services.notice_import import current_listings
        groups = current_listings(cfg, response.body)
        if set(groups) != {source.id}:
            raise FetchError('Approved feed does not match this website.')
        rows = groups[source.id]
        if source.id != 'wa_tenders' and any(r['external_id'] != r['reference_no'] for r in rows):
            raise FetchError('Export ID must match the official portal reference.')
        return FeedResult(pages=1, records=rows)
    # Raw session pages, login forms and browsing data never enter captures.
    if source.id == 'wa_tenders':
        adapter.weekly_only = True
    return adapter.collect(cfg, client_factory=PortalBrowser)


class PortalBrowser:
    def __init__(self, cfg, source):
        self.cfg = cfg
        self.host = SOURCES[source.id][1]
        self.sid = source.id
        self.end = time.monotonic() + cfg.fetch_budget
        self.last_request = None
        self.refused = None

    def remaining(self):
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise FetchError('Portal time budget exceeded')
        return remaining

    def timeout(self):
        return max(1, int(1000 * min(self.cfg.http_timeout, self.remaining())))

    def allowed(self, url):
        return url.startswith('https://' + self.host + '/') and '\\' not in url

    def allow(self, route):
        req = route.request
        if (not self.refused and self.allowed(req.url) and req.method == 'GET'
                and req.resource_type in ('document', 'script', 'stylesheet', 'xhr', 'fetch')
                and (req.resource_type != 'document' or req.frame == self.page.main_frame)):
            route.continue_()
        else:
            route.abort()

    def observe(self, response):
        if response.request.resource_type in ('document','xhr','fetch') and (
                response.status in (401,403,429) or response.headers.get('cf-mitigated') == 'challenge'):
            self.refused = FetchError(f'HTTP {response.status} portal access or verification required',
                                      max(86400, retry_after(response.headers.get('retry-after')) or 0))

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError:
            raise FetchError('Install the Playwright Chromium runtime.', 86400) from None
        self.error = Error
        self.runtime = None
        try:
            self.runtime = sync_playwright().start()
            env = {k:v for k,v in os.environ.items() if k in
                   ('PATH','HOME','LANG','TMPDIR','LD_LIBRARY_PATH','SYSTEMROOT','TEMP','TMP')}
            self.browser = self.runtime.chromium.launch(headless=True,chromium_sandbox=True,
                                                         env=env,timeout=self.timeout())
            self.page = self.browser.new_page(accept_downloads=False,service_workers='block',
                                              locale='en-AU')
            self.page.route('**/*',self.allow)
            self.page.on('response',self.observe)
            return self
        except Exception:
            if self.runtime:
                self.runtime.stop()
            raise FetchError('Could not start sandboxed Chromium for the portal.',86400) from None

    def __exit__(self,*args):
        try:
            self.browser.close()
        finally:
            self.runtime.stop()

    def validate(self,url):
        if not self.allowed(url):
            raise FetchError('URL outside portal origin')
        return url

    def wa_release(self,url,fields,headers):
        from app.adapters.wa_html import SEARCH_BASE
        if self.sid!='wa_tenders' or url.split('?',1)[0]!=SEARCH_BASE or self.refused:
            raise FetchError('Unexpected WA release search')
        try:
            response=self.page.request.post(url,form=fields,headers=headers,max_redirects=0,timeout=self.timeout())
            try:
                if response.status!=200:
                    raise FetchError(f'WA release form HTTP {response.status}',
                                     retry_after(response.headers.get('retry-after')))
                if response.headers.get('content-type','').split(';')[0].strip().lower() not in ('text/html','application/xhtml+xml'):
                    raise FetchError('WA release search did not return HTML')
                body=response.body()
                if len(body)>self.cfg.max_bytes:
                    raise FetchError('Response byte limit exceeded')
                self.remaining()
                return body
            finally:
                response.dispose()
        except self.error:
            raise FetchError('WA release search did not complete') from None

    def supplier_login(self, form):
        # Use the browser's cookie jar without injecting credentials into page JavaScript.
        if self.sid != 'sa_tenders' or not self.allowed(self.page.url) or self.refused:
            raise FetchError('Unexpected supplier login origin.',86400)
        try:
            response = self.page.request.post(SA+'/login', form=form, max_redirects=0,
                headers={'Origin':SA,'Referer':SA+'/login'},timeout=self.timeout())
            location = response.headers.get('location')
            response.dispose()
            target = urljoin(SA,location) if location else ''
            if (response.status not in (302,303) or not self.allowed(target)
                    or re.search('login|mfa|challenge',urlsplit(target).path,re.I)):
                raise FetchError('SA sign-in incomplete. Check supplier account or MFA.',86400)
            self.last_request = time.monotonic()
        except self.error:
            raise FetchError('SA supplier session could not be established.',86400) from None

    def _open_wa_week(self, url):
        # Navigate once through the live public menu in this browser session.
        # Never click an arbitrary URL or try another request on refusal.
        from app.adapters.wa_html import WA_HOME, SEARCH_BASE
        if (self.page.url.split('?',1)[0] != WA_HOME or
                url.split('?',1)[0] != SEARCH_BASE or self.refused):
            raise FetchError('WA weekly navigation unavailable.')
        anchors = self.page.locator('a[href*="advanced-tender-search-new-tenders"]')
        for i in range(min(anchors.count(), 12)):
            node = anchors.nth(i)
            if not node.is_visible() or node.evaluate('a => a.href') != url:
                continue
            if self.refused:
                raise self.refused
            with self.page.expect_navigation(wait_until='domcontentloaded',timeout=self.timeout()) as event:
                node.click(timeout=self.timeout())
            return event.value
        # Some narrow layouts only expose a hidden menu. Use the same
        # validated official link, only if no request was made.
        return self.page.goto(url,wait_until='domcontentloaded',timeout=self.timeout(),referer=WA_HOME)

    def get(self,url,accept,validators=None):
        if not self.allowed(url):
            raise FetchError('URL outside portal origin')
        if self.refused:
            raise self.refused
        if self.last_request:
            pause=max(0,self.cfg.delay_ms/1000-(time.monotonic()-self.last_request))
            if pause>=self.remaining():
                raise FetchError('Portal time budget exceeded')
            time.sleep(pause)
        try:
            from app.adapters.wa_html import WA_HOME, SEARCH_BASE
            origin = WA_HOME if self.sid=='wa_tenders' and url!=WA_HOME else None
            if self.sid=='wa_tenders' and url.split('?',1)[0]==SEARCH_BASE:
                r=self._open_wa_week(url)
            else:
                r=self.page.goto(url,wait_until='domcontentloaded',timeout=self.timeout(),referer=origin)
            self.last_request=time.monotonic()
            if self.refused:
                raise self.refused
            if not r or r.status!=200:
                raise FetchError(f'HTTP {r.status if r else 0} portal listing unavailable',
                                 retry_after(r.headers.get('retry-after')) if r else None)
            if r.headers.get('content-type','').split(';')[0].strip().lower() not in ('text/html','application/xhtml+xml'):
                raise FetchError('Expected portal HTML')
            length=r.headers.get('content-length','')
            if length.isdigit() and (len(length)>18 or int(length)>self.cfg.max_bytes):
                raise FetchError('Portal page exceeds byte limit')
            if not self.allowed(r.url):
                raise FetchError('Portal redirected off site.',86400)
            if self.sid=='tenderlink_tamworth':
                from app.adapters.portal_notices import wait_tamworth
                wait_tamworth(self)
            if self.sid=='sa_tenders':
                self.page.wait_for_function("""() => /Records\\s*:|access denied|captcha|verification code/i.test(document.body.innerText) || document.querySelector('form#supplierLoginForm')""",
                                            timeout=self.timeout())
            if self.refused:
                raise self.refused
            if not self.allowed(self.page.url):
                raise FetchError('Portal redirected off site.',86400)
            # WA's client-side pager can remove most of the rows from the DOM.
            if self.sid=='wa_tenders' and url!=WA_HOME:
                body = r.body()
            else:
                body = self.page.content().encode()
            if len(body)>self.cfg.max_bytes:
                raise FetchError('Portal page exceeds byte limit')
            if re.search(r'captcha|access denied|verify you are human|just a moment',self.page.title(),re.I):
                raise FetchError('Portal requires interactive verification.',86400)
            self.remaining()
            return Response(body,self.page.url)
        except self.error:
            raise self.refused or FetchError('Portal listing did not load. Check browser access or verification.',86400) from None
