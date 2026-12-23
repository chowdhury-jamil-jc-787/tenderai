"""Cross-source regressions using isolated SQLite, no remote credentials or network."""
import json
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial

import httpx
import pytest
from sqlalchemy import select, func

from app.main import create_app
from app.models import Tender, NTTender, SourceState, now
from app.models_v2 import Favourite, Opportunity, TenderRevision
from app.services import collector, lifecycle, opportunities as ops
from app.services.gemini_location import GeminiLocationService
from app.services.ors_routes import ATTRIBUTION, ORSRoutesService
from app.services.location import LocationResolver
from app.services.paged_tender_queries import mobile_page
from app.adapters.registry import adapter_for
from app.adapters.vic_html import parse_listing
from test_nt_html import FixtureAdapter
from test_v2 import Feed, raw
from test_v2_api import new, login, headers

ROUTE = '/api/tenders/all'


@pytest.fixture
def policy(cfg):
    return replace(cfg, electrical_ingest=True, nt_workflow=True, geo_checks_per_run=0)


def collect(db, cfg, rows, source='vendorpanel'):
    job = collector.collect(db, cfg, source, adapter=Feed(rows))
    assert job['status'] == 'succeeded', job['error']
    return job['result']


def client_user(db, cfg):
    c = create_app(cfg, db).test_client()
    new(db, 'member@example.com', 'estimator')
    return c, headers(login(c, 'member@example.com')['access_token'])


@pytest.mark.parametrize('source', ['vendorpanel', 'wa_tenders', 'austender'])
def test_policy_before_database(db, policy, source):
    first = raw('a', 'New high-voltage substation')
    second = raw('b', 'Road regrading')
    result = collect(db, policy, [first, second, first], source)
    assert result['skipped_non_electrical'] == 1
    assert result['duplicates_in_response'] == 1
    assert result['new'] == 1 and 'Road regrading' not in str(result)
    assert collect(db, policy, [first], source)['unchanged'] == 1
    with db.transaction() as s:
        assert list(s.scalars(select(Tender.external_id))) == ['a']


def test_cross_source_star_and_overrides(db, policy):
    collect(db, policy, [raw('one')])
    nt = FixtureAdapter(policy.sources['nt_tenders'])
    assert collector.collect(db,policy,'nt_tenders',adapter=nt)['status']=='succeeded'
    c, auth = client_user(db, policy)
    def page(**args):
        r=c.post(ROUTE, headers=auth, json=args)
        assert r.status_code == 200, r.json
        return r.json
    items = page()['results']
    assert len(items) == 8
    a = next(i for i in items if i['source_id']=='nt_tenders' and i['id']==1)
    b = next(i for i in items if i['source_id']=='vendorpanel')
    assert b['id'] == a['id'] and b['opportunity_id'] != a['opportunity_id']
    assert c.put(a['favorite_url'],headers=headers(policy.read_key)).status_code==401
    for _ in range(2):
        assert c.put(a['favorite_url'],headers=auth).status_code==200
    assert c.get('/api/favourites', headers=auth).json['results'][0]['source_id']=='nt_tenders'
    assert [i['combined_id'] for i in page(tab='favorite')['results']]==[a['combined_id']]
    assert page(summary_only=True)['tab_counts']['favorite']==1
    assert c.delete(a['favorite_url'],headers=auth).status_code==200
    assert page(tab='favorite')['total']==0
    path = '/api/opportunities/'+str(a['opportunity_id'])
    edit = dict(title='Revised north job', fit_with='TEC', goes_with='Electrical team',
                assigned_person='Project owner', distance_from_cbd_km=0, notes='Internal only')
    updated = c.patch(path, headers=auth, json={'version':0,'fields':edit})
    assert updated.status_code==200,updated.json
    assert collector.collect(db,policy,'nt_tenders',adapter=nt)['status']=='succeeded'
    item = page(q='Revised north', fit_with='TEC')['results'][0]
    assert item['distance_from_cbd_km']==0 and item['goes_with']=='Electrical team'
    assert page(summary_only=True,q='no such project')['source_counts']['nt_tenders']==0
    assert page(summary_only=True,fit_keys=[])['tab_counts']['opening']==0
    assert c.post(ROUTE,headers=headers(policy.read_key),json={'q':'Revised north'}).json['total']==0
    assert c.get(item['share_url'],headers=auth).data.startswith(b'\x89PNG')
    for version,workflow in enumerate(['favourite','discarded','restore','submitted'],1):
        result=c.post(path+'/workflow',headers=auth,json={'workflow':workflow,'version':version})
        assert result.status_code==200,result.json
        assert page(tab='favorite')['total']==int(workflow in ('favourite','restore'))
    assert page(tab='all',q='Revised north')['results'][0]['is_submitted']
    assert page(tab='opening',q='Revised north')['count']==0
    reset=c.patch(path,headers=auth,json={'version':5,'reset':['title']})
    assert reset.json['result']['title']==a['title']


