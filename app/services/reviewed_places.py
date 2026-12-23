"""Reviewed project-place associations. No feed IDs, buyer addresses or distances.

Locality points adapted from GeoNames AU (2026-12-23), CC BY 4.0.
See docs/ROUTE_COVERAGE.md for scope, attribution and limitations.
"""
import re
from app.services.location import compact, state_code, SITE_LABEL, NON_SITE, MULTIPLE
from app.normalization import plain_text

DEFENCE = 'department of defence - dsrg'
# Issuer, title expression, jurisdiction, locality, GeoNames ID, lat, lon.
# These are travel estimates to localities, never building or entry coordinates.
SITES = (
    ('building tasmania',r'elphin sports centre','TAS','Launceston',2160517,-41.43876,147.13467),
    ('alpine resorts victoria',r'm(?:oun)?t\.? buller','VIC','Mount Buller',6930744,-37.14595,146.43694),
    ('blayney shire council',r'centrepoint (?:battery|sport|leisure)','NSW','Blayney',2175338,-33.53233,149.25367),
    (DEFENCE,r'raaf base richmond','NSW','Richmond',2151650,-33.59956,150.75142),
    (DEFENCE,r'rockdale (?:training|multi.user) depot','NSW','Rockdale',2151443,-33.95,151.13333),
    (DEFENCE,r'lavarack barracks','QLD','Murray',8347676,-19.31803,146.79494),
    (DEFENCE,r'raaf (?:base )?pearce','WA','Bullsbrook',2075462,-31.66905,115.9999),
    (DEFENCE,r'hawthorn depot','VIC','Hawthorn',2163782,-37.81992,145.0358),
    (DEFENCE,r'fishermans bend','VIC','Port Melbourne',2152658,-37.83961,144.94228),
    (DEFENCE,r'proof (?:&|and) experimental establishment.*?,\s*sa$','SA','Port Wakefield',2063024,-34.1848,138.14531),
    ('city of vincent',r'(?:sullivan logistics stadium|leederville oval)','WA','Leederville',8335008,-31.93628,115.8419),
    ('townsville city council',r'riverside green district park','QLD','Douglas',8348255,-19.32394,146.75234),
    ('muswellbrook shire council',r'muswellbrook town centre car\s*park','NSW','Muswellbrook',2156034,-32.26118,150.89009),
    ('livingstone shire council',r'stevenson park redevelopment','QLD','Yeppoon',2142316,-23.12683,150.74406),
    ('dubbo regional council',r'western plains cultural centre','NSW','Dubbo',2168305,-32.24295,148.60484),
    ('forbes shire council',r'forbes (?:stp|sewage treatment plant)','NSW','Forbes',2166368,-33.38436,148.0076),
    ('banana shire council',r'theodore showground','QLD','Theodore',2146901,-24.94599,150.07419),
    ('whitsunday regional council',r'whitsunday coast airport','QLD','Gunyarra',6301301,-20.495,148.55222),
    ('department of parliamentary services',r'australian parliament house','ACT','Capital Hill',13731692,-35.30806,149.12444),
)
# Scope or jurisdiction only. Neither a street nor an arbitrary town centre is
# a valid proxy for a network, supplier panel, corridor or group of facilities.
AREAS = (
    ('blackall-tambo regional council',r'pre-qualified suppliers.*trade services','QLD'),
    ('department of transport and main roads-central qld',r'bruce highway.*bajool','QLD'),
    ('tamworth regional council',r'tamworth effluent reuse farm','NSW'),
    ('torres shire council',r'preferred supplier.*scheduled maintenance','QLD'),
    ('urban utilities',r'luggage point and oxley creek','QLD'),
    ('department of transport and main roads - prs',r'long distance passenger rail.*north coast line','QLD'),
    ('lismore city council',r'mobile library for rtrl','NSW'),
    ('noosa council',r'fire (?:&|and) electrical protection services','QLD'),
    ('australian maritime safety authority',r'port walcott','WA'),
    ('national capital authority',r'central basin.*lake burley griffin','ACT'),
    (DEFENCE,r'fleet base west and henderson','WA'),
    (DEFENCE,r'liverpool military area','NSW'),
    ('western power',r'system strength services for the north country','WA'),
    ('douglas shire council',r'rex (?:creek )?intake','QLD'),
    ('walga',r'electricity.*western australia','WA'),
    ('broken hill city council',r'broken hill solar integration','NSW'),
    ('mount barker district council',r'three council sites within mount barker','SA'),
    ('townsville city council',r'lansdown eco-industrial precinct','QLD'),
)
_MULTI = re.compile(r'\b(?:(?:various|multiple|several|two|three|different|all|\d+) (?:project )?(?:sites|locations|towns|suburbs|campuses)|nationwide|state[- ]?wide|across australia|sites (?:located )?(?:in|at)|site [ab12]\s*[:–-])\b',re.I)
_OTHER = re.compile(r'\b(?:head office|mailing|enquiries|tender box|registered office|postal|contact|lodge|meeting point|briefing|inspection|delivery address)\b|@|https?://',re.I)
_STATE = re.compile(r'\b(?:NSW|NT|VIC|WA|ACT|QLD|SA|TAS)\b')
_TAIL = re.compile(r'[,–-]\s*(NSW|NT|VIC|WA|ACT|QLD|SA|TAS)\s*\.?$',re.I)


