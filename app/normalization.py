"""Normalize structured notice payloads, preserving original metadata and uncertainty."""
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from html import unescape
import hashlib
import json
import re
import warnings
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from zoneinfo import ZoneInfo
from dateutil import parser
from dateutil.parser import UnknownTimezoneWarning
from app.errors import FetchError

class TextParser(HTMLParser):
    breaks={'br','p','div','li','tr','td','th','section','h1','h2','h3','h4','ul','ol','table','hr','dt','dd'}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.ignored=[]
    def handle_starttag(self,tag,attrs):
        if tag in {'script','style','noscript'}:
            self.ignored.append(tag)
        elif not self.ignored and tag in self.breaks:
            self.parts.append('\n')
    def handle_endtag(self,tag):
        if self.ignored:
            if tag==self.ignored[-1]:
                self.ignored.pop()
        elif tag in self.breaks:
            self.parts.append('\n')
    def handle_data(self,data):
        if not self.ignored:
            self.parts.append(data)


def plain_text(value, multiline=False):
    if value is None:
        return ''
    if not isinstance(value,(str,int,float)) or isinstance(value,bool):
        return ''
    value=str(value)
    if re.search(r'<\s*/?\s*[A-Za-z][^>]*>',value):
        p=TextParser()
        p.feed(value)
        p.close()
        value=''.join(p.parts)
    else:
        value=unescape(value)
    value=value.replace('\x00','').replace('\r','\n')
    if multiline:
        return '\n'.join(' '.join(line.split()) for line in value.split('\n') if line.strip())
    return ' '.join(value.split())


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),default=str).encode()).hexdigest()


def iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat().replace('+00:00','Z') if isinstance(value,datetime) else value.isoformat() if isinstance(value,date) else None


def valid_url(value):
    """Keep original public links (including query order) for the frontend."""
    if not isinstance(value,str) or not value:
        return None
    try:
        p=urlsplit(value)
        if p.scheme in {'http','https'} and p.hostname and p.username is None and p.password is None and p.port in (None,80,443):
            return value
    except ValueError:
        pass
    return None