def test_backfill_and_cursors(db, cfg, policy):
    assert collector.collect(db,cfg,'nt_tenders',adapter=FixtureAdapter(cfg.sources['nt_tenders']))['status']=='succeeded'
    assert lifecycle.link_nt(db,policy)==7
    assert lifecycle.link_nt(db,policy)==0
    collect(db,policy,[raw(str(i),published_at='14/12/2026') for i in range(5)])
    c=create_app(policy,db).test_client()
    h=headers(policy.read_key)
    for method in ('get','post'):
        seen=set()
        params=dict(limit=2,tab='all',published_date='2026-12-14')
        for _ in range(10):
            resp=c.get(ROUTE,headers=h,query_string=params) if method=='get' else c.post(ROUTE,headers=h,json=params)
            assert resp.status_code==200,resp.json
            for row in resp.json['results']:
                assert row['combined_id'] not in seen
                seen.add(row['combined_id'])
            if not resp.json['has_more']:
                assert resp.json['next_cursor'] is None
                break
            params['cursor']=resp.json['next_cursor']
        assert len(seen)==12


def test_days_and_retention(db, policy):
    at=datetime(2026,12,18,8)
    collect(db,policy,[raw('recent',published_at='2026-12-08'),raw('miss'),
                       dict(raw('old',published_at='2026-12-07'),closing_at='2026-12-07 16:00'),dict(raw('pf',published_at='2026-12-07'),closing_at='2026-12-07 16:00'),
                       dict(raw('tf',published_at='2026-12-07'),closing_at='2026-12-07 16:00')])
    new(db,'retention@example.com','viewer')
    with db.transaction() as s:
        ids={r.external_id:r.id for r in s.scalars(select(Tender))}
        s.add(Favourite(user_id=1,tender_id=ids['pf']))
        s.add(Opportunity(tender_id=ids['tf'], workflow='favourite', overrides={},version=1))
    p=replace(policy,retention_days=10)
    assert lifecycle.clean(db,p,at=at)['count']==1
    assert lifecycle.daily_cleanup(db,p,at=at-timedelta(seconds=1)) is None
    assert lifecycle.daily_cleanup(db,p,at=at)['count']==1
    assert lifecycle.daily_cleanup(db,p,at=at) is None
    with db.transaction() as s:
        assert set(s.scalars(select(Tender.external_id)))=={'recent','miss','pf','tf'}
        assert not s.scalar(select(TenderRevision).where(TenderRevision.tender_id==ids['old']))
    assert collect(db,p,[dict(raw('very-old',published_at='2001-01-01'),closing_at='2001-02-01')])['expired_skipped']==1


def test_scheduler(db,policy,monkeypatch):
    cfg=replace(policy,daily_collection=True)
    at=datetime(2031,1,1,8)
    monkeypatch.setattr(collector, 'now', lambda:at-timedelta(seconds=1))
    assert collector.due_sources(db,cfg)==[]
    monkeypatch.setattr(collector, 'now', lambda:at)
    assert len(collector.due_sources(db, cfg)) == 7
    assert collector.collect(db,cfg,'vendorpanel',scheduled=True,adapter=Feed([raw()]))['status']=='succeeded'
    monkeypatch.setattr(collector,'now',lambda:at+timedelta(hours=3))
    assert 'vendorpanel' not in collector.due_sources(db,cfg)
    assert collector.collect(db,cfg,'vendorpanel',scheduled=True,adapter=Feed([raw()])) is None
    monkeypatch.setattr(collector,'now',lambda:at+timedelta(days=1))
    assert 'vendorpanel' in collector.due_sources(db,cfg)


