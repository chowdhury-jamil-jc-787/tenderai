"""Read approved saved listing pages locally. No cookies or HTML in uploads."""
import csv
from io import StringIO
import re
from app.adapters.portal_notices import SA, TL, Tamworth, sa_page
from app.adapters.wa_html import parse_listing
from app.errors import FetchError
from app.services.notice_import import COLUMNS, PORTALS
from app.normalization import date_parts,iso


def notice_csv(files, maximum):
    out = StringIO(newline='')
    writer = csv.DictWriter(out,fieldnames=COLUMNS)
    writer.writeheader()
    counts = {}
    seen = set()
    budget = maximum
    for name,path in files:
        match = re.fullmatch(r'(sa|wa|tamworth)(?:-[-a-z0-9_]+)?\.html?', name, re.I)
        if not match or path.is_symlink() or not path.is_file():
            raise FetchError('Use wa.html, tamworth.html or sa-1.html, sa-2.html and so on.')
        with path.open('rb') as src:
            data = src.read(budget+1)
        budget -= len(data)
        if budget < 0:
            raise FetchError('Listing files exceed the size limit.')
        which = match[1].lower()
        if which=='sa':
            sid = 'sa_tenders'
            rows,total,_ = sa_page(data,SA+'/tender/search?preset=open')
            if counts.setdefault(sid,total)!=total:
                raise FetchError('SA pages have inconsistent total counts.')
        elif which=='tamworth':
            sid = 'tenderlink_tamworth'
            rows,_ = Tamworth(None).parse(data,TL)
        else:
            sid = 'wa_tenders'
            rows = parse_listing(data)
        if not rows:
            raise FetchError('No notices found. No data uploaded.')
        for row in rows:
            key = sid,row['external_id']
            if key in seen:
                raise FetchError('Duplicate page or notice. Use one complete listing per portal.')
            seen.add(key)
            fields = {k:row.get(k) for k in COLUMNS}
            fields.update(source_id=sid,categories='|'.join(row.get('categories') or []))
            for field in ('published_at','closing_at'):
                if fields.get(field):
                    at,day,_,_ = date_parts(fields[field], PORTALS[sid][0])
                    if not day:
                        raise FetchError('Unrecognised portal date or deadline.')
                    fields[field] = iso(at or day)
            # Never upload raw portal markup, data attributes or query tokens.
            if re.search(r'(?:csrfnonce|jsessionid|sessionid|access_token|_csrf)\s*=',str(fields),re.I):
                raise FetchError('Session details in listing. Use a clean export.')
            writer.writerow(fields)
    if any(total!=sum(1 for s,_ in seen if s==sid) for sid,total in counts.items()):
        raise FetchError('Incomplete SA results. Include all saved pages or use an authorised CSV.')
    return out.getvalue().encode('utf8')


def read_files(paths):
    if len(paths)==1 and paths[0].suffix.lower()=='.csv':
        p=paths[0]
        if p.is_symlink() or not p.is_file() or p.stat().st_size>10_000_000:
            raise FetchError('Select one regular CSV up to 10 MB.')
        return p.read_bytes()
    return notice_csv([(p.name,p) for p in paths],10_000_000)
