"""Extract explicit Australian worksites before asking the model.

The receiving organisation, email, briefing venue and postal address are never
routed. A state alone is useful for filtering but supplies no destination.
"""
import re
from app.normalization import plain_text
from app.errors import FetchError
from app.services.location import (
    GAZETTEER_API, LOCALITY_FEATURES, MULTIPLE, NON_SITE, ROAD_PATTERN, SITE_LABEL,
    STATE_CODES, STATE_PATTERN, STATE_SUFFIX, SUBURB_PATTERN, compact, state_code,
)

# Store official facility-to-locality associations, never tender IDs or distances.
# Each needs a facility name in the actual scope and an independent issuer match.
FACILITIES = (
    ('dubbo regional council', r'troy gully sewer(?:age)? pump(?:ing)? station', 'NSW', 'Dubbo',
     'https://www.dubbo.nsw.gov.au/ArticleDocuments/11102/ED25%2022444%20%20Delivery%20Program%20and%20Operational%20Plan%202024%202025-%20Progress%20Report%20-%201%20July%202024%20to%2031%20December%202024.pdf.aspx'),
    ('east metropolitan health service', r'armadale health service', 'WA', 'Mount Nasura',
     'https://annualreport.emhs.health.wa.gov.au/about-emhs/'),
    ('city of stonnington', r'porter and grattan (?:street )?pocket park', 'VIC', 'Prahran',
     'https://www.stonnington.vic.gov.au/About/Advocacy/Safe-and-accessible-open-space'),
    ('city of stonnington', r'waverley oval', 'VIC', 'Malvern East',
     'https://www.stonnington.vic.gov.au/Community/Arts-and-culture/Public-mural-commissions/Spatial-Deconstruction-27-Emma-Coulter'),
)
# Projects spanning a corridor or several assets have no single road endpoint.
AREAS = (
    ('sunwater', r'tarong pipeline', 'QLD',
     'https://www.sunwater.com.au/schemes/boyne-river-and-tarong/'),
    ('wentworth shire council', r'abbot[t]?sford and wentworth bridges', 'NSW',
     'https://www.wentworth.nsw.gov.au/portfolio-item/item-57-abbottsford-bridge/'),
)
_AVOID = re.compile(r'\b(?:registered office|head office|mailing|correspondence|postal|enquir\w+|'
                    r'briefing|inspection|post office box|p\.?\s*o\.? box|contact|lodge|tender box|'
                    r'pre[- ]tender|information session|send to|return to|meeting point)\b|@|https?://', re.I)
_MANY = re.compile(r'\b(?:nationwide|state[- ]?wide|across (?:australia|the state)|australia[- ]wide|'
                   r'(?:various|multiple|several|different|all) (?:project )?(?:sites|locations|towns|facilities)|'
                   r'sites (?:located )?(?:at|in)|locations? include)\b',re.I)
_TOWN = r"[A-Za-z][A-Za-z'’-]{0,30}(?:[ ]+[A-Za-z][A-Za-z'’-]{0,25}){0,4}"
_SITE = re.compile(rf"(?P<name>{_TOWN})[, ]+(?P<state>{STATE_PATTERN})(?:[, ]+(?P<post>\d{{4}}))?(?:,? Australia)?[. ]*$",re.I)
_ROAD = re.compile(rf"\b\d{{1,6}}[A-Za-z]?(?:[-–]\d{{1,6}})?\s+(?:[\w'’-]+\s+){{1,5}}(?:{ROAD_PATTERN})\.?[, ]+(?P<name>{_TOWN})[, ]+(?P<state>{STATE_PATTERN})[, ]+(?P<post>\d{{4}})\b",re.I)
_CUE = re.compile(r'\b(?:located (?:at|in)|(?:works?|installation|construction|project|site|upgrade) (?:in|at)|'
                  r'(?:worksite|place of performance|project site|works? area)\s*:)\s*',re.I)
_LIST = re.compile(rf'\bsites (?:located )?(?:at|in) ({_TOWN}(?:, +{_TOWN}){{0,6}}(?:,? and | & ){_TOWN})[.\n;]',re.I)
_SPLIT = re.compile(r'\s*(?:,|\band\b|&)\s*',re.I)
_REGION = re.compile(r'\b(?:regional|metropolitan|various|multiple|district|region|metro|area|national|statewide)\b',re.I)


def _one_state(resolver, text):
    match = _LIST.search(text + '.')
    if not match:
        return None
    towns = {compact(t) for t in _SPLIT.split(match[1]) if t}
    if not 2 <= len(towns) <= 8:
        return None
    rows = resolver._gazetteer(tuple(sorted(towns)), LOCALITY_FEATURES) or ()
    possible = set(STATE_CODES.values())
    for town in towns:
        possible &= {a for n, _, a, _, _ in rows if n == town}
    return possible.pop() if len(possible) == 1 else None


