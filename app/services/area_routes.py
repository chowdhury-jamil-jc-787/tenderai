"""Conservative locality routing. Never present a regional waypoint as a job address."""
import re
from datetime import datetime, timezone
from app.normalization import iso,digest
from app.models import now
from app.services.ors_routes import stored_route,ATTRIBUTION,renewal_age

# GeoNames AU, CC BY 4.0. Public locality points only, no building coordinates.
# Each rule is scoped by organisation AND explicit project or service description.
POINTS = {
 'Blackall':('QLD',2175650,-24.42327,145.46303),
 'Tambo':('QLD',2147518,-24.88187,146.25752),
 'Edinburgh':('SA',9973257,-34.74622,138.6375),
 'Port Wakefield':('SA',2063024,-34.1848,138.14531),
 'Wickham':('WA',8310788,-20.67474,117.13784),
 'Cullen Bay Ferry':('NT',9409209,-12.45168,130.81997),
 'Woodstock':('QLD',2143051,-19.6,146.83333),
 'Cairns':('QLD',2172797,-16.92366,145.76613),
 'Noosa Heads':('QLD',2155135,-26.39433,153.0901),
 'Lismore':('NSW',2160063,-28.81354,153.2773),
 'Commonwealth Park':('ACT',8154498,-35.28995,149.13722),
 'Geraldton':('WA',2070998,-28.77897,114.61459),
 'Holsworthy Station':('NSW',None,-33.9632,150.9567722),
 'Walgett':('NSW',2145049,-30.02461,148.11566),
 'Holsworthy':('NSW',2163270,-33.98333,150.96667),
 'Mount Barker':('SA',2065665,-35.06667,138.86667),
 'Wentworth':('NSW',2144129,-34.10726,141.91315),
 'Curlwaa':('NSW',8347722,-34.10774,141.96685),
 'Gladstone':('QLD',2165478,-23.84852,151.25775),
 'Rockhampton':('QLD',2151437,-23.38032,150.50595),
 'Bundaberg':('QLD',2173323,-24.86621,152.3479),
 'Tarong':('QLD',2147350,-26.76667,151.85),
 'Bajool':('QLD',2177230,-23.66667,150.65),
 'Mossman Gorge':('QLD',6957289,-16.47411,145.34822),
 'Calcium':('QLD',10105911,-19.63945,146.81979),
 'Pinkenba':('QLD',2153043,-27.42805,153.11665),
 'Rocklea':('QLD',2151430,-27.53917,153.00402),
 'Tamworth':('NSW',2147497,-31.09048,150.92905),
 'Berrimah':('NT',8347805,-12.43507,130.92606),
 'Anula':('NT',8347807,-12.39125,130.89047),
 'Alawa':('NT',8348668,-12.37954,130.8732),
 'Henderson':('WA',10054984,-32.17639,115.77461),
 'Alice Springs':('NT',2077895,-23.69748,133.88362),
}
DL='department of logistics and infrastructure'
DEF='department of defence - dsrg'
RULES=(
 ('wentworth shire council',r'abbot[t]?sford and wentworth bridges','bridge localities',('Curlwaa','Wentworth')),
 ('gladstone ports corporation',r'sites located in gladstone, rockhampton and bundaberg','named service towns',('Gladstone','Rockhampton','Bundaberg')),
 ('sunwater',r'tarong pipeline','pipeline end locality',('Tarong',)),
 ('department of transport and main roads-central qld',r'bruce highway.*?bajool','highway section locality',('Bajool',)),
 ('tamworth regional council',r'delivery: tamworth regional council - services depot, 32 lockheed street, tamworth','delivery town only',('Tamworth',)),
 (DEF,r'liverpool military area infrastructure works','military area locality',('Holsworthy',)),
 ('urban utilities',r'luggage point and oxley creek resource recovery','plant localities',('Pinkenba','Rocklea')),
 (DEF,r'fleet base west and henderson','Henderson portion only',('Henderson',)),
 ('douglas shire council',r'rex (?:creek )?intake electrical upgrade','water intake area',('Mossman Gorge',)),
 (DL,r'alice springs region.*?various central australia parks','regional base only',('Alice Springs',)),
 (DL,r'alawa primary.*?anula primary','named school suburbs only',('Alawa','Anula')),
 (DL,r'berrimah farm buildings','named service suburb only',('Berrimah',)),
 ('mount barker district council',r'three council sites within mount barker','town shared by three sites',('Mount Barker',)),
 ('townsville city council',r'land within the lansdown eco-industrial precinct','precinct locality only',('Calcium',)),
)
CREDIT='GeoNames (https://www.geonames.org/), CC BY 4.0, adapted locality points'