def reviewed_site(resolver, record):
    issuer = compact(record.get('organisation'))
    title = plain_text(record.get('title'))[:1024]
    location = plain_text(record.get('location')).strip(' ,.;')
    desc = plain_text(record.get('description'), multiline=True)[:12000]
    state = state_code(record.get('state'))
    if not title or _OTHER.search(title) or NON_SITE.search(title):
        return None
    lines = [line.strip() for line in desc.splitlines() if not (_OTHER.search(line) or NON_SITE.search(line))]
    scope = ' '.join([title]+lines)
    if _OTHER.search(location) or NON_SITE.search(location):
        return None
    # A refresh may see the exact locality that an earlier review produced.
    # Compare it only after independently matching the issuer and project title.
    location_code = state_code(location)
    locality = location and location_code not in ('ACT','NSW','NT','QLD','SA','TAS','VIC','WA')
    if any(SITE_LABEL.match(line) for line in lines):
        return None
    codes = {c for c in (state, None if locality else location_code) if c}
    suffix = _TAIL.search(title)
    if suffix:
        codes.add(suffix[1].upper())
    matches = []
    for buyer, pattern, code, town, gid, lat, lon in SITES:
        if buyer != issuer:
            continue
        signal = title
        if gid == 13731692:
            # Require the specified destination, not just the department.
            signal = scope if re.search(r'\bat (?:the )?australian parliament house\b',scope,re.I) else ''
        if re.search(r'\b(?:'+pattern+r')\b', signal, re.I):
            codes.add(code)
            matches.append((code,town,gid,lat,lon))
    if locality:
        if len(matches) != 1:
            return None
        expected_state, expected_town = matches[0][:2]
        if compact(location) != compact(f'{expected_town} {expected_state}'):
            return None
    areas = {code for buyer, pattern, code in AREAS if issuer == buyer and re.search(pattern, scope, re.I)}
    if not (matches or areas):
        return None
    codes.update(areas)
    codes.update(_STATE.findall(scope))
    if len(codes) != 1 or len(matches)>1:
        return dict(verified=False,reason='multiple_or_conflicting_sites',state=state or None,location_source='source')
    code = next(iter(codes))
    if areas or MULTIPLE.search(scope) or _MULTI.search(scope) or re.search(
            r'\b(?:works|projects) (?:in|at) [^.;]+ (?:and|&) [A-Z]',scope):
        return dict(verified=False,state=code,reason='multiple_or_conflicting_sites',location_source='source')
    _,town,gid,lat,lon = matches[0]
    # Reject contradictory explicit scope or geographically separate works.
    if re.search(r'\b(?:also at|second site|another site|alternative site|off.site works|relocation to)\b',scope,re.I):
        return dict(verified=False,state=code,reason='multiple_or_conflicting_sites',location_source='source')
    if re.search(r'\b(?:located (?:in|at)|project site|place of performance)\s*:?\s*',scope,re.I):
        # An explicit location can contradict a historical facility association.
        if gid != 6301301 or not re.search(r'located at Proserpine, Queensland',scope,re.I):
            return None
    if re.search(r'\b(?:and|&)\s+(?:[A-Z][\w-]*\s+){1,4}(?:Barracks|Depot|Airport|Base|Showground|Stadium)\b',title):
        return dict(verified=False,state=code,reason='multiple_or_conflicting_sites',location_source='source')
    hit = resolver.project_point(f'{town} {code}',code,lat,lon,'gazetteer_locality')
    if hit.get('verified'):
        hit.update(suburb=town,location_source='geonames',evidence={
            'source':f'https://www.geonames.org/{gid}/','basis':'representative locality or venue',
            'licence':'GeoNames CC BY 4.0','scope':'issuer and named project'})
    return hit