@pytest.fixture
def driving(policy, monkeypatch):
    """Keep the real route builder, unit conversions and response parser offline."""
    cfg = replace(policy, ors_enabled=True, ors_api_key='offline-routes',
                  gemini_location_enabled=False)
    calls = []

    def block_http(self, request):
        pytest.fail('Unexpected live request during an offline tender test')

    def respond(request):
        assert request.method == 'POST'
        assert str(request.url) == 'https://api.heigit.org/openrouteservice/v2/directions/driving-car'
        assert request.headers['Authorization'] == cfg.ors_api_key
        body = json.loads(request.content)
        assert body == dict(coordinates=body['coordinates'], units='m', instructions=False, geometry=False)
        start, end = (dict(longitude=lon, latitude=lat) for lon, lat in body['coordinates'])
        calls.append((start, end))
        # Synthetic provider values, deliberately distinct from office distances.
        if start == end:
            metres, seconds = 0, 0
        elif end == {'latitude': -35.02, 'longitude': 117.88}:
            metres, seconds = 418250, 16530
        else:
            metres, seconds = 12450, 930
        return httpx.Response(200, json={'routes': [
            {'summary': {'distance': metres, 'duration': seconds}}
        ]})

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', block_http)
    monkeypatch.setattr(ops, 'ORSRoutesService', partial(
        ORSRoutesService, transport=httpx.MockTransport(respond)))
    return cfg, calls


def _page(client, cfg, method, **args):
    auth = headers(cfg.read_key)
    if method == 'get':
        response = client.get(ROUTE, headers=auth, query_string=args)
    else:
        response = client.post(ROUTE, headers=auth, json=args)
    assert response.status_code == 200, response.json
    assert b'offline-routes' not in response.data and b'offline-gemini' not in response.data
    return response.json


def _cbd_point(state):
    return {key: ops.CBD[state][key] for key in ('latitude', 'longitude')}


@pytest.mark.parametrize('method', ['get', 'post'])
def test_national_cbd(db, driving, monkeypatch, method):
    cfg, calls = driving
    cfg = replace(cfg, geo_checks_per_run=3, base_latitude=-33.8, base_longitude=151.1)

    def fake(self, names, kinds):
        if names[0] == 'Albany':
            return [('albany', 'locality', 'WA', -35.02, 117.88)]
        return []

    monkeypatch.setattr(LocationResolver, '_gazetteer', fake)
    collect(db, cfg, [raw('A', state='WA', location='Albany WA'),
                      raw('B', state='WA', location='Peel, Perth')], 'wa_tenders')
    client = create_app(cfg, db).test_client()
    summary = _page(client, cfg, method, summary_only=True)
    assert summary['tab_counts']['opening'] == 2 and 'results' not in summary
    assert calls == []

    page = _page(client, cfg, method, source_id='wa_tenders')
    rows = {r['external_id']: r for r in page['results']}
    assert set(rows) == {'A', 'B'}
    assert calls[:1] == [(_cbd_point('WA'), {'latitude': -35.02, 'longitude': 117.88})]
    assert calls[1:] == [calls[0][::-1]]
    site = rows['A']
    assert site['state'] == 'WA' and site['cbd_name'] == 'Perth CBD'
    assert site['location_verified'] and site['location_precision'] == 'gazetteer_locality'
    assert site['route_status'] == 'available' and site['distance_type'] == 'driving'
    assert site['distance_source'] == site['cbd_distance_origin'] == 'openrouteservice'
    assert site['distance_from_cbd_km'] == pytest.approx(418.25)
    assert site['driving_duration_minutes'] == pytest.approx(275.5)
    assert site['route_attribution'] == ATTRIBUTION and site['route_calculated_at'].endswith('Z')
    assert 'distance_from_cbd_km' not in site['missing_fields']
    assert site['office_distance_km'] == site['distance_km'] > 3000
    assert rows['B']['route_status'] == 'unverified_site'
    assert rows['B']['distance_from_cbd_km'] is None and rows['B']['driving_duration_minutes'] is None
    assert 'distance_from_cbd_km' in rows['B']['missing_fields']
    with db.transaction() as s:
        saved = s.get(Tender, site['id'])
        assert saved.distance_from_cbd_km is None and saved.driving_duration_minutes is None


