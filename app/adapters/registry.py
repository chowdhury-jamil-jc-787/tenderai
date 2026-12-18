from app.adapters.rss import RSSAdapter
from app.adapters.providers import VendorPanelAdapter, AusTenderAdapter
from app.adapters.json_api import JSONAdapter
from app.errors import FetchError
from app.adapters.nt_html import NTHTMLAdapter
from app.adapters.wa_html import WAHTMLAdapter
from app.adapters.vic_html import VICHTMLAdapter


def adapter_for(source):
    if source.format=='rss':
        cls={'vendorpanel':VendorPanelAdapter,'austender':AusTenderAdapter}.get(source.id,RSSAdapter)
    elif source.format=='json':
        cls=JSONAdapter
    elif source.format == 'wa_html' and source.id == 'wa_tenders':
        cls = WAHTMLAdapter
    elif source.format == 'vic_html' and source.id == 'vic_tenders':
        cls = VICHTMLAdapter
    elif source.format=='nt_html' and source.id=='nt_tenders':
        cls=NTHTMLAdapter
    else:
        raise FetchError('Source deferred: no verified public structured endpoint')
    return cls(source)
