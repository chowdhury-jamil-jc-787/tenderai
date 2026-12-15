"""Local tender selection rules; no network or database calls."""

from math import isfinite
import re

from app.normalization import effective_status


# =========================================================
# ELECTRICAL CATEGORY DEFINITIONS
# =========================================================

# Exact category names.
# Never split a marketplace category on commas.

ELECTRICAL_CATEGORIES = frozenset({
    'elec, lighting, equip & services',
    'electronic components & supplies',
    'electrical',
    'electrical/mechanical',
    'electrical services',
    'electrical equipment',
    'electrical installation',
    'electrical maintenance',
    'lighting',
})


# =========================================================
# ELECTRICAL SCOPE MATCHING
# =========================================================

# Avoid broad standalone words such as power, cable
# or construction, which can produce irrelevant results.

ELECTRICAL_SCOPE = re.compile(
    r'\b(?:electrical|electricians?|lighting|switch\s*boards?|'
    r'switch\s*gear|power\s+distribution|power\s+reticulation|'
    r'light\s+fittings?|luminaires?|data\s+cabling|'
    r'structured\s+cabling|communications?\s+cabling|'
    r'ev\s+charg(?:ing|ers?)|electric\s+vehicle\s+charg(?:ing|ers?)|'
    r'test\s+and\s+tag|electronic\s+components?)\b',
    re.IGNORECASE,
)


# =========================================================
# NORMALISATION HELPERS
# =========================================================

def normalized(value):

    return ' '.join(
        str(value or '').split()
    ).casefold()


def category_set(values):

    if isinstance(values, str):
        values = (values,)

    return {
        normalized(value)
        for value in (values or ())
        if value
    }


def country_name(value):

    value = normalized(value)

    return (
        'australia'
        if value in {'au', 'aus', 'australia'}
        else value
    )


def scope_text(record):

    return ' '.join(
        str(record.get(key) or '')
        for key in ('title', 'description')
    )


# =========================================================
# ELECTRICAL RELEVANCE FILTER
# =========================================================

def electrical_match(record, cfg):
    """
    Accept electrical marketplace categories OR
    electrical terms in the project scope.

    This prevents relevant electrical opportunities
    under general construction categories from being missed.
    """

    categories = category_set(
        record.get('categories')
    )

    target_categories = (
        category_set(cfg.categories)
        or ELECTRICAL_CATEGORIES
    )

    return bool(
        categories & target_categories

        or ELECTRICAL_SCOPE.search(
            scope_text(record)
        )
    )


# =========================================================
# BUSINESS FILTER
# =========================================================

def business_rejection_reason(record, cfg, now):
    """
    Apply inexpensive business filters before attempting
    project-location resolution.

    Returns:
        None: Business requirements matched.
        str: Reason for rejecting the tender.
    """

    # -----------------------------------------------------
    # Tender status and closing date
    # -----------------------------------------------------

    status = effective_status(record, now)

    if cfg.statuses and status not in cfg.statuses:

        if not (
            cfg.include_unknown
            and status == 'unknown'
        ):
            return 'status_not_allowed'

    electrical_only = getattr(
        cfg,
        'electrical_only',
        False
    )

    # In strict electrical collection mode, do not accept
    # an open tender with an unverifiable closing deadline.

    if (
        electrical_only

        and cfg.statuses

        and 'open' in cfg.statuses

        and status == 'open'

        and not cfg.include_unknown

        and record.get('expires_at') is None
    ):

        return 'closing_date_unknown'

    # -----------------------------------------------------
    # Country filter
    # -----------------------------------------------------

    country = country_name(
        getattr(cfg, 'country', '')
    )

    if country:

        actual = country_name(
            record.get('country')
        )

        if actual and actual != country:

            return 'country_not_allowed'

        if not actual and not cfg.include_unknown:

            return 'country_unknown'

    # -----------------------------------------------------
    # Electrical-only filtering
    # -----------------------------------------------------

    if electrical_only:

        if not electrical_match(record, cfg):

            return 'not_electrical'

    # -----------------------------------------------------
    # Standard category filtering
    #
    # Preserve the previous generic filtering behaviour
    # when electrical-only mode is disabled.
    # -----------------------------------------------------

    elif cfg.categories:

        categories = category_set(
            record.get('categories')
        )

        if not categories:

            if not cfg.include_unknown:

                return 'category_unknown'

        elif not categories & category_set(
            cfg.categories
        ):

            return 'category_not_allowed'

    # -----------------------------------------------------
    # Optional additional keyword filters
    # -----------------------------------------------------

    if cfg.keywords:

        text = ' '.join([
            scope_text(record),

            str(
                record.get('organisation') or ''
            ),

            str(
                record.get('reference_no') or ''
            ),

            *[
                str(x)
                for x in (
                    record.get('categories') or ()
                )
            ],

        ]).casefold()

        if not any(
            keyword.casefold() in text
            for keyword in cfg.keywords
        ):

            return 'keyword_not_matched'

    return None


# =========================================================
# GEOGRAPHICAL FILTER
# =========================================================

def location_rejection_reason(
    record,
    cfg,
    location_match=None,
):
    """
    Apply state and radius filters using verified
    project-site evidence.

    The location service supplies a separate mapping:

        verified: bool
        country: str
        state: str
        distance_km: float

    Never infer the project location from the buyer's
    office address or tender closing timezone.
    """

    radius = getattr(
        cfg,
        'radius_km',
        0.0
    )

    verified = bool(
        location_match
        and location_match.get('verified') is True
    )

    # -----------------------------------------------------
    # Require verified project location for radius filtering
    # -----------------------------------------------------

    if radius > 0 and not verified:

        return 'location_unverified'

    # -----------------------------------------------------
    # State filter
    # -----------------------------------------------------

    state = (
        location_match.get('state')
        if verified
        else record.get('state')
    )

    state = str(
        state or ''
    ).strip().upper()

    if cfg.states:

        if not state:

            if radius > 0 or not cfg.include_unknown:

                return 'state_unknown'

        elif state not in cfg.states:

            return 'state_not_allowed'

    # -----------------------------------------------------
    # Verify actual project country
    # -----------------------------------------------------

    if verified:

        country = country_name(
            getattr(cfg, 'country', '')
        )

        actual = country_name(
            location_match.get('country')
        )

        if country and actual != country:

            return (
                'country_not_allowed'
                if actual
                else 'country_unknown'
            )

    # -----------------------------------------------------
    # Distance validation
    # -----------------------------------------------------

    if radius > 0:

        distance = location_match.get(
            'distance_km'
        )

        if (
            isinstance(distance, bool)

            or not isinstance(
                distance,
                (int, float)
            )

            or not isfinite(distance)

            or distance < 0
        ):

            return 'distance_unknown'

        if distance > radius:

            return 'outside_radius'

    return None


# =========================================================
# COMPLETE FILTER PIPELINE
# =========================================================

def rejection_reason(
    record,
    cfg,
    now,
    *,
    location_match=None,
):
    """
    Return None for a match, otherwise return
    a stable rejection reason.
    """

    return (
        business_rejection_reason(
            record,
            cfg,
            now
        )

        or location_rejection_reason(
            record,
            cfg,
            location_match
        )
    )


# =========================================================
# EXISTING COLLECTOR INTERFACE
# =========================================================

def selected(
    record,
    cfg,
    now,
    *,
    location_match=None,
):
    """
    Preserve the existing boolean filtering interface.

    True:
        Tender satisfies all configured business
        and geographical requirements.

    False:
        Tender does not satisfy the requirements.
    """

    return rejection_reason(
        record,
        cfg,
        now,
        location_match=location_match
    ) is None