@pytest.mark.parametrize('method', ['get', 'post'])
def test_route_cache_and_shared_limit_on_combined_page(db, driving, method):
    cfg, calls = driving
    cfg = replace(cfg, ors_max_calls_per_day=1, ors_cache_seconds=120)
    collect(db, cfg, [raw('VP1')])
    with db.transaction() as session:
        row = session.scalar(select(Tender))
        row.latitude, row.longitude = -33.85, 151.12
        row.location_verified, row.location_precision = True, 'address'
        row.location_details = {'verified': True, 'state': 'NSW'}
    client = create_app(cfg, db).test_client()
    for _ in range(2):
        item = _page(client, cfg, method)['results'][0]
        assert item['route_status'] == 'available'
    assert len(calls) == 1
    with db.transaction() as session:
        session.scalar(select(Tender)).longitude = 151.18
    item = _page(client, cfg, method)['results'][0]
    assert item['route_status'] == 'limited' and len(calls) == 1
    assert item['distance_from_cbd_km'] is None and item['driving_duration_minutes'] is None


@pytest.mark.parametrize('method', ['get', 'post'])
def test_verified_gemini_site_on_combined_page(db, driving, monkeypatch, method):
    cfg, calls = driving
    cfg = replace(cfg, geo_checks_per_run=3, gemini_location_enabled=True,
                  gemini_api_key='offline-gemini', base_latitude=-33.84575, base_longitude=151.04187)

    def extract(self, notice, timeout):
        return dict(status='single', evidence_index=0, street='', suburb='Darwin',
                    state='NT', postcode='0800')

    def gazetteer(self, names, kinds):
        if names[0].casefold() == 'darwin':
            return [('darwin', 'locality', 'NT', -12.45, 130.85)]
        return []

    monkeypatch.setattr(GeminiLocationService, '_request', extract)
    monkeypatch.setattr(LocationResolver, '_gazetteer', gazetteer)
    feed = [raw('VP1', 'Electrical upgrade — Darwin NT 0800', None)]
    first = collect(db, cfg, feed)
    assert first['gemini_calls'] == first['gemini_verified'] == 1
    assert collect(db, cfg, feed)['gemini_calls'] == 0
    assert not calls

    client = create_app(cfg, db).test_client()
    item, = _page(client, cfg, method, state='NT')['results']
    assert item['location_source'] == 'gemini' and item['location_verified']
    assert (item['suburb'], item['state'], item['postcode']) == ('Darwin', 'NT', '0800')
    assert item['cbd_name'] == 'Darwin CBD' and item['route_status'] == 'available'
    assert item['distance_from_cbd_km'] == pytest.approx(12.45)
    assert item['driving_duration_minutes'] == pytest.approx(15.5)
    assert calls[:1] == [(_cbd_point('NT'), {'latitude': -12.45, 'longitude': 130.85})]
    assert calls[1:] == [calls[0][::-1]]
    assert not {'location_details', 'location_input_hash', 'route_input_hash', 'raw_payload'} & item.keys()


@pytest.mark.parametrize('method', ['get', 'post'])
def test_route_budget_keeps_mixed_storage_cursors(db, driving, method):
    cfg, calls = driving
    cfg = replace(cfg, ors_max_calls_per_run=1)
    collect(db, cfg, [raw('VP1'), raw('VP2')])
    collect(db, cfg, [dict(raw('NT1', state='NT'), categories=['Electrical/Mechanical'])], 'nt_tenders')
    with db.transaction() as s:
        shared = list(s.scalars(select(Tender).where(Tender.source_id == 'vendorpanel')))
        nt = s.scalar(select(NTTender))
        assert len(shared) == 2 and nt is not None
        # Tie the publication dates so POST uses combined_id as the tiebreaker.
        # GET already orders by combined_id, independent of collection timing.
        for t in shared + [nt]:
            t.published_at = datetime(2026, 12, 14, 8)
            t.latitude, t.longitude = (-12.45, 130.85) if t is nt else (-33.85, 151.12)
            t.location_verified = True
            t.location_precision = 'address'
            t.location_details = {'verified': True, 'state': t.state}

    client = create_app(cfg, db).test_client()
    first = _page(client, cfg, method, limit=3, tab='all')
    assert first['total'] == 3 and first['count'] == 2 and first['has_more']
    assert len(calls) == 1 and calls[0][0] == _cbd_point('NSW')
    assert isinstance(first['next_cursor'], int if method == 'get' else str)
    last = _page(client, cfg, method, limit=3, tab='all', cursor=first['next_cursor'])
    assert last['count'] == 1 and last['results'][0]['storage'] == 'nt'
    assert len(calls) == 2 and calls[1][0] == _cbd_point('NT')
    assert not last['has_more'] and last['next_cursor'] is None
    items = first['results'] + last['results']
    assert len({r['combined_id'] for r in items}) == 3
    assert all(r['route_status'] == 'available' for r in items)


