from app.adapters.rss import RSSAdapter
from app.adapters.providers import VendorPanelAdapter, AusTenderAdapter
from app.adapters.json_api import JSONAdapter
from app.errors import FetchError
from app.adapters.nt_html import NTHTMLAdapter


def adapter_for(source):
    if source.format=='rss':
        cls={'vendorpanel':VendorPanelAdapter,'austender':AusTenderAdapter}.get(source.id,RSSAdapter)
    elif source.format=='json':
        cls=JSONAdapter
    elif source.format=='nt_html' and source.id=='nt_tenders':
        cls=NTHTMLAdapter
    else:
        raise FetchError('Source deferred: no verified public structured endpoint')
    return cls(source)
