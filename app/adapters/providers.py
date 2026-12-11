"""Source-specific mappings for public RSS feeds."""

import re

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.adapters.rss import RSSAdapter
from app.normalization import plain_text


# =========================================================
# COMMON METADATA LABELS
# =========================================================

LABELS = {
    'reference_no': (
        r'(?:VP reference|Tender reference|ATM ID|'
        r'Reference(?: number| no\.?)?)'
    ),

    'organisation': (
        r'(?:Issued by|Organisation|Organization|Agency|Buyer)'
    ),

    'closing_at': (
        r'(?:Closing date and time|Closing date|Closing|Close date)'
    ),

    'published_at': (
        r'(?:Opening date and time|Opening date|Opened|Published date)'
    ),

    'state': (
        r'(?:State|Region of service)'
    ),

    'location': (
        r'(?:Project location|Site location|Location)'
    ),
}


# =========================================================
# VENDORPANEL TIMEZONE MAPPING
# =========================================================

VP_TIMEZONES = {
    'canberra, melbourne, sydney': 'Australia/Sydney',
    'brisbane': 'Australia/Brisbane',
    'perth': 'Australia/Perth',
    'adelaide': 'Australia/Adelaide',
    'hobart': 'Australia/Hobart',
    'darwin': 'Australia/Darwin',
}


VP_DEADLINE = re.compile(
    r'^(?P<date>\d{1,2}/[A-Za-z]{3}/\d{4})\s+'
    r'(?P<clock>\d{1,2}:\d{2}\s*[AP]M)\s*'
    r'\(UTC(?P<sign>[+-])'
    r'(?P<hours>\d{2}):(?P<minutes>\d{2})\)'
    r'\s*(?P<region>.*?)\s*$',
    re.I,
)


# =========================================================
# REUSABLE METADATA EXTRACTION
# =========================================================

def label_value(description, label):

    match = re.search(
        rf'^\s*{label}\s*:\s*([^\n]+)',
        description,
        re.I | re.M,
    )

    return (
        match.group(1).strip()
        if match
        else None
    )


def labeled(row):

    description = plain_text(
        row.get('description') or '',
        multiline=True,
    )

    for key, label in LABELS.items():

        # Preserve fields already supplied by native XML.

        if not row.get(key):

            value = label_value(
                description,
                label,
            )

            if value:
                row[key] = value

    return row


# =========================================================
# VENDORPANEL CLOSING DATE CONVERSION
# =========================================================

def vendorpanel_deadline(value):
    """
    Convert VendorPanel deadlines to timezone-aware ISO format.

    Named Australian timezones account for daylight saving.
    """

    if not value:
        return value

    match = VP_DEADLINE.fullmatch(
        value.strip()
    )

    if not match:

        # Preserve compatibility with the generic date parser.

        return value

    try:

        clock = re.sub(
            r'\s*([AP]M)$',
            r' \1',
            match['clock'],
            flags=re.I,
        )

        local = datetime.strptime(
            f"{match['date']} {clock.upper()}",
            '%d/%b/%Y %I:%M %p',
        )

        region = re.sub(
            r'\s+time$',
            '',
            match['region'].strip(),
            flags=re.I,
        ).casefold()

        name = VP_TIMEZONES.get(region)

        # Use the named timezone when recognised.

        if name:

            tz = ZoneInfo(name)

        else:

            # Fallback to the explicit UTC offset.

            hours = int(match['hours'])
            minutes = int(match['minutes'])

            if hours > 23 or minutes > 59:
                return value

            offset = timedelta(
                hours=hours,
                minutes=minutes,
            )

            tz = timezone(
                -offset
                if match['sign'] == '-'
                else offset
            )

        return local.replace(
            tzinfo=tz
        ).isoformat()

    except (ValueError, OverflowError):

        return value


# =========================================================
# VENDORPANEL DESCRIPTION PROCESSING
# =========================================================

def split_vendorpanel_description(description):
    """
    Separate the actual tender scope from trailing metadata.

    Original RSS content remains available in raw_payload.
    """

    matches = list(
        re.finditer(
            r'^Issued by\s*:',
            description,
            re.I | re.M,
        )
    )

    for match in reversed(matches):

        metadata = description[
            match.start():
        ]

        # Verify the expected metadata structure before
        # removing anything from the tender description.

        if (
            label_value(
                metadata,
                r'Closing date',
            )

            and label_value(
                metadata,
                r'Reference number',
            )

            and label_value(
                metadata,
                r'Specification Docs',
            )
        ):

            scope = description[
                :match.start()
            ].strip()

            scope = re.sub(
                r'^Tender Details\s*:\s*',
                '',
                scope,
                flags=re.I,
            )

            return scope, metadata

    return description, None


# =========================================================
# VENDORPANEL ADAPTER
# =========================================================

def specification_count(description):
    """Declared count, not a claim that document URLs are available."""
    value = label_value(plain_text(description, multiline=True), r'Specification Docs')
    if value and re.fullmatch(r'[0-9]{1,6}', value):
        return int(value)
    return None


class VendorPanelAdapter(RSSAdapter):
    """
    Official VendorPanel public RSS adapter.

    No website scraping or authentication required.
    """

    def enrich(self, row):

        description = plain_text(
            row.get('description') or '',
            multiline=True,
        )

        row['specification_document_count'] = specification_count(description)

        scope, metadata = (
            split_vendorpanel_description(
                description
            )
        )

        # -------------------------------------------------
        # Extract explicit VendorPanel metadata
        # -------------------------------------------------

        if metadata is not None:

            fields = (
                ('organisation', r'Issued by'),
                ('reference_no', r'Reference number'),
                ('closing_at', r'Closing date'),
            )

            for key, label in fields:

                if not row.get(key):

                    row[key] = label_value(
                        metadata,
                        label,
                    )

        # Retain generic extraction for other fields.

        labeled(row)

        # -------------------------------------------------
        # Convert the closing date
        # -------------------------------------------------

        row['closing_at'] = vendorpanel_deadline(
            row.get('closing_at')
        )

        # -------------------------------------------------
        # Clean the tender description
        # -------------------------------------------------

        if metadata is not None and scope:

            row['description'] = scope

        # -------------------------------------------------
        # Stable external identifier
        # -------------------------------------------------

        if (
            not row.get('external_id')

            and row.get('reference_no')

            and re.fullmatch(
                r'VP\d+',
                row['reference_no'],
                re.I,
            )
        ):

            row['external_id'] = (
                row['reference_no'].upper()
            )

        # Do not infer project state or location
        # from the issuing organisation or deadline timezone.
        #
        # Geographical filtering is handled separately.
        # Original RSS fields remain intact in raw_payload.

        return row


# =========================================================
# AUSTENDER ADAPTER
# =========================================================

class AusTenderAdapter(RSSAdapter):
    """
    Official AusTender structured feed adapter.
    """

    def enrich(self, row):

        labeled(row)

        if not row.get('reference_no'):

            match = re.match(
                r'^([A-Za-z0-9]'
                r'[A-Za-z0-9 /_.-]{0,78}'
                r'\d[A-Za-z0-9 /_.-]{0,30}):\s+\S',

                row['title'],
            )

            if match:

                row['reference_no'] = (
                    match.group(1).strip()
                )

        return row