# Only these exact notices have reviewed planning references. A similarly named
# buyer or a different contract can never inherit the same planning destination.
STATION='public station reference only, site access excluded'
REVIEW={
 'VP537685':('Blackall-Tambo Regional Council','pre-qualified suppliers refresh - trade services',
             'regional supplier panel, example towns only',('Blackall','Tambo')),
 'RFT0891':('Power and Water Corporation','wurrumiyanga - new substation',
            'drive to Darwin ferry only, crossing and Bathurst Island travel excluded',('Cullen Bay Ferry',)),
 'VP536640':('Torres Shire Council','scheduled maintenance - electrical',
             'mainland freight planning only, onward island transport excluded',('Cairns',)),
 'S-EST11255':(DEF,'liverpool military area infrastructure works',STATION,('Holsworthy Station',)),
 'S-EST11111':(DEF,'holsworthy barracks road remediation works',STATION,('Holsworthy Station',)),
 'VP535389':('Lismore City Council','mobile library for rtrl',
             'library service region example only, delivery point unconfirmed',('Lismore',)),
 'VP535970':('Department of Transport and Main Roads - PRS','north coast line (ncl) fleet replacement',
             'rail corridor towns only, no manufacturing or delivery site confirmed',('Rockhampton','Cairns')),
 'VP535790':('Noosa Council','fire & electrical protection services',
             'shire reference town only, individual facilities unconfirmed',('Noosa Heads',)),
 '26AMSA137':('Australian Maritime Safety Authority','port walcott buoy mooring',
              'nearby mainland locality only, marine transfer excluded',('Wickham',)),
 'A26/29':('National Capital Authority','central basin lighting project construction',
           'public park on the basin circuit only, no work compound confirmed',('Commonwealth Park',)),
 'GWEOS/RFT/107645/1':('Department of Defence - CASG','hazardous area electrical support services',
                       'two service localities only, confirm access separately',('Edinburgh','Port Wakefield')),
 'VP531963':('Townsville City Council','land within the lansdown eco-industrial precinct',
             'nearby town only, check postponed tender dates',('Woodstock',)),
 'VP524329':('Western Power','reliability and system strength services for the north country',
             'North Country regional centre only, connection point unconfirmed',('Geraldton',)),
}
MISSING={
 'VP537817':'National supplier network. A delivery address is needed for each order.',
 '4626-2024-25':'Equipment supply. Check the delivery schedule for the receiving address.',
 'DOH-6107':'Electricity retail supply across facilities. No single installation site.',
 '79859':'Electricity supply contract. Select a specific customer site before routing.',
 'T26-1004':'Darwin region maintenance. Select a building from the asset schedule.',
}


def reviewed(data):
    entry=REVIEW.get((data.get('reference_no') or '').strip().upper())
    if (entry and entry[0].casefold()==(data.get('organisation') or '').strip().casefold()
            and entry[1] in ' '.join((data.get('title') or '').casefold().split())
            and (data.get('country') or 'AU').strip().upper() in ('AU','AUS','AUSTRALIA')
            and data.get('location_source')!='manual' and not (data.get('location_details') or {}).get('manual')):
        return entry[2:]


def reviewed_state(data):
    if (not data.get('location_verified') and not data.get('state')
            and data.get('reference_no')=='GWEOS/RFT/107645/1' and reviewed(data)):
        data['state']='SA'
        data['location_details']=dict(data.get('location_details') or {},state='SA',
                                     state_basis='Published service localities, GWEOS/RFT/107645/1')


def selection(data):
    """No guesses based solely on the buyer, state or site-visit address."""
    plan=reviewed(data)
    if plan:
        if data.get('location_verified') and not (island(data) or
                (plan[0]==STATION and data.get('location_precision') in ('suburb','gazetteer_locality')
                 and (data.get('suburb') or '').casefold()=='holsworthy')):
            return None
        return plan if all(POINTS[n][0]==data.get('state') for n in plan[1]) else None
    if (data.get('location_verified') or data.get('location_source')=='manual'
            or (data.get('country') or 'Australia').lower() not in ('au','australia','aus')):
        return None
    buyer=(data.get('organisation') or '').strip().casefold()
    scope=' '.join(((data.get('title') or '')+' '+(data.get('description') or '')[:12000]).casefold().split())
    matches=[(label,names) for issuer,pattern,label,names in RULES if issuer==buyer and re.search(pattern,scope)]
    if len(matches)==1 and all(POINTS[n][0]==data.get('state') for n in matches[0][1]):
        return matches[0]
    return None