def test_vic_parser_and_shared_storage(db,policy):
    html=b'''<div class="paging">Records: 1</div><table><tr id="tenderRow321" data-tender-code="V123"><td>
    <a class="tenderRowTitle" href="/tender/view?id=321">Replacement components</a>
    <span class="tender-row-state">Open</span><span class="opening_date">14/12/2026</span>
    <span class="closing_date">14/12/2099</span><div class="line-item-detail">Issued by: Agency</div>
    <div class="line-item-detail">UNSPSC 1: 32000000 - Electronic Components and Supplies - 100%</div></td></tr></table>'''
    rows,next_page,total=parse_listing(html)
    assert total==1 and not next_page
    assert collect(db,policy,rows,'vic_tenders')['new']==1
    result=mobile_page(db,policy,{'source_id':'vic_tenders','published_date':'2026-12-14'})
    assert result['results'][0]['storage']=='shared'
    assert mobile_page(db,policy,{'published_date':'2026-12-15'})['total']==0


def test_closing_cursor_and_filters(db,policy):
    deadline=(now()+timedelta(hours=18)).isoformat()+'Z'
    collect(db,policy,[dict(raw(str(k)),closing_at=deadline) for k in range(7)])
    assert mobile_page(db,policy,{'summary_only':True})['tab_counts']['closing_soon']==7
    args={'tab':'closing_soon','limit':2}
    ids=[]
    while True:
        result=mobile_page(db,policy,args)
        ids.extend(t['combined_id'] for t in result['results'])
        if not result['has_more']:
            break
        args['cursor']=result['next_cursor']
    assert len(set(ids))==len(ids)==7


def test_wa_html_details_cache_and_missing_dates(db,policy,monkeypatch):
    monkeypatch.setenv("WA_PORTAL_READER","http")
    from app.http import FeedClient, Response
    from app.config import WA_URL
    from app.adapters.wa_html import WA_HOME
    from app.adapters.wa_html import saved_details
    listing=b'''<table id="tenderSearchResultsTable"><tbody>
    <tr><td>WA Agency</td><td>Infrastructure</td>
    <td><b>WA1</b><span class="tenderState">Current</span><br>Request</td>
    <td><a href="/watenders/tender/display/tender-details.action?id=1&amp;CSRFNONCE=temporary">Replacement works</a></td>
    <td><span class="SUMMARY_CLOSINGDATE">1 Feb, 2099 2:30 PM</span></td></tr></tbody></table>'''
    detail=b'''<table id="tbtitle"></table><table>
      <tr><td>Status:</td><td>Current</td></tr><tr><td>Number:</td><td>WA1</td></tr>
      <tr><td>UNSPSC:</td><td>Electrical equipment - (100%)</td></tr>
      <tr><td>Region/s:</td><td>Perth Metropolitan</td></tr></table>'''
    calls=[]
    def get(self,url,accept,validators=None):
        calls.append(url)
        if url == WA_HOME:
            return Response(f'<a href="{WA_URL}">New This Week</a>'.encode(), url)
        return Response(listing if url==WA_URL else detail,url)
    monkeypatch.setattr(FeedClient,'get',get)
    run=collector.collect(db,policy,'wa_tenders')
    assert run['status']=='succeeded' and run['result']['new']==1
    item=mobile_page(db,policy,{'source_id':'wa_tenders'})['results'][0]
    assert 'CSRFNONCE' not in item['tender_url'] and item['opening_at'] is None
    assert item['closing_at']=='2099-02-01T06:30:00Z' and item['distance_from_cbd_km'] is None
    assert saved_details(db,['1'])['1'][1]['regions']==['Perth Metropolitan']
    with db.transaction() as s:
        state=s.get(SourceState,'wa_tenders')
        state.last_attempt_at=state.next_fetch_at=now()-timedelta(hours=3)
    assert collector.collect(db,policy,'wa_tenders')['result']['unchanged']==1
    assert calls.count(WA_HOME)==calls.count(WA_URL)==2 and len(calls)==5


