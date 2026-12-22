"""Render the effective opportunity and its supplied route as a WhatsApp-ready PNG.

The renderer performs no network or database operations. Pillow stays optional
at import time so the rest of the application can start without it.
"""
from datetime import datetime
from io import BytesIO
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from app.services.accounts import AccountError


def _metric(value):
    """Preserve a measured zero. Reject booleans, negative and non-finite values."""
    if type(value) in (int, float) and 0 <= value < 10**12 and isfinite(value):
        return value
    return None


def _quantity(value, places):
    if 0 < value < 10 ** -places:
        return f'< {10 ** -places:.{places}f}'
    return f'{value:.{places}f}'.rstrip('0').rstrip('.')


def _duration(minutes):
    if minutes is None:
        return 'Unavailable'
    # The API supplies minutes to two decimal places.
    if minutes < 60:
        return _quantity(minutes, 2) + ' min'
    hours, remainder = divmod(round(minutes * 100), 6000)
    return f'{hours} h' + (f' {_quantity(remainder / 100, 2)} min' if remainder else '')


def _travel(record):
    """Use only explicitly identified driving results or manual CBD distances."""
    distance = _metric(record.get('distance_from_cbd_km'))
    source = record.get('distance_source')
    origin = record.get('cbd_distance_origin')
    status = record.get('route_status')
    precision = record.get('location_precision')
    if ('manual' in (source, origin, status)
            or 'distance_from_cbd_km' in (record.get('manual_fields') or ())):
        value = 'Unavailable' if distance is None else _quantity(distance, 3) + ' km'
        return 'MANUAL DISTANCE', value, 'Unavailable', 'Distance entered manually.'

    verified = record.get('location_verified') is not False and precision != 'multiple'
    driving = (source or origin) == 'openrouteservice' and record.get('distance_type') in (None, 'driving')
    if (verified and driving and distance is not None and status in (None, 'available')
            and origin in (None, 'openrouteservice')):
        from app.services.ors_routes import ATTRIBUTION
        minutes = _metric(record.get('driving_duration_minutes'))
        return 'DRIVING DISTANCE', _quantity(distance, 3) + ' km', _duration(minutes), ATTRIBUTION

    reason = {
        'limited': 'Route requests are temporarily paused.',
        'disabled': 'Driving directions are disabled.',
        'missing_cbd': 'The CBD reference needs coordinates.',
        'unverified_site': 'The worksite needs verification.',
    }.get(status, 'No driving route available.')
    if precision == 'multiple':
        reason = 'Multiple worksites. Select one destination for routing.'
    elif not verified:
        reason = 'The worksite needs verification.'
    elif not record.get('cbd_name') and not status:
        reason = 'No CBD reference available.'
    return 'DRIVING DISTANCE', 'Unavailable', 'Unavailable', reason


def _destination(record):
    from app.services.ors_routes import worksite_label
    return worksite_label(record)


