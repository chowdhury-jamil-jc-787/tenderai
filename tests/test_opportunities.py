import json
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial

import httpx
import pytest
from sqlalchemy import select, func, inspect
from app.adapters.base import FeedResult
from app.errors import BusyError
from app.models import Tender, SourceState, now
from app.models_v2 import Opportunity, Favourite, TenderRevision, AppSetting
from app.services import opportunities as o, accounts, collector, queries
from app.services.ors_routes import ATTRIBUTION, ORSRoutesService
from test_v2 import raw, Feed


def user(db, email='opp@example.com'):
    with db.transaction() as s:
        return accounts.new_user(s,email,'Opportunity estimator','fixture-secure-password','estimator')['id']


def fetch(db,cfg,records):
    result=collector.collect(db,cfg,'vendorpanel',adapter=Feed(records))
    assert result['status']=='succeeded',result
    with db.transaction() as s:
        return {t.external_id:t.id for t in s.scalars(select(Tender).where(Tender.source_id=='vendorpanel'))}


def test_fetch_first_edits_recollection_and_reset(db,cfg):
    uid=user(db)
    ids=fetch(db,cfg,[raw(),raw('VP2','Road upgrade','WA')]); id=ids['VP1']
    a=o.details(db,cfg,id)
    assert a['title']=='Electrical upgrade' and a['source']=='VendorPanel' and a['version']==0
    assert 'fit_with' in a['missing_fields'] and a['suggested_fit']=='TEC'
    b=o.edit(db,cfg,id,uid,0,{'title':'Edited project','fit_with':'Ampec / custom','organisation':'Correct council'},[])
    assert b['version']==1 and b['organisation']=='Correct council'
    with pytest.raises(BusyError): o.edit(db,cfg,id,uid,0,{'title':'stale'},[])
    feed=dict(raw(),title='New fetched title',description='New source description',organisation='New issuer')
    fetch(db,cfg,[feed,raw('VP2','Road upgrade','WA')]); b=o.details(db,cfg,id)
    assert b['title']=='Edited project' and b['description']=='New source description'
    assert b['fetched_values']['title']=='New fetched title' and b['fetched_values']['organisation']=='New issuer'
    assert 'Ampec / custom' in o.options(db,cfg)['choices']['fit_with']
    b=o.edit(db,cfg,id,uid,b['version'],{},['title','organisation'])
    assert b['title']=='New fetched title' and b['organisation']=='New issuer' and b['fit_with']=='Ampec / custom'
    with db.transaction() as s:
        assert s.scalar(select(func.count()).select_from(Tender))==2
        assert any(r.actor_id==uid for r in s.scalars(select(TenderRevision).where(TenderRevision.tender_id==id)))