@pytest.mark.parametrize('state,city', [('NSW','Sydney'),('NT','Darwin'),('ACT','Canberra'),('WA','Perth'),
    ('SA','Adelaide'),('TAS','Hobart'),('VIC','Melbourne'),('QLD','Brisbane')])
def test_cbd_reference_and_nulls(db, driving, state, city):
    cfg, calls = driving
    point = _cbd_point(state)
    collect(db, cfg, [raw(state, state=state)])
    with db.transaction() as s:
        t = s.scalar(select(Tender))
        t.location_verified = True
        t.location_precision = 'address'
        t.location_details = {'verified': True, 'state': state, 'sites': [point]}
        t.latitude = point['latitude']
        t.longitude = point['longitude']

    # Coincident coordinates alone do not prove a measured zero.
    disabled = mobile_page(db, replace(cfg, ors_enabled=False), {})['results'][0]
    assert city in disabled['cbd_name'] and disabled['route_status'] == 'disabled'
    assert disabled['distance_from_cbd_km'] is None and disabled['driving_duration_minutes'] is None
    assert 'distance_from_cbd_km' in disabled['missing_fields'] and not calls

    item = mobile_page(db, cfg, {})['results'][0]
    assert calls == [(point, point), (point, point)]
    assert item['state_capital'] == city
    assert item['distance_to_cbd_km'] == item['driving_duration_to_cbd_minutes'] == 0
    assert item['state'] == state and city in item['cbd_name']
    assert (item['cbd_latitude'], item['cbd_longitude']) == (point['latitude'], point['longitude'])
    assert item['route_status'] == 'available' and item['distance_type'] == 'driving'
    assert item['distance_source'] == 'openrouteservice'
    assert item['distance_from_cbd_km'] == item['driving_duration_minutes'] == 0
    assert 'distance_from_cbd_km' not in item['missing_fields']
    assert item['opening_at'] is None and item['assigned_person'] is None


def test_expire_nt_pair_only_once(db,policy):
    collector.collect(db,policy,'nt_tenders',adapter=FixtureAdapter(policy.sources['nt_tenders']))
    with db.transaction() as s:
        saved=s.scalar(select(Tender).order_by(Tender.id))
        for model in (Tender, NTTender):
            for r in s.scalars(select(model)):
                r.expires_at = datetime(2026, 12, 1)
        s.add(Opportunity(tender_id=saved.id, workflow='favourite', overrides={},version=1))
    report=lifecycle.clean(db,replace(policy,retention_days=10),apply=True,at=datetime(2027,1,5))
    assert report['count']==6
    with db.transaction() as s:
        assert list(s.scalars(select(Tender.identity_key)))==list(s.scalars(select(NTTender.identity_key)))==[saved.identity_key]


def test_manual_missing_release_date_wa_and_audit(db,policy):
    collect(db,policy,[raw('W2',state='WA')],'wa_tenders')
    c,h=client_user(db,policy)
    path='/api/opportunities/1'
    fields={'opening_at':'2026-12-18','title':'Manual title','assigned_person':'Team A'}
    assert c.patch(path,headers=h,json={'version':0,'fields':fields}).status_code==200
    assert c.patch(path,headers=h,json={'version':0,'fields':fields}).status_code==409
    collect(db,policy,[raw('W2',state='WA',title='New electrical title')],'wa_tenders')
    item=c.post(ROUTE,headers=h,json={'published_date':'2026-12-18','assigned_person':'Team A'}).json
    assert item['total']==1 and item['results'][0]['title']=='Manual title'
    assert c.get(path,headers=h).json['result']['fetched_values']['title']=='New electrical title'
    assert c.get(path+'/history',headers=h).json['count']>=3


# Public WA searches return Perth calendar dates. Keep these fixtures offline
# so release-day matching and mobile filters can run on every deployment.
_WA_NOTICES = (('71760', 'EMHS202616173'), ('71801', 'SMT2026276'))