def render_png(record, zone='Australia/Sydney'):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise AccountError('PNG rendering requires Pillow. Install the updated image dependency.', 503) from None

    def font(size, bold=False):
        name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        windows_font = Path('C:/Windows/Fonts') / ('arialbd.ttf' if bold else 'arial.ttf')
        for path in (name, str(windows_font)):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
        return ImageFont.load_default(size=size)

    fonts = {key: font(size, bold) for key, size, bold in [
        ('brand', 26, True), ('title', 46, True), ('label', 23, True),
        ('value', 30, False), ('small', 23, False), ('metric', 42, True),
    ]}
    probe = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    width, margin, pad = 1080, 64, 32
    x = margin + pad
    inner = width - 2 * x
    half = (inner - 48) // 2

    def display(value):
        return str(value) if value is not None and value != '' else 'Not available'

    def date_text(value, *, compact=False):
        if not value:
            return 'Not available'
        if isinstance(value, datetime):
            value = value.isoformat()
        if len(value) == 10:
            return value + ' (date only)'
        try:
            stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=ZoneInfo('UTC'))
            pattern = '%d %b %Y, %I:%M %p %Z' if compact else '%d %b %Y\n%I:%M %p %Z'
            return stamp.astimezone(ZoneInfo(zone)).strftime(pattern)
        except ValueError:
            return value

    def wrap(text, face, maxwidth=inner):
        lines = []
        for paragraph in str(text).splitlines() or ['']:
            line = ''
            for word in paragraph.split() or ['']:
                trial = (line + ' ' + word).strip()
                if probe.textlength(trial, font=face) <= maxwidth:
                    line = trial
                    continue
                if line:
                    lines.append(line)
                    line = ''
                # Split a long reference or URL at the last character that fits.
                while probe.textlength(word, font=face) > maxwidth:
                    lo, hi = 1, len(word)
                    while lo < hi:
                        mid = (lo + hi + 1) // 2
                        if probe.textlength(word[:mid], font=face) <= maxwidth:
                            lo = mid
                        else:
                            hi = mid - 1
                    lines.append(word[:lo])
                    word = word[lo:]
                line = word
            lines.append(line)
        return lines

    def limited(value, limit):
        text = display(value)
        return text if len(text) <= limit else text[:limit].rstrip() + ' ... [excerpt]'

    # Each row has one or two cells. Measure both before allocating the canvas.
    def row(*cells, style='value'):
        face = fonts[style]
        step = {'value': 39, 'small': 32, 'metric': 52}[style]
        cell_width = half if len(cells) == 2 else inner
        formatted = [(label, wrap(display(value), face, cell_width)) for label, value in cells]
        height = max(len(lines) for _, lines in formatted) * step + 58
        return formatted, style, step, height

    seconds = record.get('time_left_seconds')
    remaining = ('Not available' if seconds is None else 'Deadline passed' if record.get('is_overdue') else
                 f'{seconds // 86400}d {(seconds % 86400) // 3600}h {(seconds % 3600) // 60}m remaining')
    label, distance, duration, note = _travel(record)
    if label == 'DRIVING DISTANCE' and distance != 'Unavailable':
        if record.get('route_calculated_at'):
            note += '\nCalculated ' + date_text(record['route_calculated_at'], compact=True)
        if record.get('location_precision') in ('suburb', 'locality', 'gazetteer_locality'):
            note += '\nRoute ends at a representative point in the locality.'
        elif record.get('location_precision') == 'named_place':
            note += '\nRoute ends at a representative point for the named place.'
    inbound = (record.get('route_to_cbd_status') == 'available'
               and record.get('distance_to_cbd_source') == 'openrouteservice'
               and record.get('location_verified') and record.get('location_precision') != 'multiple')
    km = _metric(record.get('distance_to_cbd_km')) if inbound else None
    mins = _metric(record.get('driving_duration_to_cbd_minutes')) if inbound else None
    if km is not None and distance == 'Unavailable':
        from app.services.ors_routes import ATTRIBUTION
        note = 'Outbound route unavailable.\n' + ATTRIBUTION
        if record.get('route_to_cbd_is_locality_estimate'):
            note += '\nReturn route starts at a representative locality point.'
    note_lines = wrap(note, fonts['small'])
    travel = [
        row(('FROM  /  CBD', record.get('cbd_name'))),
        row(('TO  /  PROJECT LOCATION', _destination(record))),
        row((label, distance), ('EST. DRIVING TIME', duration), style='metric'),
    ]
    if 'route_to_cbd_status' in record:
        travel.extend([
            row(('RETURN  /  WORKSITE TO CBD', record.get('route_to_cbd_label'))),
            row(('DRIVING DISTANCE', 'Unavailable' if km is None else _quantity(km, 3) + ' km'),
                ('EST. DRIVING TIME', _duration(mins)), style='metric'),
        ])
    details = [
        row(('CLOSING', date_text(record.get('closing_at') or record.get('closing_date'))), ('TIME LEFT', remaining)),
        row(('OPENING', date_text(record.get('opening_at') or record.get('published_at'))), ('STATE / TERRITORY', record.get('state'))),
        row(('FIT WITH', record.get('fit_with')), ('GOES WITH', record.get('goes_with'))),
        row(('TYPE OF WORK', record.get('type_of_work'))),
        row(('AUTHORITY / COUNCIL', record.get('organisation'))),
        row(('SOURCE', record.get('source')), ('ASSIGNED PERSON', record.get('assigned_person'))),
        row(('TENDER REFERENCE', record.get('reference_no')),
            ('WORKFLOW / STATUS', display(record.get('workflow')) + ' / ' + display(record.get('status')))),
        row(('SPECIFICATION DOCUMENT COUNT', record.get('specification_document_count'))),
    ]
    if record.get('submitted_at'):
        details.append(row(('SUBMITTED AT', date_text(record['submitted_at'])), ('OUTCOME', record.get('outcome'))))
    details.append(row(('PROJECT SUMMARY', limited(record.get('description'), 1400))))
    for key, caption in [('notes', 'NOTES'), ('submission_notes', 'SUBMISSION NOTES'),
                         ('tender_url', 'ORIGINAL / CORRECTED LINK')]:
        if record.get(key):
            details.append(row((caption, limited(record[key], 600)),
                               style='small' if key == 'tender_url' else 'value'))

    title = wrap(display(record.get('title')), fonts['title'])
    header_end = margin + 138 + 58 * len(title)
    travel_top = header_end + 24
    travel_end = travel_top + 42 + sum(r[3] for r in travel) + 32 * len(note_lines)
    details_top = travel_end + 24
    details_end = details_top + 30 + sum(r[3] for r in details)
    height = details_end + 88
    if height > 16000:
        raise AccountError('Opportunity image is too large. Shorten text fields before sharing.', 400)

    image = Image.new('RGB', (width, height), '#EAF0F7')
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((margin, margin, width - margin, header_end), radius=34, fill='#17314E')
    draw.text((x, margin + 26), 'AMPEC  /  TEC', font=fonts['brand'], fill='#F8D56D')
    draw.text((x, margin + 70), 'OPPORTUNITY ALERT', font=fonts['label'], fill='#C1D3E9')
    for index, line in enumerate(title):
        draw.text((x, margin + 110 + 58 * index), line, font=fonts['title'], fill='white')

    def section(top, bottom, rows, route=False):
        draw.rounded_rectangle((margin, top, width - margin, bottom), radius=30,
                               fill='#F6FBFF' if route else 'white', outline='#CFDDEA', width=2)
        y = top + 18
        for index, (cells, style, step, row_height) in enumerate(rows):
            if index:
                draw.line((x, y - 10, width - x, y - 10), fill='#DCE6F1', width=2)
            for col, (caption, lines) in enumerate(cells):
                left = x + col * (half + 48)
                draw.text((left, y + 3), caption, font=fonts['label'],
                          fill='#315C7E' if route else '#4D6985')
                for n, line in enumerate(lines):
                    draw.text((left, y + 36 + n * step), line, font=fonts[style],
                              fill='#095B64' if style == 'metric' else '#19334F')
            y += row_height
        return y

    note_y = section(travel_top, travel_end, travel, route=True)
    for index, line in enumerate(note_lines):
        draw.text((x, note_y + 32 * index), line, font=fonts['small'], fill='#324C64')
    section(details_top, details_end, details)
    draw.text((margin, details_end + 24), 'TEC Opportunity Management  |  Opportunity snapshot',
              font=fonts['small'], fill='#526B85')
    out = BytesIO()
    image.save(out, format='PNG', optimize=True)
    out.seek(0)
    return out
