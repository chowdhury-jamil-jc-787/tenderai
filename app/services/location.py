"""Conservative Australian project geocoding using public government data.

Gazetteer points are representative locations, not surveyed work footprints.
Named places are assessed using conservative locality bounds, never a nearest
name match or the issuing organisation's office address. Gemini may identify
a candidate in public tender text. A reviewed facility may also use a documented GeoNames locality estimate. Driving routes are requested separately for display.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

from app.config import Source
from app.errors import FetchError
from app.http import FeedClient
from app.normalization import plain_text
from app.services.gemini_location import GeminiLocationService

log = logging.getLogger(__name__)

ADDRESS_API = 'https://mapsq.six.nsw.gov.au/services/public/Address_Location'
SUBURB_API = ('https://portal.spatial.nsw.gov.au/server/rest/services/'
              'NSW_Administrative_Boundaries_Theme/FeatureServer/2/query')
GAZETTEER_API = ('https://services.ga.gov.au/gis/rest/services/'
                 'Composite_Gazetteer_of_Australia/MapServer/0/query')
GEO_SOURCE = Source(id='nsw_geo', name='NSW Spatial Services', format='json',
                    website='https://www.nsw.gov.au', url=SUBURB_API,
                    allowed_hosts=('mapsq.six.nsw.gov.au', 'portal.spatial.nsw.gov.au',
                                   'services.ga.gov.au'),
                    attribution='NSW Spatial Services; Geoscience Australia')

ROAD_TYPES = {
    'rd': 'road', 'st': 'street', 'ave': 'avenue', 'dr': 'drive',
    'ct': 'court', 'pl': 'place', 'ln': 'lane', 'cres': 'crescent',
    'cr': 'crescent', 'cct': 'circuit', 'pde': 'parade',
    'hwy': 'highway', 'tce': 'terrace', 'bvd': 'boulevard',
    'cl': 'close', 'wy': 'way',
}
ROAD_TYPES.update({v: v for v in tuple(ROAD_TYPES.values())})
ROAD_PATTERN = '|'.join(sorted(ROAD_TYPES, key=len, reverse=True))
STATE_PATTERN = r'NSW|New South Wales|VIC|Victoria|QLD|Queensland|SA|South Australia|WA|Western Australia|TAS|Tasmania|NT|Northern Territory|ACT|Australian Capital Territory'
STATE_CODES = {'new south wales':'NSW', 'victoria':'VIC', 'queensland':'QLD',
               'south australia':'SA', 'western australia':'WA', 'tasmania':'TAS',
               'northern territory':'NT', 'australian capital territory':'ACT'}
STATE_SUFFIX = re.compile(rf'(?:^|[,\s]+)({STATE_PATTERN})(?:[,\s]+(\d{{4}}))?$', re.I)
ADDRESS_PATTERN = re.compile(
    rf'^(?P<number>\d+[a-z]?(?:\s*[-–]\s*\d+[a-z]?)?)\s+'
    rf'(?P<road>[\w .\'-]+?)\s+(?P<type>{ROAD_PATTERN})\.?[,\s]+'
    r'(?P<suburb>[A-Za-z][A-Za-z .\'-]{0,79})$', re.I)
SUBURB_PATTERN = re.compile(r"[A-Za-z][A-Za-z .'-]{0,39}")
UNIT_PREFIX = re.compile(r'^(?:(?:unit|suite|shop|lot)\s+[\w-]+\s*[,/]\s*|\d+[a-z]?\s*/\s*)', re.I)
SITE_LABEL = re.compile(r'^(?:project|site|work(?:s)?)\s+(?:location|address)\s*:\s*', re.I)
GENERIC_LOCATION = re.compile(r'^location\s*:\s*(.+)$', re.I | re.M)
SITE_CUE = re.compile(r'\b(?:located\s+(?:at|in)|works?\s+(?:at|in)|project\s+(?:at|in)|site\s+(?:at|in))\s+', re.I)
TITLE_CUE = re.compile(r'\b(?:at|in)\s+', re.I)
MULTIPLE = re.compile(r'\b(?:multiple\s+(?:sites|locations)|various\s+(?:sites|locations)|across\s+(?:\d+|all|several|multiple|various)\s+(?:sites|locations)|site\s+[AB12]\s*[:–-])', re.I)
NON_SITE = re.compile(r'\b(?:briefing|meeting|site inspection|mandatory inspection|contact|enquiries|submissions?|delivery address|office address|postal address)\b', re.I)
END_STATE = re.compile(r'\b(?:NSW|New South Wales)\b(?:[,\s]+\d{4})?', re.I)


# Only recognize named facilities in the project title, not in an issuer,
# contact address, briefing or arbitrary mention in the description.
FACILITY_SUFFIX = r'(?:park|reserve|oval|showground|playground|sports ground)'
FACILITY_NAME = re.compile(rf"[A-Za-z][A-Za-z0-9 .’'\-]{{0,75}}\s+{FACILITY_SUFFIX}", re.I)
TENDER_PREFIX = re.compile(r'^(?:(?:RFT|RFQ|EOI|TENDER|CN|Q|TCW)\s*[-:]?\s*\d[\w./-]*\s*[-:–—]?\s*|\d[\w./-]*\s*[-:–—]\s*)+', re.I)
WORK_SUFFIX = re.compile(r'\s+(?:lighting|electrical|redevelopment|upgrade(?:s)?|renewal|refurbishment|maintenance|construction|improvement(?:s)?|demolition|works?)\b', re.I)
SITE_SPLIT = re.compile(r'\s*(?:&|\band\b|;|\+)\s*', re.I)
PARK_FEATURES = frozenset({'park', 'reserve', 'recreation reserve', 'recreation ground',
                           'sports ground', 'showground', 'playground', 'oval'})
LOCALITY_FEATURES = frozenset({'locality', 'population centre', 'suburb'})
# Reviewed, issuer-scoped facility aliases. These are official published
# site/locality associations, not tender IDs or hard-coded distances.
# The council name is only a disambiguation key; it is never geocoded.
REVIEWED_FACILITIES = {
    ('inner west council', 'enmore park'): {
        'names': ('enmore park',),
        'localities': (('marrickville', '2204'),),
        'source': 'https://www.innerwest.nsw.gov.au/marrickville-parks/enmore-park',
    },
    ('inner west council', 'gadigal reserve'): {
        'names': ('gadigal reserve', 'cadigal reserve'),
        'localities': (('summer hill', '2130'), ('lewisham', '2049')),
        'source': 'https://yoursay.innerwest.nsw.gov.au/greenway/view-updated-designs',
    },
}
REVIEWED_FACILITIES[('inner west council', 'cadigal reserve')] = REVIEWED_FACILITIES[('inner west council', 'gadigal reserve')]


@dataclass(frozen=True)
class Site:
    state: str
    suburb: str
    postcode: str | None = None
    number: str | None = None
    road: str | None = None
    road_type: str | None = None

    @property
    def label(self):
        street = f'{self.number} {self.road} {self.road_type.title()}, ' if self.number else ''
        return f'{street}{self.suburb.title()} {self.state}' + (f' {self.postcode}' if self.postcode else '')


def compact(value):
    return ' '.join(str(value or '').split()).casefold()


def state_code(value):
    key = compact(value)
    return STATE_CODES.get(key, key.upper())


def coordinate(lat, lon):
    if isinstance(lat, bool) or isinstance(lon, bool):
        raise ValueError('Invalid coordinates')
    lat, lon = float(lat), float(lon)
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError('Invalid coordinates')
    return lat, lon


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1 = coordinate(lat1, lon1)
    lat2, lon2 = coordinate(lat2, lon2)
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2-p1, math.radians(lon2-lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def parse_site(value, state_hint=None):
    text = plain_text(value).strip(' ,.;')
    text = re.sub(r'[,\s]+Australia$', '', text, flags=re.I).strip(' ,')
    match = STATE_SUFFIX.search(text)
    state, postcode = state_code(state_hint), None
    if match:
        explicit = state_code(match[1])
        if state and state != explicit:
            return None
        state, postcode = explicit, match[2]
        text = text[:match.start()].strip(' ,')
    else:
        post = re.search(r'\s+(\d{4})$', text)
        if post:
            postcode, text = post[1], text[:post.start()].strip(' ,')
    if state != 'NSW':
        return None
    text = UNIT_PREFIX.sub('', text)
    addr = ADDRESS_PATTERN.fullmatch(text)
    if addr:
        return Site(state, compact(addr['suburb']), postcode,
                    re.sub(r'\s*[-–]\s*', '-', addr['number']).upper(),
                    compact(addr['road']), ROAD_TYPES[addr['type'].lower()])
    if SUBURB_PATTERN.fullmatch(text):
        return Site(state, compact(text), postcode)
    return None


def site_candidates(record):
    """Only explicit location fields or explicit project-location phrases."""
    found = []
    state_hint = record.get('state')
    title = plain_text(record.get('title'))
    description = plain_text(record.get('description'), multiline=True)
    location = record.get('location')
    # Generic Location labels in RSS descriptions may refer to briefings.
    raw_fields = (record.get('raw_payload') or {}).get('fields') or {}
    generic_only = any(compact(m[1]) == compact(location)
                       for m in GENERIC_LOCATION.finditer(description))
    if location and (not generic_only or (isinstance(raw_fields, dict) and raw_fields.get('location'))):
        site = parse_site(location, state_hint)
        if site:
            found.append(site)
    for text, cues in [(title, TITLE_CUE), *((line, SITE_CUE) for line in description.splitlines())]:
        if NON_SITE.search(text):
            continue
        label = SITE_LABEL.match(text)
        tails = [text[label.end():]] if label else [text[m.end():] for m in cues.finditer(text)]
        for tail in tails:
            # Stop at the first explicit state/postcode, never at a timezone.
            end = END_STATE.search(tail)
            if end:
                site = parse_site(tail[:end.end()])
                if site:
                    found.append(site)
            elif label:
                site = parse_site(tail, state_hint)
                if site:
                    found.append(site)
    # Keep distinct evidence, but prefer a precise address to its own suburb.
    found = list(dict.fromkeys(found))
    return [s for s in found if s.number or not any(
        p.number and p.suburb == s.suburb and (not s.postcode or s.postcode == p.postcode)
        for p in found)]


def facility_candidates(record):
    """Extract every facility in a supported project-title form."""
    title = plain_text(record.get('title')).strip()
    if NON_SITE.search(title) or MULTIPLE.search(title):
        return []
    title = TENDER_PREFIX.sub('', title).strip()

    def parse(value):
        work = WORK_SUFFIX.search(value)
        head = value[:work.start()] if work else value
        head = head.strip(' ,:;-')
        state = STATE_SUFFIX.search(head)
        if state:
            if state_code(state[1]) != 'NSW':
                return []
            head = head[:state.start()].strip(' ,')
        parts = [x.strip(' ,:;-') for x in SITE_SPLIT.split(head)]
        if not 1 <= len(parts) <= 6 or any(not FACILITY_NAME.fullmatch(x) for x in parts):
            return []
        return list(dict.fromkeys(compact(x) for x in parts))

    # Prefer the entire leading list: a trailing "at" clause must not
    # replace a two-site project with a single facility.
    result = parse(title)
    if result:
        return result
    cues = list(TITLE_CUE.finditer(title))
    if cues:
        prefix = title[:cues[0].start()]
        if (WORK_SUFFIX.search(' ' + prefix) and
                not re.search(rf'\b{FACILITY_SUFFIX}\b', prefix, re.I)):
            return parse(title[cues[0].end():])
    return []


def unqualified_locality(record):
    """Only exact, explicit location values or project phrases, not free text guesses."""
    values = []
    description = plain_text(record.get('description'), multiline=True)
    location = record.get('location')
    raw_fields = (record.get('raw_payload') or {}).get('fields') or {}
    generic_only = any(compact(m[1]) == compact(location)
                       for m in GENERIC_LOCATION.finditer(description))
    if location and (not generic_only or (isinstance(raw_fields, dict) and raw_fields.get('location'))):
        values.append(plain_text(location))
    for text, cues in [(plain_text(record.get('title')), TITLE_CUE),
                       *((line, SITE_CUE) for line in description.splitlines())]:
        if NON_SITE.search(text):
            continue
        label = SITE_LABEL.match(text)
        values.extend([text[label.end():]] if label else [text[m.end():] for m in cues.finditer(text)])
    candidates = []
    for value in values:
        name = value.strip(' ,.;')
        # A state-qualified address/suburb is handled by the original path.
        if not STATE_SUFFIX.search(name) and SUBURB_PATTERN.fullmatch(name) and not FACILITY_NAME.fullmatch(name):
            candidates.append(compact(name))
    unique = list(dict.fromkeys(candidates))
    return unique[0] if len(unique) == 1 else None


def verified_site_fields(match):
    """Return one verified point for the tender columns or ORSRoutesService.

    An unresolved or multi-site result has no single driving destination.
    No office distance is returned here. Keep this projection separate from
    caller-owned manual overrides and the cached lookup response.
    """
    if not isinstance(match, dict) or match.get('verified') is not True:
        return None
    sites = match.get('sites')
    if not isinstance(sites, (tuple, list)) or len(sites) != 1:
        return None
    site = sites[0]
    state = state_code(match.get('state'))
    if (not isinstance(site, dict) or state not in STATE_CODES.values()
            or site.get('precision') == 'multiple'
            or compact(match.get('country')) not in ('au', 'aus', 'australia')):
        return None
    try:
        lat, lon = coordinate(site.get('latitude'), site.get('longitude'))
    except (ValueError, TypeError, OverflowError):
        return None
    if not (-45 <= lat <= -9 and 110 <= lon <= 155):
        return None
    return {
        'location_verified': True, 'state': state, 'country': 'Australia',
        'latitude': lat, 'longitude': lon, 'location_precision': site.get('precision'),
        'location': match.get('location') or site.get('location'),
        'suburb': match.get('suburb'), 'postcode': match.get('postcode'),
        'location_source': 'manual' if match.get('manual') else match.get('location_source'),
        'location_input_hash': match.get('location_input_hash'),
    }


class LocationResolver:
    """One resolver per collection. An injected Gemini service is caller-owned."""

    def __init__(self, cfg, client=None, *, gemini=None, deadline=None):
        self.cfg = cfg
        self.client = client if client is not None else FeedClient(cfg, GEO_SOURCE)
        self.owns_client = client is None
        self.cache = {}
        self.extents = {}
        self.gazetteer_cache = {}
        self.point_suburb_cache = {}
        self._base = None
        self.gemini = gemini
        self._owns_gemini = False
        self.deadline = deadline if deadline is not None else getattr(self.client, 'deadline', None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            if self._owns_gemini:
                self.gemini.close()
        finally:
            if self.owns_client:
                self.client.__exit__(*args)

    def _json(self, endpoint, params):
        response = self.client.get(endpoint + '?' + urlencode(params), 'application/json')
        try:
            result = json.loads(response.body)
            if not isinstance(result, dict) or 'error' in result:
                raise ValueError()
            return result
        except (ValueError, TypeError):
            raise FetchError('Government location API returned an invalid response') from None

    def _address(self, site):
        params = {'houseNumber': site.number, 'roadName': site.road,
                  'roadType': site.road_type, 'suburb': site.suburb, 'projection':'EPSG:4326'}
        if site.postcode:
            params['postCode'] = site.postcode
        response = self._json(ADDRESS_API, params).get('addressResult')
        if not isinstance(response, dict) or response.get('errMsg'):
            raise FetchError('NSW address API returned a service error')
        rows = response.get('addresses')
        if not isinstance(rows, list):
            raise FetchError('NSW address API response is missing address records')
        points = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if (compact(row.get('houseNumberString')).replace(' ', '').replace('–', '-') != compact(site.number).replace(' ', '')
                    or compact(row.get('roadSuffix'))
                    or compact(row.get('roadName')) != site.road
                    or ROAD_TYPES.get(compact(row.get('roadType'))) != site.road_type
                    or compact(row.get('suburbName')) != site.suburb
                    or (site.postcode and str(row.get('postCode')) != site.postcode)):
                continue
            point = row.get('addressPoint') or {}
            if not isinstance(point, dict) or point.get('coordRefSys') not in {'EPSG:4326','EPSG:4283'}:
                continue
            try:
                points.add(coordinate(point['centreY'], point['centreX']))
            except (KeyError, TypeError, ValueError):
                continue
        if len(points) != 1:
            return None
        lat, lon = points.pop()
        return (lat, lon, 0.0, 'address')

    def _suburb(self, site):
        # Exact name and state; escape SQL string literals for ArcGIS.
        name = site.suburb.upper().replace("'", "''")
        where = f"UPPER(suburbname) = '{name}' AND state = 2"
        if site.postcode:
            where += f' AND postcode = {int(site.postcode)}'
        # ArcGIS extent-only responses do not always include a count.
        # Request both explicitly; fall back to independent queries when
        # a deployment returns only one of the requested values.
        params = {'where': where, 'f': 'json'}
        result = self._json(SUBURB_API, {
            **params, 'returnCountOnly': 'true',
            'returnExtentOnly': 'true', 'outSR': 4326,
        })
        count = result.get('count')
        if count is None:
            count_result = self._json(SUBURB_API, {
                **params, 'returnCountOnly': 'true',
            })
            count = count_result.get('count')
        if type(count) is not int or count < 0:
            raise FetchError('NSW suburb API returned no valid count for returnCountOnly=true')
        if count != 1:
            log.info('NSW suburb lookup %s: expected one boundary, got %d', site.label, count)
            return None
        extent = result.get('extent')
        if not extent:
            result = self._json(SUBURB_API, {
                **params, 'returnExtentOnly': 'true', 'outSR': 4326,
            })
            # Reject conflicting counts rather than using ambiguous bounds.
            if 'count' in result and result['count'] != 1:
                return None
            extent = result.get('extent')
        if not isinstance(extent, dict):
            raise FetchError('NSW suburb API response is missing geographic bounds')
        try:
            sr = extent.get('spatialReference') or result.get('spatialReference') or {}
            if not isinstance(sr, dict) or not ({sr.get('wkid'), sr.get('latestWkid')} & {4326, 4283}):
                raise ValueError()
            ymin, xmin = coordinate(extent['ymin'], extent['xmin'])
            ymax, xmax = coordinate(extent['ymax'], extent['xmax'])
            if ymin > ymax or xmin > xmax or xmax-xmin > 180:
                raise ValueError()
        except (KeyError, TypeError, ValueError, OverflowError):
            raise FetchError('NSW suburb API returned invalid geographic bounds') from None
        self.extents[site] = (ymin, xmin, ymax, xmax)
        lat, lon = (ymin+ymax)/2, (xmin+xmax)/2
        # Conservative upper bound to every point in the bounding box.
        uncertainty = 6371.0088 * math.radians((ymax-ymin + xmax-xmin)/2)
        return (lat, lon, uncertainty, 'suburb')

    def lookup(self, site):
        if site not in self.cache:
            self.cache[site] = self._address(site) if site.number else self._suburb(site)
        return self.cache[site]

    def _gazetteer(self, names, feature_types):
        """Exact-name search across all Australia; never select by distance."""
        names = tuple(sorted({compact(x) for x in names}))
        types = tuple(sorted(feature_types))
        key = (names, types)
        if key not in self.gazetteer_cache:
            def sql_list(values):
                return ','.join("'" + value.upper().replace("'", "''") + "'" for value in values)
            result = self._json(GAZETTEER_API, {
                'where': f'UPPER(name) IN ({sql_list(names)})',
                'outFields': 'name,feature,authority,latitude,longitude',
                'returnGeometry': 'false', 'f': 'json',
            })
            features = result.get('features')
            if not isinstance(features, list):
                raise FetchError('National gazetteer response is missing features')
            if result.get('exceededTransferLimit') is True:
                self.gazetteer_cache[key] = None
                return None
            points = set()
            for feature in features:
                attrs = feature.get('attributes') if isinstance(feature, dict) else None
                if not isinstance(attrs, dict):
                    raise FetchError('National gazetteer returned invalid attributes')
                name, kind = compact(attrs.get('name')), compact(attrs.get('feature'))
                if name not in names or kind not in types:
                    continue
                authority = state_code(attrs.get('authority'))
                try:
                    lat, lon = coordinate(attrs['latitude'], attrs['longitude'])
                except (KeyError, ValueError, TypeError, OverflowError):
                    # A malformed relevant result may be an alternative match.
                    self.gazetteer_cache[key] = None
                    return None
                if authority not in {'ACT','NSW','NT','QLD','SA','TAS','VIC','WA'}:
                    self.gazetteer_cache[key] = None
                    return None
                points.add((name, kind, authority, lat, lon))
            self.gazetteer_cache[key] = tuple(sorted(points))
        return self.gazetteer_cache[key]

    def _point_suburb(self, lat, lon):
        """Resolve the locality containing a government representative point."""
        key = (lat, lon)
        if key not in self.point_suburb_cache:
            result = self._json(SUBURB_API, {
                'where': 'state = 2', 'geometry': f'{lon},{lat}',
                'geometryType': 'esriGeometryPoint', 'inSR': 4326,
                'spatialRel': 'esriSpatialRelIntersects',
                'outFields': 'suburbname,postcode,state',
                'returnGeometry': 'false', 'f': 'json',
            })
            features = result.get('features')
            if not isinstance(features, list):
                raise FetchError('NSW spatial lookup response is missing features')
            sites = set()
            if not result.get('exceededTransferLimit'):
                for row in features:
                    attrs = row.get('attributes') if isinstance(row, dict) else None
                    if not isinstance(attrs, dict):
                        raise FetchError('NSW spatial lookup returned invalid attributes')
                    name = compact(attrs.get('suburbname'))
                    postcode = str(attrs.get('postcode') or '')
                    if str(attrs.get('state')) != '2' or not SUBURB_PATTERN.fullmatch(name):
                        continue
                    sites.add(Site('NSW', name, postcode if re.fullmatch(r'\d{4}', postcode) else None))
            self.point_suburb_cache[key] = next(iter(sites)) if len(sites) == 1 else None
        return self.point_suburb_cache[key]

    def _contains(self, site, lat, lon):
        bounds = self.extents.get(site)
        if bounds is None:
            return False
        ymin, xmin, ymax, xmax = bounds
        return ymin <= lat <= ymax and xmin <= lon <= xmax

    def _named_place(self, name, record, base):
        reviewed = REVIEWED_FACILITIES.get((compact(record.get('organisation')), name))
        # A unique gazetteer point alone is not proof that an unqualified
        # facility name in a tender refers to NSW. Require independent state
        # evidence unless a documented issuer/facility association was reviewed.
        if not reviewed and state_code(record.get('state')) != 'NSW':
            title_location = plain_text(record.get('title')) + ' ' + plain_text(record.get('location'))
            if not END_STATE.search(title_location):
                return None, 'named_place_state_unverified'
        names = reviewed['names'] if reviewed else (name,)
        results = self._gazetteer(names, PARK_FEATURES)
        if results is None or not results:
            return None, 'named_place_not_matched'
        # Reviewed council facility information identifies the permitted
        # localities, including both sides of a suburb boundary if applicable.
        if reviewed:
            # Locality names alone are not unique: Summer Hill 2130
            # (Inner West) and Summer Hill 2421 (Dungog) both exist.
            # The reviewed postcodes come from the council and Australia
            # Post, not from a nearest-point heuristic.
            sites = [Site('NSW', suburb, postcode)
                     for suburb, postcode in reviewed['localities']]
            points = [self.lookup(site) for site in sites]
            missing = [site.label for site, point in zip(sites, points)
                       if point is None]
            if missing:
                log.warning('Named place %s: unresolved reviewed localities: %s',
                            name, '; '.join(missing))
                return None, 'named_place_locality_unverified'
            candidates = [item for item in results if item[2] == 'NSW' and
                          any(self._contains(site, item[3], item[4]) for site in sites)]
        else:
            # Do not silently choose a NSW result when the same kind of
            # facility exists interstate or in another NSW locality.
            stated = state_code(record.get('state'))
            candidates = [item for item in results if not stated or item[2] == stated]
            if not candidates:
                return None, 'state_not_allowed'
            if len({(x[2],x[3],x[4]) for x in candidates}) != 1:
                return None, 'named_place_ambiguous'
            if candidates[0][2] != 'NSW':
                return None, 'state_not_allowed'
            site = self._point_suburb(candidates[0][3], candidates[0][4])
            if site is None:
                return None, 'named_place_locality_unverified'
            sites = [site]
            points = [self.lookup(site)]
            if points[0] is None or not self._contains(site, candidates[0][3], candidates[0][4]):
                return None, 'named_place_locality_unverified'
        if len({(x[2],x[3],x[4]) for x in candidates}) != 1:
            log.info('Named place %s: %d qualifying distinct points; expected one',
                     name, len({(x[2], x[3], x[4]) for x in candidates}))
            return None, 'named_place_ambiguous' if candidates else 'named_place_not_matched'
        official_name, kind, state, lat, lon = candidates[0]
        distance = haversine_km(*base, lat, lon)
        # Bounds cover the relevant locality envelopes, rather than assuming
        # the gazetteer's point is the exact site of every item of work.
        bounds = [(haversine_km(*base, p[0], p[1]), p[2]) for p in points]
        lower = min(distance, *(max(0., d-u) for d,u in bounds))
        upper = max(distance, *(d+u for d,u in bounds))
        return {
            'location': f'{name.title()}, {" / ".join(s.suburb.title() for s in sites)} NSW',
            'latitude': lat, 'longitude': lon, 'precision': 'named_place',
            'distance_km': distance, 'distance_min_km': lower, 'distance_max_km': upper,
            'evidence': {'source': GAZETTEER_API, 'name': official_name.title(),
                         'feature': kind, 'authority': state,
                         'localities': [s.label for s in sites],
                         'reviewed_source': reviewed['source'] if reviewed else None,
                         'locality_postcodes_source': ('https://auspost.com.au/postcode/summer-hill'
                             if reviewed and name in {'gadigal reserve', 'cadigal reserve'} else None),
                         'distance_basis': 'representative point; locality extent bounds'},
        }, None

    def _locality_from_gazetteer(self, name):
        results = self._gazetteer((name,), LOCALITY_FEATURES)
        if results is None or not results:
            return None, 'project_location_not_found'
        states = {x[2] for x in results}
        if len(states) != 1:
            return None, 'locality_ambiguous'
        if states != {'NSW'}:
            return None, 'state_not_allowed'
        # Require a unique NSW suburb boundary and all relevant gazetteer
        # points to agree with it. Do not use a population centre as an address.
        site = Site('NSW', name)
        point = self.lookup(site)
        if point is None or not all(self._contains(site, x[3], x[4]) for x in results):
            return None, 'locality_ambiguous'
        return site, None

    def _finish(self, matches):
        radius = getattr(self.cfg, 'radius_km', 0.0)
        max_distance = max(x['distance_km'] for x in matches)
        lower = max(x['distance_min_km'] for x in matches)
        upper = max(x['distance_max_km'] for x in matches)
        verified = radius <= 0 or upper <= radius or lower > radius
        return {'verified':verified, 'country':'Australia', 'state':'NSW',
                'location':'; '.join(x['location'] for x in matches),
                'distance_km':max_distance, 'distance_min_km':lower,
                'distance_max_km':upper, 'sites':matches,
                'reason':None if verified else 'radius_boundary_unverified'}

    def base_coordinates(self):
        if self._base is None:
            lat = getattr(self.cfg, 'base_latitude', None)
            lon = getattr(self.cfg, 'base_longitude', None)
            if lat is not None and lon is not None:
                self._base = coordinate(lat, lon)
            else:
                site = parse_site(self.cfg.base_address, 'NSW')
                point = self.lookup(site) if site and site.number else None
                if not point:
                    raise FetchError('Base address could not be matched exactly; configure verified COLLECT_BASE_LATITUDE and COLLECT_BASE_LONGITUDE')
                self._base = point[:2]
        return self._base

    def _interstate(self, record, state):
        """Use an exact state-qualified locality, never the nearest name or a buyer."""
        unknown = {'verified': False, 'reason': 'site_unconfirmed'}
        site = plain_text(record.get('location')).strip(' ,.;')
        text = plain_text(record.get('title')) + ' ' + plain_text(record.get('description'))
        if MULTIPLE.search(text) or NON_SITE.search(site):
            return unknown
        if not site:
            # Allow an explicitly labelled project site or a town at the end of a title.
            candidates = [SITE_LABEL.sub('', x.strip()) for x in
                          (record.get('description') or '').splitlines() if SITE_LABEL.match(x.strip())]
            if not candidates:
                title = plain_text(record.get('title'))
                if NON_SITE.search(title):
                    return unknown
                candidates = TITLE_CUE.split(title)[1:]
            if len(candidates) != 1:
                return unknown
            site = candidates[0].strip(' ,.;')
        site = re.sub(r'[, ]+Australia$', '', site, flags=re.I)
        suffix = STATE_SUFFIX.search(site)
        postcode = suffix[2] if suffix else None
        if suffix:
            if state_code(suffix[1]) != state:
                return unknown
            site = site[:suffix.start()].strip(' ,')
        post = re.search(r'\s+([0-9]{4})$', site)
        if post:
            postcode = post[1]
            site = site[:post.start()].strip(' ,')
        addr = ADDRESS_PATTERN.fullmatch(site)
        if addr:
            site = addr['suburb']
        if (not SUBURB_PATTERN.fullmatch(site) or SITE_SPLIT.search(site)
                or re.search(r'\b(?:metro(?:politan)?|regional|statewide|various|region|district|area|all)\b', site, re.I)
                or state_code(site) == state):
            return unknown
        results = self._gazetteer((site,), LOCALITY_FEATURES)
        points = {(lat, lon) for name, kind, authority, lat, lon in (results or ())
                  if authority == state and name == compact(site)}
        if len(points) != 1:
            return dict(unknown, reason='locality_ambiguous') if points else unknown
        lat, lon = points.pop()
        match = self.project_point(site, state, lat, lon, 'gazetteer_locality')
        if match.get('verified'):
            match.update(suburb=site, postcode=postcode)
        return match

    def project_point(self, site, state, lat, lon, precision):
        lat, lon = coordinate(lat, lon)
        if not (-45 <= lat <= -9 and 110 <= lon <= 155):
            return {'verified': False, 'reason': 'outside_australia'}
        point = dict(latitude=lat, longitude=lon, precision=precision, location=site)
        result = dict(verified=True, country='Australia', state=state, location=site,
                      sites=[point], reason=None, verified_point=True)
        if self.cfg.base_latitude is not None or self.cfg.base_address:
            d = haversine_km(*self.base_coordinates(), lat, lon)
            result.update(distance_km=d, distance_min_km=d, distance_max_km=d)
        return result

    def resolve(self, record, *, confirmed_locations=None, allow_gemini=True):
        """Return a location match without writing to the feed or requesting a route.

        For records already saved in the database, supply their location_details
        and manual_fields, or disable Gemini when a manual correction exists.
        The collector may inject a shared GeminiLocationService with a warm cache.
        """
        if confirmed_locations is not None:
            return self._resolve_local(record, confirmed_locations=confirmed_locations)

        details = record.get('location_details')
        if isinstance(details, dict) and details.get('manual'):
            return dict(details, location_source='manual')
        if record.get('location_verified') is True:
            return self._existing_match(record)
        site_fields = {'state', 'country', 'location', 'latitude', 'longitude', 'postcode', 'suburb'}
        if (record.get('location_source') == 'manual' or record.get('source_id') == 'manual'
                or site_fields.intersection(record.get('manual_fields') or ())
                or site_fields.intersection(record.get('overrides') or ())):
            return {'verified': False, 'reason': 'manual_location_pending'}

        country = compact(record.get('country'))
        if country and country not in ('australia', 'au', 'aus'):
            return {'verified': False, 'reason': 'outside_australia'}
        state = state_code(record.get('state'))
        if state and state not in STATE_CODES.values():
            return {'verified': False, 'reason': 'state_not_allowed'}
        from app.services.au_sites import detect
        result = detect(self, record)
        if result is not None:
            return result
        location = plain_text(record.get('location')).strip(' ,.;')
        if MULTIPLE.search(location) or NON_SITE.search(location):
            return {'verified': False, 'reason': 'site_unconfirmed'}
        suffix = STATE_SUFFIX.search(re.sub(r'[, ]+Australia$', '', location, flags=re.I))
        if suffix:
            explicit = state_code(suffix[1])
            if state and state != explicit:
                return {'verified': False, 'reason': 'multiple_or_conflicting_sites'}
            if not state:
                state = explicit
                record = dict(record, state=state)

        title = plain_text(record.get('title')).strip(' ,.;')
        title_suffix = STATE_SUFFIX.search(title)
        if state and title_suffix and state_code(title_suffix[1]) != state:
            return {'verified': False, 'reason': 'multiple_or_conflicting_sites'}
        description = plain_text(record.get('description'), multiline=True)
        labels = {compact(SITE_LABEL.sub('', line)) for line in description.splitlines()
                  if SITE_LABEL.match(line)}
        if len(labels) > 1 or MULTIPLE.search(title + ' ' + description):
            return {'verified': False, 'reason': 'multiple_or_conflicting_sites'}

        # Keep the existing rules and their evidence ahead of paid extraction.
        result = self._resolve_local(record)
        if result.get('verified'):
            result.setdefault('location_source', 'government')
            return result
        if (not allow_gemini or not getattr(self.cfg, 'gemini_location_ready', False)
                or result.get('reason') not in {
                    'site_unconfirmed', 'project_location_not_found',
                    'state_not_allowed', 'location_not_matched_exactly',
                    'named_place_state_unverified', 'named_place_not_matched'}):
            return result
        if self.deadline is not None and self.deadline - time.monotonic() <= 2:
            return result

        # A failed exact address must not be silently downgraded to its suburb.
        if result.get('reason') == 'location_not_matched_exactly':
            if any(site.number for site in site_candidates(record)):
                return result
        if self.gemini is None:
            self.gemini = GeminiLocationService(self.cfg)
            self._owns_gemini = True
        cutoff = self.deadline - 1 if self.deadline is not None else None
        try:
            failures = getattr(self.gemini, 'failures', 0)
            hint = self.gemini.extract(record, deadline=cutoff)
            if not hint:
                if getattr(self.gemini, 'failures', 0) > failures:
                    return dict(result, retry_location=True)
                return result
            if self.deadline is not None and time.monotonic() >= self.deadline:
                return result
            verified = self._verify_hint(record, hint)
        except (FetchError, ValueError, TypeError, KeyError, OSError) as exc:
            # A failed optional lookup must leave the original notice available.
            log.warning('Worksite verification deferred (%s)', type(exc).__name__)
            return dict(result, retry_location=True)
        if not verified or not verified.get('verified'):
            return result
        return dict(verified, location_source='gemini',
                    location_input_hash=hint['location_input_hash'],
                    suburb=hint['suburb'], postcode=hint.get('postcode'))

    def _existing_match(self, record):
        """Preserve verified points and any bounds established by the operator."""
        details = record.get('location_details') or {}
        if isinstance(details, dict) and details.get('verified') and details.get('sites'):
            return dict(details)
        try:
            lat, lon = coordinate(record.get('latitude'), record.get('longitude'))
        except (ValueError, TypeError, OverflowError):
            return {'verified': False, 'reason': 'invalid_verified_point'}
        state = state_code(record.get('state'))
        if state not in STATE_CODES.values() or record.get('location_precision') == 'multiple':
            return {'verified': False, 'reason': 'site_unconfirmed'}
        result = self.project_point(record.get('location'), state, lat, lon,
                                    record.get('location_precision') or 'verified')
        if result.get('verified'):
            for field in ('suburb', 'postcode', 'location_source', 'location_input_hash',
                          'distance_km', 'distance_min_km', 'distance_max_km'):
                if record.get(field) is not None:
                    result[field] = record[field]
        return result

    def _verify_hint(self, record, hint):
        """Verify the extracted locality independently. Never trust model coordinates."""
        state = state_code(hint.get('state'))
        name = compact(hint.get('suburb'))
        if (state not in STATE_CODES.values() or not SUBURB_PATTERN.fullmatch(name)
                or SITE_SPLIT.search(name) or NON_SITE.search(name)
                or state_code(record.get('state')) not in ('', state)):
            return None
        # State inferred solely by the model cannot disambiguate two towns
        # with the same name. Require one national locality in the proposed state.
        if not re.fullmatch(r'[0-9a-f]{64}', str(hint.get('location_input_hash') or '')):
            return None
        if hint.get('state_inferred'):
            rows = self._gazetteer((name,), LOCALITY_FEATURES)
            points = {(authority, lat, lon) for label, _, authority, lat, lon in (rows or ())
                      if label == name}
            if len(points) != 1 or next(iter(points))[0] != state:
                return None
        postcode = hint.get('postcode')
        if postcode is not None and not re.fullmatch(r'[0-9]{4}', postcode):
            return None
        # Preserve the original record. Validate only the extracted worksite,
        # without letting an unrelated facility in the title take precedence.
        if state == 'NSW':
            site = parse_site(hint['location'], state)
            if not site or site.suburb != name or site.postcode != postcode:
                return None
            result = self._resolve_local({}, confirmed_locations=[hint['location']])
            if result.get('verified') and hint.get('state_inferred') and not site.number:
                _, lat, lon = next(iter(points))
                if not self._contains(site, lat, lon):
                    return None
            return result
        # Interstate gazetteer matches are representative locality points.
        # Never label these as a street-level fix.
        result = self._interstate({'location': hint['suburb']}, state)
        if result.get('verified'):
            # Keep the source postcode as text. The gazetteer verifies locality
            # and state only, not the street number or postal delivery area.
            result['postcode_verified'] = False
        return result

    def _resolve_local(self, record, *, confirmed_locations=None):
        """Government lookups and deterministic parsing only."""
        def unknown(reason):
            return {'verified':False, 'country':None, 'state':None, 'distance_km':None,
                    'location':None, 'reason':reason}
        inferred_locality = False
        if confirmed_locations is not None:
            if isinstance(confirmed_locations, str):
                confirmed_locations = [confirmed_locations]
            sites = [parse_site(x) for x in confirmed_locations]
            if not sites or any(x is None for x in sites):
                return unknown('invalid_confirmed_locations')
        else:
            stated = state_code(record.get('state'))
            if stated and stated != 'NSW':
                if stated in {'WA','VIC','SA','ACT','QLD','NT','TAS'}:
                    return self._interstate(record, stated)
                return unknown('state_not_allowed')
            text = plain_text(record.get('title')) + '\n' + plain_text(record.get('description'), multiline=True)
            sites = site_candidates(record)
            if MULTIPLE.search(text) or len(sites) > 1:
                return unknown('multiple_or_conflicting_sites')
        if confirmed_locations is None:
            # Explicit interstate location fields override any name inference.
            explicit = STATE_SUFFIX.search(plain_text(record.get('location')).strip(' ,.;'))
            title = plain_text(record.get('title'))
            title_suffix = STATE_SUFFIX.search(title.strip(' ,.;'))
            title_state = re.search(r'\b(?:VIC|QLD|SA|WA|TAS|NT|ACT)\b', title)
            if ((explicit and state_code(explicit[1]) != 'NSW') or title_state
                    or (title_suffix and state_code(title_suffix[1]) != 'NSW')):
                return unknown('state_not_allowed')
            # If the title names several facilities, resolve every one or none.
            names = facility_candidates(record)
            # Explicit street/suburb information takes priority. The named
            # path is also allowed when the original parser mistook the full
            # facility name for a suburb (e.g. "Enmore Park NSW").
            use_named = bool(names) and (not sites or all(not s.number and s.suburb in names for s in sites))
            if len(names) > 1 and not use_named:
                # An address for just one named site cannot prove that all
                # sites are inside the radius. Preserve the conservative rule.
                return unknown('multiple_or_conflicting_sites')
            if use_named:
                base = self.base_coordinates()
                matches = []
                for name in names:
                    match, reason = self._named_place(name, record, base)
                    if match is None:
                        return unknown(reason)
                    matches.append(match)
                return self._finish(matches)
            if not sites:
                head = WORK_SUFFIX.split(TENDER_PREFIX.sub('', title), maxsplit=1)[0]
                if re.search(rf'\b{FACILITY_SUFFIX}\b', head, re.I) and SITE_SPLIT.search(head):
                    return unknown('multiple_or_conflicting_sites')
                name = unqualified_locality(record)
                if name:
                    site, reason = self._locality_from_gazetteer(name)
                    if site is None:
                        return unknown(reason)
                    sites = [site]
                    inferred_locality = True
        if not sites:
            return unknown('project_location_not_found')
        # CBD routing does not require an office reference. Keep the existing
        # radius calculations when office coordinates or an address are supplied.
        if self.cfg.base_latitude is None and not self.cfg.base_address:
            if len(sites) != 1:
                return unknown('multiple_or_conflicting_sites')
            site = sites[0]
            point = self.lookup(site)
            if point is None:
                return unknown('location_not_matched_exactly')
            result = self.project_point(site.label, site.state, point[0], point[1], point[3])
            if result.get('verified'):
                result.update(suburb=site.suburb.title(), postcode=site.postcode)
            return result
        base = self.base_coordinates()
        matches = []
        for site in sites:
            point = self.lookup(site)
            if point is None:
                return unknown('location_not_matched_exactly')
            lat, lon, uncertainty, precision = point
            distance = haversine_km(*base, lat, lon)
            matches.append({'location':site.label, 'latitude':lat, 'longitude':lon,
                            'precision':precision, 'distance_km':distance,
                            'distance_min_km':max(0.0, distance-uncertainty),
                            'distance_max_km':distance+uncertainty})
            if inferred_locality:
                matches[-1]['evidence'] = {'source': GAZETTEER_API,
                    'name': site.suburb.title(), 'locality_bounds_source': SUBURB_API,
                    'distance_basis': 'locality extent bounds'}
        result = self._finish(matches)
        if len(sites) == 1 and result.get('verified'):
            result.update(suburb=sites[0].suburb.title(), postcode=sites[0].postcode)
        return result
