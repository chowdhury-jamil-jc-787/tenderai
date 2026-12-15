"""Opt-in public NT Electrical/Mechanical listing adapter (category 4)."""
import re
from urllib.parse import urljoin, urlsplit, urlencode
from bs4 import BeautifulSoup
from app.adapters.base import Adapter, FeedResult
from app.errors import FetchError
from app.http import FeedClient
from app.normalization import date_parts

HOST = 'tendersonline.nt.gov.au'
BASE = 'https://' + HOST
PATH = '/Tender/SearchResults/Current'
CATEGORY = 'Electrical/Mechanical'
SIZE = 5
REF = re.compile(r'\b(?:Tender|Quote|Quotation)\s+(?:(?:reference|number|no\.?)\s*:?\s*)?([A-Z0-9][A-Z0-9./-]*\d[A-Z0-9./-]*)\b', re.I)
DATE = r'\d{1,2}/\d{1,2}/\d{4}'
CLOSE = re.compile(r'\bClos(?:ing|es)(?:\s+(?:date(?:\s+and\s+time)?|time))?\s*:?\s*(' + DATE + r'(?:\s+\d{1,2}:\d{2}\s*(?:AM|PM)?(?:\s+ACST)?)?)', re.I)
RELEASE = re.compile(r'\bRelease(?:\s+date)?\s*:?\s*(' + DATE + r')\b', re.I)
CAT = re.compile(r'^(?:Category\s*:\s*)?Electrical\s*/\s*Mechanical$', re.I)
EMPTY = re.compile(r'\b(?:no (?:current |matching )?(?:tenders|results|records|quotations)(?: found| available| match)?|0 results found)\b', re.I)
TOTAL = re.compile(r'\b(?:showing|displaying)\s+\d+\s*(?:to|[-\u2013])\s*\d+\s+of\s+(\d+)\b', re.I)
BLOCKS = {'div','p','section','article','li','tr','td','th','h1','h2','h3','h4','h5','h6','br','dt','dd'}


def page_url(page):
    return BASE + PATH + '?' + urlencode({'category':4,'size':SIZE,'page':page})


def clean(value):
    return ' '.join(value.split())


def soup(body):
    doc = BeautifulSoup(body, 'html.parser')
    for node in doc.select('script, style, noscript, svg, button'):
        node.decompose()
    return doc


def lines(node):
    # Preserve blocks without breaking inline label/value pairs.
    from bs4 import NavigableString, Tag, Comment
    parts=[]
    def walk(n):
        if isinstance(n, Comment): return
        if isinstance(n, NavigableString):
            parts.append(str(n)); return
        if isinstance(n, Tag):
            if n.name in BLOCKS: parts.append('\n')
            for child in n.children: walk(child)
            if n.name in BLOCKS: parts.append('\n')
    walk(node)
    return [clean(x) for x in ''.join(parts).splitlines() if clean(x)]


def detail_id(href):
    try:
        p=urlsplit(urljoin(BASE, href or ''))
        m=re.fullmatch(r'/Tender/Details/(\d+)/?',p.path,re.I)
        if p.scheme=='https' and p.hostname==HOST and p.port in (None,443) and not p.username and not p.password and m:
            return m.group(1)
    except ValueError:
        pass
    return None