def repair(data,resolver):
    """Replace only two known off-road suburb centroids without existing routes."""
    if (data.get('location_precision')!='suburb' or data.get('state')!='NSW'
            or data.get('location_source')=='manual' or not data.get('location_verified')
            or any(data.get(k) is not None for k in ('distance_from_cbd_km','distance_to_cbd_km'))):
        return
    details=data.get('location_details') or {}
    if details.get('manual') or len(details.get('sites') or [])>1:
        return
    name=(data.get('suburb') or '').strip().title()
    if not name:
        name=(data.get('location') or '').replace(' NSW','').strip().title()
    previous={'Walgett':(-29.9830005475,148.0041523352),'Holsworthy':(-34.0682934289,150.9053976440)}
    if name not in previous:
        return
    if any(abs((data.get(k) or 0)-v)>0.00005 for k,v in zip(('latitude','longitude'),previous[name])):
        return
    state,gid,lat,lon=POINTS[name]
    hit=resolver.project_point(name+' NSW',state,lat,lon,'gazetteer_locality')
    hit.update(location_source='geonames',suburb=name,postcode=data.get('postcode'),
               input_key=details.get('input_key'),evidence={'source':f'https://www.geonames.org/{gid}/',
               'basis':'populated locality instead of administrative centroid','licence':CREDIT})
    return hit


def island(data):
    return (data.get('state')=='NT' and (data.get('suburb') or data.get('location') or '').strip().casefold()
            in ('wurrumiyanga','wurrumiyanga nt') and data.get('location_precision')=='gazetteer_locality')


def _key(data,refs):
    return digest(['area-v2',data.get('reference_no'),data.get('state'),data.get('title'),data.get('description'),
                   data.get('organisation'),refs.get(data.get('state'))])


def _waypoint(name):
    state,_,lat,lon=POINTS[name]
    return dict(location_verified=True,state=state,latitude=lat,longitude=lon,
                location_precision='gazetteer_locality',location_source='geonames')


def _valid(saved,name,cfg,refs,at):
    if not isinstance(saved,dict):
        return
    try:
        item=dict(saved)
        item['route_calculated_at']=datetime.fromisoformat(item['route_calculated_at'].removesuffix('Z'))
        return stored_route({**item,**_waypoint(name)},cfg,refs,at)
    except (TypeError,ValueError,KeyError,AttributeError):
        return


def calculate(data,old,cfg,routes,deadline,totals,state):
    choice=selection(data)
    if not choice or not cfg.ors_ready or not cfg.ors_cache_seconds:
        return False
    key=_key(data,routes.cbd_refs)
    previous=old.get('area_routes') or {}
    cache=previous.get('routes',{}) if previous.get('key')==key else {}
    results={}
    retry=False
    for name in choice[1]:
        route=_valid(cache.get(name),name,cfg,routes.cbd_refs,now())
        if not route or (now()-route['route_calculated_at']).total_seconds()>=renewal_age(cfg):
            site=_waypoint(name)
            fingerprint=routes.route_key(site)
            if fingerprint and fingerprint not in state.get('road_misses',{}):
                route=routes.compute(site,deadline=deadline) or route
                if not route:
                    retry |= bool(routes.limited or routes.failures or routes.skipped)
                    if routes.last_miss in (2009,2010) and len(state.setdefault('road_misses',{}))<256:
                        state['road_misses'][fingerprint]=routes.last_miss
        if route:
            stamp=route['route_calculated_at']
            results[name]=dict(route,route_calculated_at=iso(stamp))
            due=int(stamp.replace(tzinfo=timezone.utc).timestamp())+renewal_age(cfg)+1
            state['next_route_check']=min(state.get('next_route_check',due),due)
    totals['area_candidates']+=1
    totals['area_distances']+=len(results)
    if results:
        totals['with_area_estimates']+=1
    data['location_details']=dict(data.get('location_details') or {},area_routes=dict(key=key,routes=results))
    return retry


def display(row,item,cfg,refs,at,changed):
    item.update(planning_routes=[],route_note=None)
    if changed or item.get('distance_from_cbd_km') is not None:
        return
    choice=selection(item)
    if not choice and island(item):
        item['route_note']='Bathurst Island. Check ferry or other transport separately.'
        return
    if not choice and item.get('location_verified'):
        item['route_note']='Road route pending or unavailable.'
        return
    if not choice:
        item['route_note']=MISSING.get(item.get('reference_no'),
            'No single worksite confirmed. Check the project scope or enter a verified address.')
        return
    item['route_note']='Area estimates only. '+choice[0].capitalize()+'.'
    evidence=vars(row).get('location_details') or {}
    stored=evidence.get('area_routes') or {}
    if not isinstance(stored,dict) or not isinstance(stored.get('routes'),dict) or stored.get('key')!=_key(item,refs):
        return
    for name in choice[1]:
        route=_valid(stored['routes'].get(name),name,cfg,refs,at)
        if route:
            item['planning_routes'].append(dict(origin=route['cbd_name'],destination=name+' '+item['state'],
                basis=choice[0],estimated=True,driving_km=route['distance_from_cbd_km'],
                driving_minutes=route['driving_duration_minutes'],calculated_at=iso(route['route_calculated_at']),
                attribution=(CREDIT if POINTS[name][1] else
                             'Holsworthy railway station, Sydney, Wikipedia, CC BY-SA 4.0')+' | '+ATTRIBUTION))