def test_dashboard_tabs_and_date_boundaries(db,cfg):
    uid=user(db); at=datetime(2026,12,11,1,0)
    rows=[dict(raw('today'),published_at='2026-12-11T10:00:00+11:00',closing_at='2026-12-12T10:00:00+11:00'),
          dict(raw('week'),published_at='2026-12-06T10:00:00+11:00',closing_at='2026-12-25T10:00:00+11:00'),
          dict(raw('old'),published_at='2026-11-01T10:00:00+11:00',closing_at='2026-12-30T10:00:00+11:00'),
          dict(raw('unknown'),published_at='2026-12-11T10:00:00+11:00',closing_at=None)]
    ids=fetch(db,cfg,rows)
    def listed(**kwargs): return o.dashboard(db,cfg,kwargs,at=at)
    assert {x['external_id'] for x in listed(tab='opening')['results']}=={'today','unknown'}
    assert listed(tab='opening',period='weekly')['count']==3
    assert listed(tab='opening',period='all')['count']==4
    assert listed(tab='closing_soon',shortlisted_only='false')['count']==1
    for k in ('today','week','unknown'):
        o.transition(db,cfg,ids[k],uid,0,'favourite')
    assert listed(tab='favourite')['count']==3
    assert listed(tab='closing_soon')['results'][0]['external_id']=='today'
    assert listed(tab='closing_soon',period='above')['results'][0]['external_id']=='week'
    assert listed(tab='closing_soon',period='unknown')['results'][0]['external_id']=='unknown'
    item=o.edit(db,cfg,ids['week'],uid,1,{'closing_at':'2026-12-13T10:00:00+11:00'},[])
    assert listed(tab='closing_soon')['count']==2
    item=o.transition(db,cfg,ids['week'],uid,item['version'],'submitted')
    assert item['submitted_at'] and item['submitted_by']==uid and listed(tab='submitted')['count']==1
    snapshot=item['submission_snapshot']; assert snapshot['title']=='Electrical upgrade'
    item=o.edit(db,cfg,ids['week'],uid,item['version'],{'title':'Corrected after submission'},[])
    assert item['submission_snapshot']==snapshot
    item=o.transition(db,cfg,ids['week'],uid,item['version'],'discarded')
    assert listed(tab='discarded')['count']==1
    item=o.transition(db,cfg,ids['week'],uid,item['version'],'restore')
    assert item['workflow']=='submitted' and item['submitted_at']
    # The feed can become empty without removing the team's saved shortlist/history.
    fetch(db,cfg,[])
    assert listed(tab='favourite')['count']==2 and listed(tab='submitted')['count']==1


@pytest.fixture
def route_config(cfg, monkeypatch):
    """Run the real route request builder and parser against an offline transport."""
    def block_network(self, request):
        pytest.fail('An opportunity test attempted a live HTTP request')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', block_network)
    return replace(cfg, radius_km=25, base_latitude=-33.84, base_longitude=151.04,
                   geo_checks_per_run=0, gemini_location_enabled=False,
                   ors_enabled=True, ors_api_key='offline-test-key')


@pytest.fixture
def route_requests(monkeypatch, route_config):
    def install(*, metres=12345, duration=930, failure=None):
        calls = []

        def respond(request):
            assert request.method == 'POST'
            assert str(request.url) == 'https://api.heigit.org/openrouteservice/v2/directions/driving-car'
            assert request.headers['Authorization'] == route_config.ors_api_key
            body = json.loads(request.content)
            assert body == dict(coordinates=body['coordinates'], units='m', instructions=False, geometry=False)
            calls.append(body)
            if failure == 'timeout':
                raise httpx.ReadTimeout('Simulated timeout', request=request)
            if failure == 'quota':
                return httpx.Response(429, json={'error': {'code': 429}})
            if failure == 'no_route':
                return httpx.Response(200, json={'routes': []})
            return httpx.Response(200, json={'routes': [
                {'summary': {'distance': metres, 'duration': duration}}
            ]})

        monkeypatch.setattr(o, 'ORSRoutesService', partial(
            ORSRoutesService, transport=httpx.MockTransport(respond)))
        return calls

    return install


