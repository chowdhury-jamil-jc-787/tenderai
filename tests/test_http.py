from dataclasses import replace
import httpx
import pytest
from app.http import FeedClient
from app.errors import FetchError
from app.adapters.rss import RSSAdapter


def resolver(*args,**kwargs):
    return [(2,1,6,'',('93.184.216.34',443))]

def test_http_and_pages(cfg):
    src=cfg.sources['vendorpanel']
    calls=[]
    def handler(req):
        calls.append(str(req.url))
        if len(calls)==1:
            return httpx.Response(200,content=b'<rss xmlns:a="http://www.w3.org/2005/Atom"><channel><a:link rel="next" href="/page2"/><item><guid>1</guid><title>First</title></item></channel></rss>')
        return httpx.Response(200,content=b'<rss><channel><item><guid>2</guid><title>Second</title></item></channel></rss>')
    def factory(cfg,source):
        return FeedClient(cfg,source,httpx.MockTransport(handler),resolver)
    result=RSSAdapter(src).collect(cfg,client_factory=factory)
    assert len(calls)==result.pages==len(result.records)==2

def test_redirect_allowlist(cfg):
    src=cfg.sources['vendorpanel']
    with FeedClient(cfg,src,httpx.MockTransport(lambda r:httpx.Response(302,headers={'location':'https://example.com/'})),resolver) as c:
        with pytest.raises(FetchError,match='allowlist'):
            c.get(src.url,'application/xml')

def test_429(cfg):
    src=cfg.sources['vendorpanel']
    with FeedClient(cfg,src,httpx.MockTransport(lambda r:httpx.Response(429,headers={'retry-after':'120'})),resolver) as c:
        with pytest.raises(FetchError) as err:
            c.get(src.url,'application/xml')
        assert err.value.retry_after==120

def test_size_cap(cfg):
    cfg=replace(cfg,max_bytes=1024)
    src=cfg.sources['vendorpanel']
    with FeedClient(cfg,src,httpx.MockTransport(lambda r:httpx.Response(200,content=b'x'*1025)),resolver) as c:
        with pytest.raises(FetchError,match='byte limit'):
            c.get(src.url,'application/xml')

def test_private_dns(cfg):
    src=cfg.sources['vendorpanel']
    def private(*args,**kwargs):
        return [(2,1,6,'',('127.0.0.1',443))]
    with FeedClient(cfg,src,httpx.MockTransport(lambda r:httpx.Response(200)),private) as c:
        with pytest.raises(FetchError,match='non-public'):
            c.get(src.url,'application/xml')
