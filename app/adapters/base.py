"""Common adapter contract; no database or Flask imports."""
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urljoin
import logging
from app.errors import FetchError
from app.http import FeedClient

log = logging.getLogger(__name__)

@dataclass
class FeedResult:
    records: list[dict] = field(default_factory=list)
    pages: int = 0
    warnings: list[str] = field(default_factory=list)
    # A completed retrieval is not proof of coverage of the website.
    coverage_verified: bool = False
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    validator_url: str | None = None


def public_url(value, base):
    if not isinstance(value,str) or not value.strip():
        return None
    try:
        url = urljoin(base,value.strip())
        p = urlsplit(url)
        if p.scheme in {'http','https'} and p.hostname and p.username is None and p.password is None and p.port in (None,80,443):
            return url
    except ValueError:
        pass
    return None

class Adapter:
    accept = '*/*'

    def __init__(self, source):
        self.source = source

    def start_url(self):
        return self.source.url

    def parse(self, body, base):
        raise NotImplementedError

    def collect(self, cfg, client_factory=FeedClient, capture=None, validators=None):
        result = FeedResult(warnings=['Feed coverage is not independently verified; missing entries do not imply closure.'])
        seen = set()
        url = self.start_url()
        with client_factory(cfg,self.source) as client:
            while url:
                if url in seen or result.pages >= cfg.max_pages:
                    raise FetchError('Pagination loop or configured page limit exceeded; no partial save')
                seen.add(url)
                response = client.get(url,self.accept,validators=validators) if validators and result.pages == 0 else client.get(url,self.accept)
                if response.status == 304:
                    result.not_modified = True
                    result.pages = 1
                    return result
                if result.pages == 0 and response.url == url:
                    result.etag, result.last_modified, result.validator_url = response.etag, response.last_modified, url
                if response.url != url:
                    if response.url in seen:
                        raise FetchError('Pagination redirect loop')
                    seen.add(response.url)
                result.pages += 1
                if capture:
                    capture(result.pages,response.body)
                rows, url = self.parse(response.body,response.url)
                result.records.extend(rows)
                if len(result.records) > cfg.max_records:
                    raise FetchError('Record limit exceeded; no partial save')
                log.info('Source %s page=%d rows=%d total=%d',self.source.id,result.pages,len(rows),len(result.records))
        if result.pages != 1:
            result.etag = result.last_modified = result.validator_url = None
        if not result.records:
            result.warnings.append('Valid but empty feed; previous records retained.')
        return result
