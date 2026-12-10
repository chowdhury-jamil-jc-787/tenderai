from app.adapters.rss import RSSAdapter
from app.adapters.providers import VendorPanelAdapter, AusTenderAdapter
from app.adapters.json_api import JSONAdapter
from app.errors import FetchError


def adapter_for(source):
    if source.format=='rss':
        cls={'vendorpanel':VendorPanelAdapter,'austender':AusTenderAdapter}.get(source.id,RSSAdapter)
    elif source.format=='json':
        cls=JSONAdapter
    else:
        raise FetchError('Source deferred: no verified public structured endpoint')
    return cls(source)
