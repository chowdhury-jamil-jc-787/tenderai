"""RSS 2.0, RDF and Atom. HTML fragments inside feed descriptions are data, not page scraping."""
from defusedxml import ElementTree as ET
from urllib.parse import urljoin
from app.adapters.base import Adapter, public_url
from app.errors import FetchError

BASE = '{http://www.w3.org/XML/1998/namespace}base'
ABOUT = '{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about'

ALIASES = {
    'external_id':['guid','id','tenderid','requestid'],
    'reference_no':['reference','referenceno','referencenumber','tendernumber','tenderno','requestnumber','atmid','vpreference'],
    'title':['title'], 'description':['encoded','description','summary','content'],
    'organisation':['organisation','organization','buyer','agency','issuer','publisher'],
    'published_at':['pubdate','published','issued','openingdate','opendate','date'],
    'closing_at':['closingdate','closingdatetime','closingat','closedate','enddate','deadline','expirydate'],
    'status':['status'], 'country':['country'], 'state':['state','region'], 'location':['location']
}

def local(tag):
    return tag.rsplit('}',1)[-1].lower()

def text(node):
    return (' '.join(node.itertext()) if len(node) else node.text or '').strip()

def xml_base(node, base):
    return urljoin(base,node.attrib.get(BASE,''))

def first(fields, aliases):
    if isinstance(aliases,str):
        aliases=[aliases]
    if not isinstance(aliases,list) or any(not isinstance(x,str) for x in aliases):
        raise FetchError('RSS aliases must be strings or lists of strings')
    for alias in aliases:
        for node in fields.get(alias.lower(),[]):
            value=text(node)
            if value:
                return value
    return None

class RSSAdapter(Adapter):
    accept = 'application/rss+xml, application/atom+xml, application/xml, text/xml'

    def enrich(self, row):
        return row

    def parse(self, body, base):
        try:
            root=ET.fromstring(body)
        except Exception:
            raise FetchError('Response is not valid safe RSS/Atom XML; HTML or login pages are not supported') from None
        kind=local(root.tag)
        root_base=xml_base(root,base)
        containers=[(root,root_base)]
        entry_base=root_base
        if kind=='rss':
            channels=[x for x in root if local(x.tag)=='channel']
            if len(channels)!=1:
                raise FetchError('RSS must contain exactly one channel')
            channel=channels[0]
            entry_base=xml_base(channel,root_base)
            containers.append((channel,entry_base))
            entries=[x for x in channel if local(x.tag)=='item']
        elif kind=='rdf':
            entries=[x for x in root if local(x.tag)=='item']
            containers.extend((x,xml_base(x,root_base)) for x in root if local(x.tag)=='channel')
        elif kind=='feed':
            entries=[x for x in root if local(x.tag)=='entry']
        else:
            raise FetchError('Expected RSS, RDF or Atom, not HTML or another XML document')
        custom=self.source.options.get('rss_aliases',{})
        if not isinstance(custom,dict):
            raise FetchError('rss_aliases must be an object')
        rows=[]
        for item in entries:
            fields={}
            raw={}
            docs=[]
            cats=[]
            link=None
            item_base=xml_base(item,entry_base)
            for node in item:
                tag=local(node.tag)
                fields.setdefault(tag,[]).append(node)
                raw.setdefault(tag,[]).append({'text':text(node),'attributes':dict(node.attrib)})
                if tag in {'category','subject'}:
                    value=node.attrib.get('term') or text(node)
                    if value:
                        cats.append(value)
                rel=node.attrib.get('rel','alternate').lower()
                if tag=='link' and rel=='alternate' and link is None:
                    link=public_url(node.attrib.get('href') or text(node),xml_base(node,item_base))
                if tag=='enclosure' or (tag=='link' and rel=='enclosure'):
                    url=public_url(node.attrib.get('url') or node.attrib.get('href'),xml_base(node,item_base))
                    if url:
                        docs.append({'url':url,'name':node.attrib.get('title',''),'content_type':node.attrib.get('type','')})
            row={key:first(fields,custom.get(key,names)) for key,names in ALIASES.items()}
            if not row['title']:
                raise FetchError('Feed contains a record without title; refusing partial save')
            if kind=='rdf' and not row['external_id']:
                row['external_id']=item.attrib.get(ABOUT)
            row.update(categories=cats,documents=docs,tender_url=link,raw_payload=raw)
            if not row['status']:
                row['status']=self.source.default_status
            rows.append(self.enrich(row))
        next_urls=set()
        for node,b in containers:
            for link in node:
                if local(link.tag)=='link' and link.attrib.get('rel','').lower()=='next':
                    target=link.attrib.get('href') or text(link)
                    if target:
                        next_urls.add(urljoin(xml_base(link,b),target))
        if len(next_urls)>1:
            raise FetchError('Conflicting feed pagination links')
        return rows,next(iter(next_urls),None)
