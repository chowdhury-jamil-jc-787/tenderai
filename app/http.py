"""Bounded HTTPS GET requests for trusted, operator-configured feed endpoints."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import ipaddress
import logging
import socket
import time
from urllib.parse import urljoin
import httpx
from app.config import https_host
from app.errors import FetchError

log = logging.getLogger(__name__)

_AUS_HOST = "www.tenders.gov.au"
_AUS_RSS = "/public_data/rss/rss.xml"
_APP_DEFAULTS = {"TenderAPI/1.0", "TECTenderAPI/2.0"}
_AUS_AGENT = "TenderMate/1.0 (public tender feed reader)"


def _denial_reason(response, limit):
    """Return only a fixed label. Never pass portal content to logs or jobs."""
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return "verification-required"
    # A refusal must stay a 403 even if its body is absent or malformed.
    # Do not decompress or load an entire error response for diagnostics.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return "unspecified"
    try:
        if response.is_stream_consumed:
            prefix = response.content[:limit]
        else:
            prefix = next(response.iter_raw(chunk_size=limit), b"")
    except (httpx.HTTPError, httpx.StreamError):
        return "unspecified"
    text = b" ".join(prefix.lower().split())
    if b"configured to block access from your country" in text:
        return "country-restriction"
    if b"request blocked" in text:
        return "request-blocked"
    if b"access denied" in text or b"accessdenied" in text:
        return "access-denied"
    return "unspecified"


@dataclass(frozen=True)
class Response:
    body: bytes
    url: str
    status: int = 200
    etag: str | None = None
    last_modified: str | None = None


def retry_after(value):
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        try:
            d = parsedate_to_datetime(value)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return max(0, int((d-datetime.now(timezone.utc)).total_seconds())+1)
        except (ValueError, TypeError, OverflowError, AttributeError):
            return None


class FeedClient:
    def __init__(self, cfg, source, transport=None, resolver=socket.getaddrinfo):
        self.cfg, self.source, self.resolver = cfg, source, resolver
        self.deadline = time.monotonic() + cfg.fetch_budget
        self.last_request = None
        self.client = httpx.Client(transport=transport, timeout=cfg.http_timeout, follow_redirects=False,
                                   trust_env=False, headers={'User-Agent':cfg.user_agent, 'Accept-Encoding':'identity'})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def remaining(self):
        remaining = self.deadline-time.monotonic()
        if remaining <= 0:
            raise FetchError('Fetch budget exceeded')
        return remaining

    def validate(self, url):
        self.remaining()
        try:
            host = https_host(url)
            target = httpx.URL(url)
            if host not in self.source.allowed_hosts or target.host != host or target.scheme != 'https' or target.port not in (None,443) or target.username or target.password:
                raise FetchError('URL outside source HTTPS allowlist')
            ips = self.resolver(host,443,type=socket.SOCK_STREAM)
            if not ips:
                raise FetchError('DNS returned no addresses')
            for info in ips:
                ip = ipaddress.ip_address(info[4][0])
                ip = getattr(ip,'ipv4_mapped',None) or ip
                if not ip.is_global or ip.is_multicast or ip.is_reserved:
                    raise FetchError('DNS resolved to a non-public IP')
            return target.copy_with(fragment=None)
        except (ValueError, socket.gaierror, httpx.InvalidURL):
            raise FetchError('Invalid source URL or DNS resolution failed') from None

    @contextmanager
    def _stream(self, target, headers, method="GET", payload=None):
        """Preserve the direct reader's status checks and provider request IDs."""
        is_aus = self.source.id == "austender" and target.host == _AUS_HOST
        if is_aus and self.cfg.user_agent in _APP_DEFAULTS:
            # Keep any operator-supplied identity. Identify the default reader
            # consistently on the public listing and its detail pages.
            headers["User-Agent"] = _AUS_AGENT

        reason = None

        def observe_denial(response):
            nonlocal reason
            if response.status_code == 403:
                reason = _denial_reason(response, min(8192, self.cfg.max_bytes))

        # The portal adapter installs its own response hook and raises before
        # stream() returns. Inspect only this feed's refusals before that hook.
        observe = is_aus and target.path == _AUS_RSS
        hooks = self.client.event_hooks["response"]
        if observe:
            hooks.insert(0, observe_denial)
        try:
            timeout = min(self.cfg.http_timeout, self.remaining())
            with self.client.stream(method, target, headers=headers, timeout=timeout, **({"json": payload} if method == "POST" else {})) as response:
                yield response
        except FetchError as exc:
            if reason is None:
                raise
            raise FetchError(f"{exc} denial={reason}", exc.retry_after) from None
        finally:
            if observe:
                hooks.remove(observe_denial)

    def get(self, url, accept, validators=None):
        return self._request(url, accept, validators=validators)

    def post_json(self, url, accept, payload):
        return self._request(url, accept, method="POST", payload=payload)

    def _request(self, url, accept, validators=None, method="GET", payload=None):
        seen = set()
        for hop in range(6):
            target = self.validate(url)
            if str(target) in seen:
                raise FetchError('Redirect loop')
            seen.add(str(target))
            if self.last_request is not None:
                pause = max(0,self.cfg.delay_ms/1000-(time.monotonic()-self.last_request))
                if pause >= self.remaining():
                    raise FetchError('Fetch budget exceeded')
                time.sleep(pause)
            self.last_request = time.monotonic()
            try:
                headers = {'Accept': accept}
                if validators and hop == 0:
                    headers.update(validators)
                with (self._stream(target, headers) if method == 'GET' else self._stream(target, headers, method, payload)) as response:
                    self.remaining()
                    status = response.status_code
                    if status in {301,302,303,307,308}:
                        if method == 'POST':
                            raise FetchError('Unexpected redirect from public POST endpoint')
                        location = response.headers.get('location')
                        if not location or hop == 5:
                            raise FetchError('Redirect missing Location or limit exceeded')
                        url = urljoin(str(response.url),location)
                        continue
                    if status == 304 and validators and hop == 0:
                        return Response(b'', str(response.url), 304)
                    if status != 200:
                        raise FetchError(f'HTTP {status}: source refused or did not return a complete response',retry_after(response.headers.get('retry-after')))
                    # Ask for identity encoding; decoded bytes are still checked if server compresses.
                    length = response.headers.get('content-length','')
                    if response.headers.get('content-encoding','identity').lower() == 'identity' and length.isdigit() and int(length) > self.cfg.max_bytes:
                        raise FetchError('Response byte limit exceeded')
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        self.remaining()
                        if len(body)+len(chunk)>self.cfg.max_bytes:
                            raise FetchError('Response byte limit exceeded')
                        body.extend(chunk)
                    self.remaining()
                    log.info('HTTP source=%s status=200 bytes=%d',self.source.id,len(body))
                    return Response(bytes(body),str(response.url),200,
                        response.headers.get('etag'), response.headers.get('last-modified'))
            except httpx.HTTPError as exc:
                raise FetchError(f'HTTP network error ({type(exc).__name__})') from None
        raise FetchError('Redirect limit exceeded')