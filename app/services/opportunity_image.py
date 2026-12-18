"""Render a WhatsApp-ready PNG from saved effective values; no network access.
Pillow is optional at import time so the core service can start without it.
"""
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services.accounts import AccountError


def render_png(record, zone='Australia/Sydney'):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise AccountError('PNG rendering requires Pillow; install the updated image dependency', 503) from None

    def font(size, bold=False):
        name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        # Pillow searches standard system font directories. Windows also supports Arial.
        for path in (name, str(Path('C:/Windows/Fonts') / ('arialbd.ttf' if bold else 'arial.ttf'))):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
        return ImageFont.load_default(size=size)

    fonts = {key: font(size, bold) for key,size,bold in [('brand',26,True),('title',46,True),
              ('label',23,True),('value',30,False),('small',23,False),('heading',32,True)]}
    probe = ImageDraw.Draw(Image.new('RGB',(1,1)))
    width = 1080; margin=64; inner=width-margin*2-64

    def display(value):
        return str(value) if value is not None and value != '' else 'Not available'

    def date_text(value):
        if not value: return 'Not available'
        if len(value)==10: return value+' (date only)'
        try:
            return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(ZoneInfo(zone)).strftime('%d %b %Y, %I:%M %p %Z')
        except ValueError:
            return value

    def wrap(text, f, maxwidth):
        lines=[]
        for paragraph in str(text).splitlines() or ['']:
            line=''
            for word in paragraph.split() or ['']:
                trial=(line+' '+word).strip()
                if probe.textlength(trial,font=f)<=maxwidth:
                    line=trial; continue
                if line: lines.append(line); line=''
                # A URL or long reference cannot spill outside the image.
                while probe.textlength(word,font=f)>maxwidth:
                    lo,hi=1,len(word)
                    while lo<hi:
                        mid=(lo+hi+1)//2
                        if probe.textlength(word[:mid],font=f)<=maxwidth: lo=mid
                        else: hi=mid-1
                    lines.append(word[:lo]); word=word[lo:]
                line=word
            lines.append(line)
        return lines

    def limited(value, limit):
        text=display(value)
        return text if len(text)<=limit else text[:limit].rstrip()+' ... [excerpt]'

    seconds=record.get('time_left_seconds')
    remaining=('Not available' if seconds is None else 'Deadline passed' if record.get('is_overdue') else
               f'{seconds//86400}d {(seconds%86400)//3600}h {(seconds%3600)//60}m remaining')
    distance=record.get('distance_from_cbd_km')
    dist='Not verified' if distance is None else f'{distance:g} km ({"manual" if record.get("cbd_distance_origin")=="manual" else "straight-line"})'
    pairs=[('FIT WITH',display(record.get('fit_with'))),('GOES WITH',display(record.get('goes_with'))),('TIME LEFT',remaining),
           ('OPENING',date_text(record.get('opening_at'))),('CLOSING',date_text(record.get('closing_at'))),
           ('TYPE OF WORK',display(record.get('type_of_work'))),('SOURCE',display(record.get('source'))),
           ('AUTHORITY / COUNCIL',display(record.get('organisation'))),('PROVINCE / STATE',display(record.get('state'))),
           ('PROJECT LOCATION',display(record.get('location'))),('DISTANCE FROM CBD',dist),
           ('CBD REFERENCE',display(record.get('cbd_name'))),('ASSIGNED PERSON',display(record.get('assigned_person'))),
           ('TENDER REFERENCE',display(record.get('reference_no'))),('WORKFLOW / STATUS',display(record.get('workflow'))+' / '+display(record.get('status'))),
           ('SPECIFICATION DOCUMENT COUNT',display(record.get('specification_document_count')))]
    if record.get('submitted_at'):
        pairs.extend([('SUBMITTED AT',date_text(record['submitted_at'])),('OUTCOME',display(record.get('outcome')))])
    # All dashboard fields are included. Long free-text detail is deliberately an excerpt.
    blocks=[]
    for label,value in pairs:
        lines=wrap(value,fonts['value'],inner)
        blocks.append((label,lines,39*len(lines)+58))
    blocks.append(('PROJECT SUMMARY',wrap(limited(record.get('description'),1400),fonts['value'],inner),0))
    if record.get('notes'): blocks.append(('NOTES',wrap(limited(record['notes'],600),fonts['value'],inner),0))
    if record.get('submission_notes'): blocks.append(('SUBMISSION NOTES',wrap(limited(record['submission_notes'],600),fonts['value'],inner),0))
    if record.get('tender_url'): blocks.append(('ORIGINAL / CORRECTED LINK',wrap(limited(record['tender_url'],600),fonts['small'],inner),0))
    title=wrap(display(record.get('title')),fonts['title'],inner)
    header=170+58*len(title)
    # Dynamic canvas, hard-bounded by field limits and the maximum summary excerpts.
    block_heights=[h or (39*len(lines)+58) for _,lines,h in blocks]
    height=margin+header+28+sum(block_heights)+110
    if height>16000:
        raise AccountError('Opportunity image is too large; shorten text fields before sharing',400)
    image=Image.new('RGB',(width,height),'#EAF0F7'); draw=ImageDraw.Draw(image)
    draw.rounded_rectangle((margin,margin,width-margin,margin+header),radius=34,fill='#17314E')
    x=margin+32; y=margin+30
    draw.text((x,y),'AMPEC  /  TEC',font=fonts['brand'],fill='#F8D56D'); y+=48
    draw.text((x,y),'OPPORTUNITY ALERT',font=fonts['label'],fill='#C1D3E9'); y+=42
    for line in title:
        draw.text((x,y),line,font=fonts['title'],fill='white'); y+=58
    y=margin+header+28
    draw.rounded_rectangle((margin,y,width-margin,height-84),radius=30,fill='white',outline='#D6E1EC',width=2)
    y+=16
    for (label,lines,_),h in zip(blocks,block_heights):
        draw.text((x,y+5),label,font=fonts['label'],fill='#56728F'); pos=y+37
        f=fonts['small'] if label=='ORIGINAL / CORRECTED LINK' else fonts['value']
        for line in lines:
            draw.text((x,pos),line,font=f,fill='#19334F'); pos+=39
        y+=h
        draw.line((x,y-10,width-x,y-10),fill='#E1E8F0',width=2)
    draw.text((margin,height-52),'TEC Opportunity Management  |  Saved opportunity snapshot',font=fonts['small'],fill='#526B85')
    out=BytesIO(); image.save(out,format='PNG',optimize=True); out.seek(0)
    return out