def _wa_search(rows, start=None, end=None):
    form = ''
    if start:
        form = f"""<form id="searchCriteriaForm">
        <input name="openingDateFromString" value="{start}">
        <input name="openingDateToString" value="{end or start}"></form>"""
    if not rows:
        return (form + '<div class="searchResultsMessage">No results found.</div>').encode()
    body = ''.join(f"""<tr><td>WA Agency</td><td>Electrical equipment</td>
        <td><b>{ref}</b><span class="tenderState">Current</span><br>Request</td>
        <td><a href="/watenders/tender/display/tender-details.action?id={key}&amp;CSRFNONCE=temporary">
        Electrical works {ref}</a></td>
        <td><span class="SUMMARY_CLOSINGDATE">1 Feb, 2027 2:30 PM</span></td></tr>"""
        for key, ref in rows)
    return (form + '<table id="tenderSearchResultsTable"><tbody>' + body + '</tbody></table>').encode()


@pytest.fixture
def wa_portal(monkeypatch):
    """Serve a weekly search, per-day results and notices without release fields."""
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    from app.config import WA_URL
    from app.adapters.wa_html import WA_HOME
    from app.errors import FetchError
    from app.http import FeedClient, Response

    portal = SimpleNamespace(
        weekly=_wa_search(_WA_NOTICES, '13/12/2026', '20/12/2026'),
        days={'14/12/2026': _wa_search(_WA_NOTICES[:1], '14/12/2026'),
              '16/12/2026': _wa_search(_WA_NOTICES[1:], '16/12/2026')},
        searches=[], details=[], refused=False, release_field='',
    )

    def get(self, url, accept, validators=None):
        if url == WA_HOME:
            return Response(f'<a href="{WA_URL}">New This Week</a>'.encode(), url)
        if url == WA_URL:
            return Response(portal.weekly, url)
        target = urlsplit(url)
        assert target.scheme == 'https' and target.netloc == 'www.tenders.wa.gov.au'
        query = parse_qs(target.query)
        assert 'CSRFNONCE' not in query
        if target.path == urlsplit(WA_URL).path:
            assert query['action'] == ['do-advanced-tender-search']
            assert query['state'] == ['Open']
            day, = query['openingDateFromString']
            assert query['openingDateToString'] == [day]
            portal.searches.append(day)
            if portal.refused:
                raise FetchError('HTTP 403 (test)')
            return Response(portal.days.get(day, _wa_search([], day)), url)
        assert target.path == '/watenders/tender/display/tender-details.action'
        key, = query['id']
        portal.details.append(key)
        ref = dict(_WA_NOTICES)[key]
        return Response(f"""<table id="tbtitle"></table><table>
            <tr><td>Number:</td><td>{ref}</td></tr>
            <tr><td>Status:</td><td>Current</td></tr>
            {portal.release_field}</table>
            <span class="SMALL_GRAY">(Ver 1 - 12 Dec, 2026)</span>""".encode(), url)

    monkeypatch.setattr(FeedClient, 'get', get)
    return portal