def canonical_url(value):
    if not isinstance(value,str) or not value:
        return None
    try:
        p=urlsplit(value)
        if p.scheme not in {'http','https'} or not p.hostname or p.username is not None or p.password is not None:
            return None
        query=urlencode(sorted((k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if not k.lower().startswith('utm_')))
        return urlunsplit((p.scheme.lower(),p.netloc.lower(),p.path,query,''))
    except ValueError:
        return None


def date_parts(value, zone):
    """Return (UTC timestamp, local date, UTC expiry, precision). Date-only has no invented time."""
    if value is None or not str(value).strip():
        return None,None,None,None
    value=plain_text(value)
    if not value or not re.search(r'\b\d{4}\b',value):
        return None,None,None,'unparsed'
    zone=ZoneInfo(zone)
    has_time=bool(re.search(r'\d{1,2}:\d{2}|\d{1,2}\s*(?:am|pm)\b',value,re.I))
    try:
        # ISO forms are parsed first, avoiding ambiguity with Australian day/month dates.
        try:
            d=parser.isoparse(value)
        except ValueError:
            with warnings.catch_warnings():
                warnings.simplefilter('error',UnknownTimezoneWarning)
                d=parser.parse(value,dayfirst=bool(re.match(r'^\d{1,2}[/-]\d{1,2}[/-]\d{4}\b',value)),default=datetime(1900,1,1),
                               tzinfos={'AEST':36000,'AEDT':39600,'ACST':34200,'ACDT':37800,'AWST':28800})
        if not has_time:
            local_date=d.date()
            expires=datetime.combine(local_date+timedelta(days=1),time.min,zone).astimezone(timezone.utc).replace(tzinfo=None)
            return None,local_date,expires,'date'
        assumed=d.tzinfo is None
        if assumed:
            d=d.replace(tzinfo=zone)
        timestamp=d.astimezone(timezone.utc).replace(tzinfo=None)
        return timestamp,d.astimezone(zone).date(),timestamp,'assumed_timezone' if assumed else 'datetime'
    except (ValueError,TypeError,OverflowError,UnknownTimezoneWarning):
        return None,None,None,'unparsed'


STATES={'new south wales':'NSW','victoria':'VIC','queensland':'QLD','south australia':'SA','western australia':'WA','tasmania':'TAS','northern territory':'NT','australian capital territory':'ACT'}
STATUS={'open':'open','active':'open','current':'open','open for bids':'open','open for responses':'open','closed':'closed','expired':'closed','cancelled':'cancelled','canceled':'cancelled','withdrawn':'cancelled','awarded':'awarded','unknown':'unknown'}


def normalize(raw, source):
    title=plain_text(raw.get('title'))
    if not title:
        raise FetchError('Feed record has no title; refusing partial save')
    external=plain_text(raw.get('external_id')) or None
    reference=plain_text(raw.get('reference_no')) or None
    link=valid_url(raw.get('tender_url'))
    org=plain_text(raw.get('organisation')) or None
    if external:
        identity=['external',external]
    elif link:
        identity=['url',canonical_url(link)]
    elif reference and org:
        identity=['buyer-reference',org.casefold(),reference.casefold()]
    else:
        raise FetchError('Record lacks stable GUID, link or buyer/reference; refusing unstable identity')
    published, published_day, _, pub_precision=date_parts(raw.get('published_at'),source.timezone)
    # Published date-only is represented as midnight in the configured zone, explicitly in raw metadata.
    if published is None and published_day is not None:
        published=datetime.combine(published_day,time.min,ZoneInfo(source.timezone)).astimezone(timezone.utc).replace(tzinfo=None)
    closing,closing_day,expires,precision=date_parts(raw.get('closing_at'),source.timezone)
    state=plain_text(raw.get('state'))
    state=STATES.get(state.casefold(),state.upper())
    if state not in set(STATES.values()):
        state=None
    # Extract an explicit Australian state suffix only from the provider's
    # project-location field, never from buyer names, contact addresses or timezones.
    if state is None and raw.get('location'):
        site=plain_text(raw['location'])
        suffix=re.search(r'(?:^|[,\s])('+'|'.join(re.escape(x) for x in list(STATES)+list(STATES.values()))+
                         r')(?:[,\s]+\d{4})?(?:[,\s]+Australia)?\s*$',site,re.I)
        if suffix:
            state=STATES.get(suffix.group(1).casefold(),suffix.group(1).upper())
    categories=raw.get('categories') or []
    if isinstance(categories,str):
        categories=[categories]
    if not isinstance(categories,list):
        raise FetchError('Categories must be an array or string')
    categories=sorted(set(x for x in (plain_text(x) for x in categories) if x),key=lambda x:(x.casefold(),x))
    docs=[]
    if isinstance(raw.get('documents'),list):
        for item in raw['documents']:
            if isinstance(item,dict) and valid_url(item.get('url')):
                docs.append({'url':valid_url(item['url']),'name':plain_text(item.get('name')),'content_type':plain_text(item.get('content_type'))})
    docs=sorted({d['url']:d for d in docs}.values(),key=lambda d:d['url'])
    status=STATUS.get(plain_text(raw.get('status')).casefold(), 'unknown')
    result={'identity_key':digest(identity),'external_id':external[:512] if external else None,
            'reference_no':reference[:255] if reference else None,'title':title[:1024],
            'description':plain_text(raw.get('description'),multiline=True), 'organisation':org[:512] if org else None,
            'country':(plain_text(raw.get('country')) or 'Australia')[:80], 'state':state,
            'location':(plain_text(raw.get('location')) or '')[:512] or None,'categories':categories,
            'published_at':published,'closing_at':closing,'closing_date':closing_day,'expires_at':expires,'closing_precision':precision,
            'status':status,'tender_url':link,'documents':docs,
            'specification_document_count': raw.get('specification_document_count') if type(raw.get('specification_document_count')) is int and 0 <= raw['specification_document_count'] <= 1000000 else None}
    result['content_hash']=digest(result)
    result['raw_payload']={'fields':raw.get('raw_payload',{}),'normalization':{'published_precision':pub_precision,'closing_precision':precision,'timezone':source.timezone}}
    return result


def effective_status(record, now):
    return 'closed' if record['status']=='open' and record['expires_at'] and record['expires_at']<=now else record['status']


def prepare(result,source):
    rows={}
    duplicates=0
    for raw in result.records:
        r=normalize(raw,source)
        key=r['identity_key']
        if key in rows:
            if rows[key]['content_hash']!=r['content_hash']:
                raise FetchError('Conflicting records with the same identity; no partial save')
            duplicates+=1
        else:
            rows[key]=r
    return rows,duplicates