def test_cbd_distance_no_mandatory_radius_and_manual_edits(db, route_config, route_requests):
    cfg = route_config
    calls = route_requests()
    uid = user(db)
    ids = fetch(db, cfg, [raw(), raw('VP2', 'Road construction', 'WA')])
    tid = ids['VP1']
    assert calls == []
    point = {'latitude': -33.85, 'longitude': 151.12}
    item = o.edit(db, cfg, tid, uid, 0, point, [])
    assert len(calls) == 2
    assert calls[1]['coordinates'] == calls[0]['coordinates'][::-1]
    assert calls[0]['coordinates'] == [
        [o.CBD['NSW']['longitude'], o.CBD['NSW']['latitude']],
        [point['longitude'], point['latitude']]]
    assert item['cbd_name'] == o.CBD['NSW']['name']
    assert item['distance_from_cbd_km'] == pytest.approx(12.345)
    assert item['driving_duration_minutes'] == pytest.approx(15.5)
    assert item['distance_type'] == 'driving'
    assert item['distance_source'] == item['cbd_distance_origin'] == 'openrouteservice'
    assert item['route_attribution'] == ATTRIBUTION
    assert item['route_calculated_at'].endswith('Z')
    assert 'distance_from_cbd_km' not in item['missing_fields']

    def listed(**filters):
        return o.dashboard(db, cfg, dict(tab='opening', period='all', **filters))

    # The second tender is unresolved. Only explicit distance filters exclude it.
    assert listed()['count'] == 2
    assert listed(max_distance_km='12.344')['count'] == 0
    assert [r['id'] for r in listed(max_distance_km='12.345')['results']] == [tid]
    assert listed(max_distance_km='12.345', include_unknown_distance='true')['count'] == 2
    assert listed(max_distance_km='1', radius_enabled='false')['count'] == 2

    # A site correction invalidates the previous coordinates and travel time.
    previous_calls = len(calls)
    item = o.edit(db, cfg, tid, uid, item['version'], {'location': 'Corrected address'}, [])
    assert item['latitude'] is None and item['longitude'] is None
    assert item['distance_from_cbd_km'] is None and item['driving_duration_minutes'] is None
    assert 'distance_from_cbd_km' in item['missing_fields']
    item = o.edit(db, cfg, tid, uid, item['version'],
                  {'distance_from_cbd_km': 83.2, 'cbd_name': 'Custom CBD'}, [])
    assert item['distance_from_cbd_km'] == 83.2 and item['cbd_distance_origin'] == 'manual'
    assert item['driving_duration_minutes'] is None and item['route_attribution'] is None
    assert listed(max_distance_km='25')['count'] == 0
    assert listed(max_distance_km='100')['count'] == 1
    with pytest.raises(ValueError):
        o.edit(db, cfg, tid, uid, item['version'], {'latitude': True}, [])
    assert o.details(db, cfg, tid)['version'] == item['version']
    assert len(calls) == previous_calls


def test_zero_route_manual_override_and_reset(db, route_config, route_requests):
    calls = route_requests(metres=0, duration=0)
    uid = user(db)
    tid = fetch(db, route_config, [raw()])['VP1']
    point = {key: o.CBD['NSW'][key] for key in ('latitude', 'longitude')}
    item = o.edit(db, route_config, tid, uid, 0, point, [])
    assert item['distance_from_cbd_km'] == item['driving_duration_minutes'] == 0
    assert item['distance_source'] == 'openrouteservice' and len(calls) == 2
    assert 'distance_from_cbd_km' not in item['missing_fields']
    manual = o.edit(db, route_config, tid, uid, item['version'], {'distance_from_cbd_km': 0}, [])
    assert manual['distance_from_cbd_km'] == 0 and manual['distance_source'] == 'manual'
    assert manual['driving_duration_minutes'] is None and manual['route_calculated_at'] is None
    assert 'distance_from_cbd_km' not in manual['missing_fields'] and len(calls) == 2
    restored = o.edit(db, route_config, tid, uid, manual['version'], {}, ['distance_from_cbd_km'])
    assert restored['distance_source'] == 'openrouteservice' and len(calls) == 2
    assert restored['distance_from_cbd_km'] == 0
    with db.transaction() as s:
        tender = s.get(Tender, tid)
        assert tender.distance_from_cbd_km is None and tender.driving_duration_minutes is None
        assert 'distance_from_cbd_km' not in s.get(Opportunity, tid).overrides


