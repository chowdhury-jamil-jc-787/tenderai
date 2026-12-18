"""Cross-source regressions using isolated SQLite, no remote credentials or network."""
from dataclasses import replace
from datetime import datetime, timedelta
from sqlalchemy import select, func
import pytest

from app.main import create_app
from app.models import Tender, NTTender, SourceState, now
from app.models_v2 import Favourite, Opportunity, TenderRevision
from app.services import collector, lifecycle, opportunities as ops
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
                       raw('old',published_at='2026-12-07'),raw('pf',published_at='2026-12-07'),
                       raw('tf',published_at='2026-12-07')])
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
    assert collect(db,p,[raw('very-old',published_at='2001-01-01')])['expired_skipped']==1


def test_scheduler(db,policy,monkeypatch):
    cfg=replace(policy,daily_collection=True)
    at=datetime(2031,1,1,8)
    monkeypatch.setattr(collector, 'now', lambda:at-timedelta(seconds=1))
    assert collector.due_sources(db,cfg)==[]
    monkeypatch.setattr(collector, 'now', lambda:at)
    assert len(collector.due_sources(db,cfg))==5
    assert collector.collect(db,cfg,'vendorpanel',scheduled=True,adapter=Feed([raw()]))['status']=='succeeded'
    monkeypatch.setattr(collector,'now',lambda:at+timedelta(hours=3))
    assert 'vendorpanel' not in collector.due_sources(db,cfg)
    assert collector.collect(db,cfg,'vendorpanel',scheduled=True,adapter=Feed([raw()])) is None
    monkeypatch.setattr(collector,'now',lambda:at+timedelta(days=1))
    assert 'vendorpanel' in collector.due_sources(db,cfg)


def test_national_cbd(db,policy,monkeypatch):
    cfg=replace(policy,geo_checks_per_run=3,base_latitude=-33.8,base_longitude=151.1)
    def fake(self,names,kinds):
        if names[0]=='Albany':
            return [('albany','locality','WA',-35.02,117.88)]
        return []
    monkeypatch.setattr(LocationResolver,'_gazetteer',fake)
    collect(db,cfg,[raw('A',state='WA',location='Albany WA'),raw('B',state='WA',location='Peel, Perth')],'wa_tenders')
    rows={r['external_id']:r for r in mobile_page(db,cfg,{})['results']}
    assert rows['A']['cbd_name']=='Perth CBD'
    assert 380<rows['A']['distance_from_cbd_km']<410
    assert rows['A']['office_distance_km']>3000
    assert rows['B']['distance_from_cbd_km'] is None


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
    from app.http import FeedClient, Response
    from app.config import WA_URL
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
    assert calls.count(WA_URL)==2 and len(calls)==3


@pytest.mark.parametrize('state,city', [('NSW','Sydney'),('NT','Darwin'),('ACT','Canberra'),('WA','Perth'),
    ('SA','Adelaide'),('TAS','Hobart'),('VIC','Melbourne'),('QLD','Brisbane')])
def test_cbd_reference_and_nulls(db,policy,state,city):
    cfg=ops.CBD[state]
    row=raw(state,state=state)
    collect(db,policy,[row])
    with db.transaction() as s:
        t=s.scalar(select(Tender))
        t.location_verified=True
        t.latitude=cfg['latitude']
        t.longitude=cfg['longitude']
    item=mobile_page(db,policy,{})['results'][0]
    assert city in item['cbd_name'] and item['distance_from_cbd_km']==0
    assert item['opening_at'] is None and item['assigned_person'] is None


def test_expire_nt_pair_only_once(db,policy):
    collector.collect(db,policy,'nt_tenders',adapter=FixtureAdapter(policy.sources['nt_tenders']))
    with db.transaction() as s:
        saved=s.scalar(select(Tender).order_by(Tender.id))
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
