from app.adapters.rss import RSSAdapter
from app.adapters.providers import VendorPanelAdapter, AusTenderAdapter
from app.adapters.json_api import JSONAdapter
from app.errors import FetchError
from app.adapters.nt_html import NTHTMLAdapter
from app.adapters.wa_html import WAHTMLAdapter
from app.adapters.vic_html import VICHTMLAdapter
from app.adapters.tas_html import TASHTMLAdapter
from app.adapters.qld_json import QLDJSONAdapter


def adapter_for(source):
    if source.format in ('sa_html','tamworth_html','sl360_public'):
        from app.adapters.portal_notices import SouthAustralia, Tamworth, SL360
        cls={'sa_html':SouthAustralia,'tamworth_html':Tamworth,'sl360_public':SL360}[source.format]
    elif source.format=='rss':
        cls={'vendorpanel':VendorPanelAdapter,'austender':AusTenderAdapter}.get(source.id,RSSAdapter)
    elif source.format=='json':
        cls=JSONAdapter
    elif source.format == 'wa_html' and source.id == 'wa_tenders':
        cls = WAHTMLAdapter
    elif source.format == 'vic_html' and source.id == 'vic_tenders':
        cls = VICHTMLAdapter
    elif source.format=='nt_html' and source.id=='nt_tenders':
        cls=NTHTMLAdapter
    elif source.format == 'tas_html' and source.id == 'tas_tenders':
        cls = TASHTMLAdapter
    elif source.format == 'qld_json' and source.id == 'qld_tenders':
        cls = QLDJSONAdapter
    else:
        raise FetchError('Source deferred: no verified public structured endpoint')
    return cls(source)
