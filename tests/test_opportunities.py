from dataclasses import replace
from datetime import datetime, timedelta
import pytest
from sqlalchemy import select, func, inspect
from app.adapters.base import FeedResult
from app.errors import BusyError
from app.models import Tender, SourceState, now
from app.models_v2 import Opportunity, Favourite, TenderRevision, AppSetting
from app.services import opportunities as o, accounts, collector, queries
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


def test_cbd_distance_no_mandatory_radius_and_manual_edits(db,cfg):
    uid=user(db); cfg=replace(cfg,radius_km=25,base_latitude=-33.84,base_longitude=151.04,geo_checks_per_run=0)
    ids=fetch(db,cfg,[raw(),raw('VP2','Road construction','WA')]); id=ids['VP1']
    item=o.edit(db,cfg,id,uid,0,{'latitude':-33.8731,'longitude':151.2065},[])
    assert item['distance_from_cbd_km']==0 and item['cbd_distance_origin']=='calculated_straight_line'
    assert 'distance_from_cbd_km' not in item['missing_fields']
    assert o.dashboard(db,cfg,{'tab':'opening','period':'all'})['count']==2
    assert o.dashboard(db,cfg,{'tab':'opening','period':'all','max_distance_km':'1'})['count']==1
    assert o.dashboard(db,cfg,{'tab':'opening','period':'all','max_distance_km':'1','include_unknown_distance':'true'})['count']==2
    item=o.edit(db,cfg,id,uid,item['version'],{'location':'Corrected address'},[])
    assert item['latitude'] is None and item['distance_from_cbd_km'] is None
    item=o.edit(db,cfg,id,uid,item['version'],{'distance_from_cbd_km':83.2,'cbd_name':'Custom CBD'},[])
    assert item['distance_from_cbd_km']==83.2 and item['cbd_distance_origin']=='manual'
    assert o.dashboard(db,cfg,{'tab':'opening','period':'all','max_distance_km':'25'})['count']==0
    assert o.dashboard(db,cfg,{'tab':'opening','period':'all','max_distance_km':'100'})['count']==1
    with pytest.raises(ValueError): o.edit(db,cfg,id,uid,item['version'],{'latitude':True},[])
    assert o.details(db,cfg,id)['version']==item['version']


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
    assert db.schema_status()['schema']=='ready' and db.schema_status()['expected_tables']==16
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