def parse_listing(body):
    doc=soup(body)
    text=clean(' '.join(lines(doc)))
    all_ids={detail_id(a.get('href')) for a in doc.select('a[href]')}-{None}
    if not all_ids:
        if EMPTY.search(text): return [], None
        raise FetchError('NT listing not recognised; check public HTML or access restrictions')
    rows={}
    for anchor in doc.select('a[href]'):
        ext=detail_id(anchor.get('href'))
        title=clean(anchor.get_text(' ',strip=True))
        if not ext or not title or ext in rows: continue
        if title.casefold() in {'details','view','view details','more details','read more'}: continue
        for card in anchor.parents:
            ids={detail_id(a.get('href')) for a in card.select('a[href]')}-{None}
            if len(ids)>1: break
            ls=lines(card); joined=' '.join(ls)
            ref,closing=REF.search(joined),CLOSE.search(joined)
            category_index=next((i for i,x in enumerate(ls) if CAT.fullmatch(x)),None)
            if ref and closing and category_index is not None:
                if date_parts(closing.group(1),'Australia/Darwin')[1] is None:
                    raise FetchError('NT closing date invalid')
                ti=next((i for i,x in enumerate(ls) if title in x),-1)
                ri=next((i for i,x in enumerate(ls) if REF.search(x)), -1)
                ci=next((i for i,x in enumerate(ls) if CLOSE.search(x) or re.match(r'^Closing',x,re.I)),len(ls))
                org=' '.join(ls[ri+1:ti]) if 0<=ri<ti else ''
                org=re.sub(r'^(?:Agency|Organisation|Issued by)\s*:\s*','',org,flags=re.I)
                desc='\n'.join(x for x in ls[ti+1:ci] if not CAT.fullmatch(x) and x.casefold() not in {'category','category:'}) if 0<=ti<ci else ''
                rows[ext]={'external_id':ext,'reference_no':ref.group(1),'title':title,'organisation':org or None,
                    'description':desc,'country':'Australia','state':'NT','categories':[CATEGORY],
                    'status':'open','closing_at':closing.group(1),'tender_url':BASE+'/Tender/Details/'+ext,
                    'raw_payload':{'listing_text':'\n'.join(ls),'category_id':4}}
                break
    if set(rows)!=all_ids:
        raise FetchError('NT listing contains unparsed or non-Electrical/Mechanical tenders; no partial save')
    total=TOTAL.search(text)
    return list(rows.values()), int(total.group(1)) if total else None


def enrich_detail(row, body):
    doc=soup(body); ls=lines(doc); text=' '.join(ls)
    dates=set(RELEASE.findall(text))
    if len(dates)!=1 or date_parts(next(iter(dates)),'Australia/Darwin')[1] is None:
        raise FetchError('NT release date missing or invalid; no partial save')
    release=next(iter(dates))
    row['published_at']=release
    # Only explicit project-site labels; don't infer from contact addresses.
    for i,line in enumerate(ls):
        m=re.fullmatch(r'(?:Project location|Site location|Work location|Location)\s*:?\s*(.*)',line,re.I)
        if m:
            val=m.group(1).strip() or (ls[i+1] if i+1<len(ls) else '')
            if val and len(val)<=512 and ':' not in val: row['location']=val
            break
    row['raw_payload']['release_date']=release
    return row


class NTHTMLAdapter(Adapter):
    accept='text/html, application/xhtml+xml'
    def start_url(self): return page_url(1)
    def parse(self, body, base):
        rows,_=parse_listing(body)
        return rows,None
    def collect(self,cfg,client_factory=FeedClient,capture=None,validators=None):
        result=FeedResult(warnings=['NT public HTML listing; coverage is not independently verified. Missing entries do not imply closure.'])
        ids=set(); expected=None
        with client_factory(cfg,self.source) as client:
            for page in range(1,cfg.max_pages+1):
                response=client.get(page_url(page),self.accept)
                p=urlsplit(response.url)
                if p.hostname!=HOST or p.path.casefold()!=PATH.casefold():
                    raise FetchError('NT listing redirected away from public results')
                if capture: capture(page,response.body)
                rows,total=parse_listing(response.body)
                result.pages+=1
                if total is not None:
                    if expected is not None and total!=expected: raise FetchError('NT result count changed during paging; retry later')
                    expected=total
                if len(rows)>SIZE: raise FetchError('NT page size changed; verify pagination')
                for row in rows:
                    if row['external_id'] in ids: raise FetchError('NT duplicate across pages; no partial save')
                    ids.add(row['external_id']); result.records.append(row)
                    if len(ids)>cfg.max_records: raise FetchError('NT record limit exceeded')
                if expected is not None and len(ids)>expected: raise FetchError('NT result count mismatch')
                if len(rows)<SIZE or (expected is not None and len(ids)==expected):
                    if expected is not None and len(ids)!=expected: raise FetchError('NT incomplete pagination')
                    break
            else: raise FetchError('NT page limit exceeded; no partial save')
            for row in result.records:
                response=client.get(row['tender_url'],self.accept)
                if detail_id(response.url)!=row['external_id']: raise FetchError('NT detail redirected away from expected tender')
                enrich_detail(row,response.body)
        if not result.records: result.warnings.append('Valid but empty listing; previous records retained.')
        return result