@pytest.mark.parametrize('failure', ['disabled', 'missing_key', 'timeout', 'quota', 'no_route'])
def test_unavailable_routes_keep_office_distance_separate(db, route_config, route_requests, failure):
    cfg = route_config
    if failure == 'disabled':
        cfg = replace(cfg, ors_enabled=False)
    elif failure == 'missing_key':
        cfg = replace(cfg, ors_api_key='')
    calls = route_requests(failure=failure)
    tid = fetch(db, cfg, [raw()])['VP1']
    with db.transaction() as s:
        tender = s.get(Tender, tid)
        tender.latitude, tender.longitude = -33.85, 151.12
        tender.location_verified = True
        tender.location_precision = 'address'
        tender.location_details = {'verified': True, 'state': 'NSW'}
        tender.distance_km = 7.5
    item = o.details(db, cfg, tid)
    assert len(calls) == (0 if failure in ('disabled', 'missing_key') else 2 if failure == 'no_route' else 1)
    assert item['office_distance_km'] == 7.5 and item['location_verified']
    assert item['cbd_distance_origin'] == 'unknown'
    assert 'distance_from_cbd_km' in item['missing_fields']
    for key in ('distance_from_cbd_km', 'driving_duration_minutes', 'distance_source',
                'distance_type', 'route_calculated_at', 'route_attribution'):
        assert item[key] is None


def test_dashboard_reuses_identical_journeys_and_resumes_after_budget(db, route_config, route_requests):
    cfg = replace(route_config, ors_max_calls_per_run=1)
    calls = route_requests()
    ids = fetch(db, cfg, [raw('A'), raw('B'), raw('C')])
    ordered = sorted(ids.values(), reverse=True)
    with db.transaction() as s:
        for index, tid in enumerate(ordered):
            tender = s.get(Tender, tid)
            tender.location_verified = True
            tender.location_precision = 'address'
            tender.location_details = {'verified': True, 'state': 'NSW'}
            tender.latitude = -33.85 if index < 2 else -33.86
            tender.longitude = 151.12
    args = {'tab': 'all', 'max_distance_km': '15'}
    first = o.dashboard(db, cfg, args)
    assert [r['id'] for r in first['results']] == ordered[:2]
    assert first['has_more'] and first['next_cursor'] and len(calls) == 1
    last = o.dashboard(db, cfg, dict(args, cursor=first['next_cursor']))
    assert [r['id'] for r in last['results']] == ordered[2:]
    assert not last['has_more'] and len(calls) == 2


def test_manual_create_assignee_options_and_png(db,cfg):
    uid=user(db); other=user(db,'other@example.com')
    rec=o.create(db,cfg,uid,{'title':'Manually entered opportunity','source':'Phone call','state':'VIC','fit_with':'Custom company',
        'opening_at':'2026-12-11','closing_at':'2099-12-31','assigned_user_id':other,'description':'Manual description','specification_document_count':4})
    assert rec['source_id']=='manual' and rec['assigned_user_id']==other and rec['assigned_person']=='Opportunity estimator'
    assert rec['specification_documents_missing']==4
    assert rec['closing_at']=='2099-12-31' and rec['closing_precision']=='date'
    assert rec['seen_in_latest_collection']
    assert o.dashboard(db,cfg,{'tab':'all'})['count']==1
    rec=o.edit(db,cfg,rec['id'],uid,rec['version'],{'assigned_person':'External estimator'},[])
    assert rec['assigned_user_id'] is None and rec['assigned_person']=='External estimator'
    assert 'External estimator' in o.options(db,cfg)['choices']['assigned_person']
    o.update_options(db,uid,'fit_with',['Ampec','TEC'])
    assert 'Custom company' not in o.options(db,cfg)['choices']['fit_with']
    assert o.details(db,cfg,rec['id'])['fit_with']=='Custom company'
    # Settings updates do not reinterpret previously saved date-only deadlines.
    deadline=rec['deadline_at']; o.update_settings(db,uid,{'timezone':'Australia/Perth'})
    rec=o.edit(db,cfg,rec['id'],uid,rec['version'],{'notes':'Follow up'},[])
    assert rec['deadline_at']==deadline
    with pytest.raises(ValueError): o.edit(db,cfg,rec['id'],uid,rec['version'],{'closing_at':'2025-01-01'},[])
    pytest.importorskip('PIL')
    from PIL import Image
    from app.services.opportunity_image import render_png
    png=render_png(rec,'Australia/Perth'); im=Image.open(png); im.verify()
    assert im.format=='PNG' and im.width==1080 and im.height>1000