def test_wa_release_backfill_and_mobile_dates(db, policy, monkeypatch, wa_portal):
    monkeypatch.setenv("WA_PORTAL_READER","http")
    """An existing undated record must keep its ID and deadline after backfill."""
    from app.services import paged_tender_queries

    at = datetime(2026, 12, 20, 10)
    monkeypatch.setattr(collector, 'now', lambda: at)
    monkeypatch.setattr(paged_tender_queries, 'now', lambda: at)
    cfg = replace(policy, retention_days=10)
    client = create_app(cfg, db).test_client()
    source = 'wa_tenders'

    def run():
        with db.transaction() as session:
            state = session.get(SourceState, source)
            state.next_fetch_at = at
            state.last_attempt_at = at - timedelta(days=1)
        job = collector.collect(db, cfg, source)
        assert job['status'] == 'succeeded', job['error']
        return job['result']

    def page(**filters):
        body = {'source_id': source, 'tab': 'opening', **filters}
        response = client.post(ROUTE, headers=headers(cfg.read_key), json=body)
        assert response.status_code == 200, response.json
        return response.json

    dates = dict(published_from='2026-12-10', published_to='2026-12-20')
    weekly = wa_portal.weekly
    wa_portal.weekly = _wa_search(_WA_NOTICES)
    assert run()['new'] == 2
    original = page()['results']
    assert len(original) == 2 and all(row['opening_at'] is None for row in original)
    assert page(**dates)['total'] == 0
    assert len(wa_portal.details) == 2

    # Reuse the undated details already in the DB and obtain dates from the search.
    wa_portal.weekly = weekly
    result = run()
    assert (result['new'], result['updated'], result['unchanged']) == (0, 2, 0)
    assert len(wa_portal.details) == 2
    assert set(wa_portal.searches) == {f'{day}/12/2026' for day in range(13, 21)}
    assert len(wa_portal.searches) == 8
    assert page()['total'] == 2
    saved = page(**dates)
    assert saved['total'] == saved['source_counts'][source] == 2
    assert {(r['id'], r['reference_no'], r['closing_at']) for r in saved['results']} == {
        (r['id'], r['reference_no'], r['closing_at']) for r in original}
    summary = page(source_id='all', summary_only=True, **dates)
    assert summary['tab_counts']['opening'] == summary['source_counts'][source] == 2
    assert page(published_from='2026-12-14', published_to='2026-12-16')['total'] == 2

    # Perth midnight falls on the previous UTC date.
    for day, ref, stamp in [('14', 'EMHS202616173', '2026-12-13T16:00:00Z'),
                            ('16', 'SMT2026276', '2026-12-15T16:00:00Z')]:
        row, = page(published_date=f'2026-12-{day}')['results']
        assert row['reference_no'] == ref
        assert row['opening_at'] == row['published_at'] == stamp
    assert page(published_date='2026-12-15')['total'] == 0

    # Even a fresh detail response without release fields must preserve verified dates.
    with db.transaction() as session:
        for row in session.scalars(select(Tender).where(Tender.source_id == source)):
            fields = {**row.raw_payload['fields'], 'detail_checked_at': '2000-01-01T00:00:00'}
            row.raw_payload = {**row.raw_payload, 'fields': fields}
    wa_portal.searches.clear()
    wa_portal.details.clear()
    assert run()['unchanged'] == 2
    assert not wa_portal.searches and len(wa_portal.details) == 2
    assert page(**dates)['total'] == 2
    preview = lifecycle.clean(db, cfg, at=datetime(2026, 12, 25, 8), apply=False)
    assert preview['by_source'][source] == 0  # Both deadlines are still ahead.


@pytest.mark.parametrize('case', ['wrong_day', 'wrong_id', 'wrong_ref', 'conflict', 'refusal'])
def test_wa_rejects_unverified_release_dates(policy, wa_portal, case):
    day = '14/12/2026'
    if case == 'wrong_day':
        wa_portal.days[day] = _wa_search(_WA_NOTICES[:1], '15/12/2026')
    elif case == 'wrong_id':
        wa_portal.days[day] = _wa_search([('99999', 'EMHS202616173')], day)
    elif case == 'wrong_ref':
        wa_portal.days[day] = _wa_search([('71760', 'OTHER')], day)
    elif case == 'conflict':
        wa_portal.days['15/12/2026'] = _wa_search(_WA_NOTICES[:1], '15/12/2026')
    else:
        wa_portal.refused = True
    feed = adapter_for(policy.sources['wa_tenders']).collect(policy)
    assert len(feed.records) == 2 and feed.warnings
    assert wa_portal.searches
    assert next(r for r in feed.records if r['external_id'] == '71760').get('published_at') is None
    if case == 'refusal':
        assert len(wa_portal.searches) == 1 and not wa_portal.details
    if case in ('wrong_id', 'wrong_ref', 'conflict'):
        assert next(r for r in feed.records if r['external_id'] == '71801')['published_at'] == '2026-12-16'


def test_wa_explicit_detail_release_takes_priority(policy, wa_portal):
    wa_portal.release_field = '<tr><th>Release Date:</th><td>14 Dec, 2026 9:30 AM</td></tr>'
    wa_portal.weekly = _wa_search(_WA_NOTICES[:1], '13/12/2026', '20/12/2026')
    feed = adapter_for(policy.sources['wa_tenders']).collect(policy)
    row, = feed.records
    assert row['published_at'] == '14 Dec, 2026 9:30 AM'
    assert row['raw_payload']['published_origin'] == 'WA detail'