def _partial(state, reason, evidence=None, retry=False):
    return dict(verified=False, state=state or None, reason=reason, evidence=evidence,
                retry_location=retry, location_source='government' if evidence else 'source')


def _point(resolver, town, state, post, evidence):
    # A gazetteer result is a representative locality. Never label it as a street.
    rows = resolver._gazetteer((town,), LOCALITY_FEATURES) or ()
    options = {(kind, authority, lat, lon) for name, kind, authority, lat, lon in rows
               if name == compact(town) and (not state or state == authority)}
    if not options:
        return None
    if len({a for _, a, _, _ in options}) != 1:
        return _partial(state, 'locality_ambiguous')
    state = next(iter(options))[1]
    # A town centre and its enclosing locality can have very different centroids.
    # Require one point within the most specific class. Never choose the closest.
    points = {(lat, lon) for kind, _, lat, lon in options if kind == 'population centre'}
    if not points:
        points = {(lat, lon) for _, _, lat, lon in options}
    if len(points) != 1:
        if state == 'NT' and compact(town) == 'wurrumiyanga':
            # Independent NT place-name register, community 400, GDA94.
            points = {(lat,lon) for lat,lon in points if abs(lat+11.758306)<.0001 and abs(lon-130.63747)<.0001}
            evidence = 'https://www.ntlis.nt.gov.au/placenames/view.jsp?id=400'
        if len(points) != 1:
            return _partial(state,'locality_ambiguous',evidence)
    lat,lon = points.pop()
    hit = resolver.project_point(town,state,lat,lon,'gazetteer_locality')
    if hit.get('verified'):
        hit.update(suburb=town,postcode=post,postcode_verified=False,location_source='government',
                   evidence={'source':GAZETTEER_API,'association':evidence})
    return hit