def test_source_count_repair_and_304(db,cfg):
    cfg=replace(cfg,electrical_only=True,states=('NSW',),radius_km=0)
    ids=fetch(db,cfg,[raw(),raw('VP2','Road upgrade','WA')])
    with db.transaction() as s:
        state=s.get(SourceState,'vendorpanel'); assert state.last_count==2
        state.last_count=0
    db.initialize()
    with db.transaction() as s: assert s.get(SourceState,'vendorpanel').last_count==2
    class NotModified:
        def collect(self,*a,**k): return FeedResult(not_modified=True,pages=1)
    result=collector.collect(db,cfg,'vendorpanel',adapter=NotModified())
    assert result['status']=='succeeded' and result['result']['retained_candidates']==2
    assert result['result']['selected']==1
    with db.transaction() as s: assert s.get(SourceState,'vendorpanel').last_count==2


def test_additive_schema_and_existing_favourite_import(db,cfg):
    uid=user(db); ids=fetch(db,cfg,[raw()]); id=ids['VP1']
    # Simulate a V2 installation before the opportunity upgrade. No production connection.
    with db.transaction() as s:
        s.add(Favourite(user_id=uid,tender_id=id)); s.delete(s.get(AppSetting,'opportunity_import_v1'))
    with db.engine.begin() as conn:
        Opportunity.__table__.drop(conn)
        conn.exec_driver_sql('ALTER TABLE ti_v1_tender_history DROP COLUMN actor_id')
    assert db.schema_status()['schema']=='incomplete'
    db.initialize(); db.initialize()
    assert db.schema_status()['schema']=='ready' and db.schema_status()['expected_tables']==18
    assert o.details(db,cfg,id)['workflow']=='favourite'
    with db.transaction() as s:
        assert s.get(Favourite,(uid,id)) is not None and s.get(Tender,id).title=='Electrical upgrade'
    item=o.details(db,cfg,id); o.transition(db,cfg,id,uid,item['version'],'discarded')
    db.initialize(); assert o.details(db,cfg,id)['workflow']=='discarded'


def test_cursor_does_not_duplicate_or_skip(db,cfg):
    fetch(db,cfg,[raw(str(n)) for n in range(7)])
    seen=[]; cursor=None
    while True:
        args={'tab':'all','limit':'2'}
        if cursor: args['cursor']=str(cursor)
        page=o.dashboard(db,cfg,args); seen.extend(x['id'] for x in page['results'])
        if not page['has_more']: break
        cursor=page['next_cursor']; assert cursor
    assert len(seen)==len(set(seen))==7
    uid=user(db)
    for index,id in enumerate(seen):
        item=o.edit(db,cfg,id,uid,0,{'closing_at':f'2099-12-{31-index:02d}'},[])
        o.transition(db,cfg,id,uid,item['version'],'favourite')
    ordered=[]; cursor=None
    while True:
        args={'tab':'closing_soon','period':'all','limit':'2'}
        if cursor: args['cursor']=cursor
        page=o.dashboard(db,cfg,args); ordered.extend(x['deadline_at'] for x in page['results'])
        if not page['has_more']: break
        cursor=page['next_cursor']; assert cursor
    assert len(ordered)==7 and ordered==sorted(ordered)


def test_openapi_opportunity_paths_and_binary():
    from app.openapi_schema import build_spec
    spec=build_spec('')
    assert len([p for p in spec['paths'] if p.startswith('/api/opportunities')])==8
    assert spec['paths']['/api/opportunities/{id}/share.png']['get']['responses']['200']['content']['image/png']['schema']['format']=='binary'
    assert spec['paths']['/api/opportunities/{id}']['patch']['security']==[{'UserToken':[]}]


def test_explicit_site_state_extraction(cfg):
    from app.normalization import normalize
    source=cfg.sources['vendorpanel']
    item=normalize(dict(raw(),state=None,location='Melbourne VIC 3000, Australia'),source)
    assert item['state']=='VIC'
    item=normalize(dict(raw(),state=None,organisation='NSW council',location=None),source)
    assert item['state'] is None