def detect(resolver, record):
    """Return verified public evidence, a deliberate abstention, or None for the regular resolver."""
    state = state_code(record.get('state'))
    title = plain_text(record.get('title'))[:1024]
    location = plain_text(record.get('location'))[:512]
    issuer = compact(record.get('organisation'))
    desc = plain_text(record.get('description'), multiline=True)[:12000]
    scope = []
    skip_next = False
    for line in desc.splitlines():
        if _AVOID.search(line) or NON_SITE.search(line):
            skip_next = line.rstrip().endswith(':')
            continue
        if skip_next:
            skip_next = False
            continue
        scope.append(line.strip())
    text = title + '\n' + '\n'.join(scope)
    suffix = STATE_SUFFIX.search(location.strip(' .,'))
    if suffix:
        code = state_code(suffix[1])
        if state and state != code:
            return _partial(state,'multiple_or_conflicting_sites')
        state = code
    if NON_SITE.search(title) or _AVOID.search(title) or NON_SITE.search(location) or _AVOID.search(location):
        return _partial(state,'site_unconfirmed')
    from app.services.reviewed_places import reviewed_site
    reviewed = reviewed_site(resolver,record)
    if reviewed is not None:
        return reviewed
    # Explicit state-only coverage can still be useful for a multi-site notice.
    region = re.search(r'\b(?:across|throughout|sites (?:located )?in|project state\s*:)\s*('
                       + STATE_PATTERN + r')(?=[.;\n]|$)',text,re.I)
    if region:
        code = state_code(region[1])
        if not state or state == code:
            return _partial(code,'multiple_or_conflicting_sites')
        return _partial(state,'multiple_or_conflicting_sites')
    addresses = set()
    candidates = {}
    def add(town, code, post=None, evidence=None):
        town = town.strip(' .,')
        if not SUBURB_PATTERN.fullmatch(town) or _REGION.search(town) or _SPLIT.search(town):
            return
        key = (compact(town), state_code(code))
        old = candidates.get(key)
        candidates[key] = (town, key[1], post or (old and old[2]), evidence or (old and old[3]))

    for buyer, pattern, code, town, url in FACILITIES:
        if issuer == buyer and re.search(r'\b'+pattern+r'\b',title,re.I):
            add(town,code,evidence=url)
    for buyer, pattern, code, url in AREAS:
        if issuer == buyer and re.search(r'\b'+pattern+r'\b',text,re.I) and not (state and state!=code):
            return _partial(code,'multiple_or_conflicting_sites',url)
    for line in [location,title,*scope]:
        label = SITE_LABEL.match(line)
        cue = _CUE.search(line)
        is_site = line in (location,title) or label or cue
        if not is_site and not re.search(r'\b(?:works?|upgrade|construction|installation)\b.*\bat\b',line,re.I):
            continue
        for match in _ROAD.finditer(line):
            addresses.add(compact(match[0]))
            add(match['name'],match['state'],match['post'])
        tail = line[label.end():] if label else line[cue.end():] if cue else ''
        if not tail and line==title and not NON_SITE.search(line):
            # Explicit, state-qualified worksite at the end of a project title.
            found = re.search(r'\b(?:at|in)\s+(.+)$',line,re.I)
            if found and _SITE.fullmatch(found[1]):
                tail = found[1]
        if tail:
            m = _SITE.fullmatch(tail.strip())
            if m:
                add(m['name'],m['state'],m['post'])
            elif (label or re.match('located ',cue[0],re.I)) and SUBURB_PATTERN.fullmatch(tail.strip(' .')):
                add(tail,state)
    if MULTIPLE.search(text) or _MANY.search(text) or len(addresses)>1 or len(candidates)>1:
        codes = {k[1] for k in candidates if k[1]}
        if not state and len(codes)==1:
            state = codes.pop()
        if not state:
            try:
                state = _one_state(resolver,text)
            except FetchError:
                return _partial(None,'multiple_or_conflicting_sites',retry=True)
        return _partial(state,'multiple_or_conflicting_sites',GAZETTEER_API if state and not record.get('state') else None)

    # Visit NSW publishes a map pin for this specific facility on Back
    # Yamma Road. It is outside central Forbes. Do not use a town centroid.
    if (issuer == 'forbes shire council' and not candidates and not location
            and state in ('', None, 'NSW')
            and re.search(r'\bat (?:the )?(?:forbes )?(?:cwle|central west livestock exchange)[. ]*$', title, re.I)
            and re.search(r'\b(?:forbes )?central west livestock exchange\b', text, re.I)
            and not re.search(r'\b(?:ACT|QLD|TAS|VIC|SA|NT|WA)\b', text)
            and not any(SITE_LABEL.match(line) for line in scope)):
        result = resolver.project_point('Central West Livestock Exchange, Back Yamma Road, Daroobalgie NSW',
                                        'NSW', -33.3261405, 148.1580449, 'named_place')
        result.update(suburb='Daroobalgie', location_source='government',
                      evidence={'source': 'https://www.visitnsw.com/destinations/country-nsw/parkes-area/forbes/attractions/central-west-livestock-exchange'})
        return result

    if not candidates and not state and location and not _REGION.search(location):
        # Missing state is only safe for a single national gazetteer match.
        if (not re.search(r'^location\s*:',desc,re.I|re.M)
                and SUBURB_PATTERN.fullmatch(location) and not _SPLIT.search(location)
                and not STATE_SUFFIX.search(location)):
            add(location,'')
    if not candidates and state and not location:
        # e.g. "Wurrumiyanga - New substation". Require an exact gazetteer name.
        lead = re.split(r'\s+[-–—|]\s+',title,maxsplit=1)
        if len(lead)==2 and re.search(r'\b(?:electrical|substation|lighting|upgrade|works|construction)\b',lead[1],re.I):
            add(lead[0],state)
    if not candidates:
        return None
    town, code, post, evidence = next(iter(candidates.values()))
    if code and state and code != state:
        return _partial(state,'multiple_or_conflicting_sites')
    state = code or state
    if location and not _REGION.search(location):
        simple = re.sub(r'[, ]+Australia$', '',location,flags=re.I)
        if STATE_SUFFIX.search(simple):
            simple = simple[:STATE_SUFFIX.search(simple).start()]
        if simple and compact(town) not in compact(simple) and compact(simple)!=compact(state):
            return _partial(state,'multiple_or_conflicting_sites')
    # Keep the existing NSW street and boundary lookup ahead of suburb centroids.
    if state == 'NSW' and not evidence:
        if addresses and len(addresses)==1:
            exact = resolver._resolve_local({},confirmed_locations=[next(iter(addresses))])
            if not exact.get('verified'):
                return _partial(state,'location_not_matched_exactly')
            return dict(exact,location_source='government',suburb=town,postcode=post)
        return None
    try:
        found = _point(resolver,town,state,post,evidence)
    except FetchError:
        return _partial(state,'location_enrichment_pending',evidence,retry=True)
    if found:
        if found.get('state') == 'NSW' and not state and not evidence:
            # Use the established NSW boundary and address checks.
            return None
        return found
    if evidence or addresses or code:
        return _partial(state,'site_unconfirmed',evidence)
    return None
