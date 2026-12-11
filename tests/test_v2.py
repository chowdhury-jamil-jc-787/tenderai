from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import pytest
from sqlalchemy import select, inspect, func
from app.adapters.base import FeedResult
from app.adapters.registry import adapter_for
from app.models import Tender, SourceState, now
from app.models_v2 import User, UserSession, TenderRevision, LocationCache, RateBucket
from app.services import accounts as a, collector, queries as q, settings_service as ss
from app.openapi_schema import build_spec


class Feed:
    def __init__(self, rows): self.rows=rows
    def collect(self, cfg, capture=None): return FeedResult(self.rows, pages=1)


def raw(id='VP1',title='Electrical upgrade',state='NSW',**kw):
    return dict(external_id=id,title=title,organisation='Fixture buyer',country='Australia',state=state,
        description='Fixture project',status='open',closing_at='2099-12-31T15:00:00+11:00',
        categories=['Electrical'] if 'Electrical' in title else ['Roads'],
        tender_url='https://www.vendorpanel.com.au/PublicTenders.aspx',**kw)


def test_collect_all_even_when_business_rejected(db,cfg):
    cfg=replace(cfg,electrical_only=True,states=('NSW',),statuses=('open',))
    result=collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(),raw('VP2','Road construction','WA')]))
    assert result['status']=='succeeded'
    assert result['result']['new']==2 and result['result']['discarded']==0
    assert q.list_tenders(db,cfg,{})['count']==1
    assert q.list_tenders(db,cfg,{'scope':'all'})['count']==2
    assert q.list_tenders(db,cfg,{'electrical_only':'false','state':'all'})['count']==2
    assert q.stats(db,cfg)['current_all_open']==2


def test_radius_can_expand_and_disable_without_fetch(db,cfg):
    cfg=replace(cfg,radius_km=25,base_latitude=-33.84,base_longitude=151.04,geo_checks_per_run=0,include_unknown=False)
    collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw('near'),raw('far'),raw('unknown')]))
    with db.transaction() as s:
        for row in s.scalars(select(Tender)):
            if row.external_id!='unknown':
                d=10 if row.external_id=='near' else 80
                row.location_verified=True; row.distance_km=row.distance_min_km=row.distance_max_km=d
                row.match_status='rejected' if d>25 else 'confirmed'
    assert q.list_tenders(db,cfg,{})['count']==1
    assert q.list_tenders(db,cfg,{'max_distance_km':'100'})['count']==2
    assert q.list_tenders(db,cfg,{'radius_enabled':'false'})['count']==3
    assert q.list_tenders(db,cfg,{'include_unknown_location':'true'})['count']==2
    assert q.list_tenders(db,cfg,{'scope':'all','match_status':'rejected'})['count']==1


def test_document_count_from_actual_structure(cfg):
    body=b'''<rss><channel><item><guid>VP9</guid><title>Lighting project</title><description><![CDATA[<p>Tender Details: Test scope</p><p>Issued by: Test Council</p><p>Closing date: 31/12/2099 2:00 PM</p><p>Reference number: VP9</p><p>Specification Docs: 7</p>]]></description></item></channel></rss>'''
    rows,_=adapter_for(cfg.sources['vendorpanel']).parse(body,cfg.sources['vendorpanel'].url)
    assert rows[0]['specification_document_count']==7 and rows[0]['description']=='Test scope'


def test_detail_history_and_no_duplicate_revision(db,cfg):
    data=raw(specification_document_count=5)
    for item in [data,data,dict(data,title='Electrical upgrade amended')]:
        assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([item]))['status']=='succeeded'
    result=q.list_tenders(db,cfg,{})['results'][0]
    detail=q.tender_detail(db,result['id'])
    assert detail['specification_document_count']==5 and detail['specification_documents_missing']==5
    assert detail['detail_status']=='feed_only'
    with db.transaction() as s:
        history=list(s.scalars(select(TenderRevision).order_by(TenderRevision.id)))
        assert len(history)==2 and 'title' in history[-1].changes


def test_cache_reuse_across_runs(db,cfg,monkeypatch):
    cfg=replace(cfg,radius_km=25,base_latitude=-33.84,base_longitude=151.04)
    calls=[]
    class Resolver:
        def __init__(self,cfg): assert cfg.radius_km==0
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def base_coordinates(self): return (-33.84,151.04)
        def resolve(self,row):
            calls.append(row['external_id'])
            return {'verified':True,'country':'Australia','state':'NSW','location':'Fixture site','distance_km':30,'distance_min_km':29,'distance_max_km':31,'sites':[]}
    monkeypatch.setattr(collector,'LocationResolver',Resolver)
    for _ in range(2):
        assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw()]))['status']=='succeeded'
    assert calls==['VP1']
    assert q.list_tenders(db,cfg,{'max_distance_km':40})['count']==1


def test_geo_failure_does_not_drop_feed(db,cfg,monkeypatch):
    cfg=replace(cfg,radius_km=25,base_latitude=-33.84,base_longitude=151.04)
    class Failed:
        def __init__(self,cfg): raise RuntimeError('mock unavailable')
    monkeypatch.setattr(collector,'LocationResolver',Failed)
    result=collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw()]))
    assert result['status']=='succeeded' and result['result']['new']==1
    assert q.list_tenders(db,cfg,{'scope':'all'})['count']==1


def test_304_preserves_current_membership(db,cfg):
    first=collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw()]))
    class Unchanged:
        def collect(self,cfg,capture=None): return FeedResult(not_modified=True,pages=1)
    second=collector.collect(db,cfg,'vendorpanel',adapter=Unchanged())
    assert second['status']=='succeeded' and second['result']['not_modified']
    assert q.list_tenders(db,cfg,{})['count']==1
    with db.transaction() as s: assert s.get(SourceState,'vendorpanel').last_success_run_id==first['id']


def test_source_interval_permission_and_heartbeat(db,cfg):
    with pytest.raises(ValueError):
        with db.transaction() as s: ss.set_source(s,cfg,'vendorpanel',{'interval_seconds':60})
    approved=replace(cfg,vendorpanel_min_interval=60)
    with db.transaction() as s: ss.set_source(s,approved,'vendorpanel',{'interval_seconds':60})
    assert ss.effective_config(db,approved).sources['vendorpanel'].interval_seconds==60
    assert ss.effective_config(db,cfg).sources['vendorpanel'].interval_seconds==3600
    assert not ss.worker_status(db,cfg)['healthy']
    ss.heartbeat(db,'idle')
    assert ss.worker_status(db,cfg)['healthy']
    ss.cleanup_history(db)


def test_dynamic_defaults_persist(db,cfg):
    with db.transaction() as s: ss.set_filters(s,{'electrical_only':True,'states':['NSW'],'radius_enabled':False},cfg)
    updated=ss.effective_config(db,cfg)
    assert updated.electrical_only and updated.states==('NSW',) and updated.radius_km==0


def create_account(db,email='test@example.com',role='viewer'):
    with db.transaction() as s: return a.new_user(s,email,'Test User','secure-test-passphrase',role)


def test_auth_login_rotation_replay_logout(db):
    u=create_account(db)
    with db.transaction() as s: assert s.get(User,u['id']).password_hash.startswith('$argon2id$')
    with pytest.raises(a.AccountError): a.login(db,u['email'],'invalid')
    pair=a.login(db,u['email'],'secure-test-passphrase')
    principal=a.authenticate(db,pair['access_token'])
    assert principal['id']==u['id'] and 'users.manage' not in principal['permissions']
    with db.transaction() as s: assert s.get(UserSession,principal['session_id']).access_hash!=pair['access_token']
    second=a.refresh(db,pair['refresh_token'])
    assert not a.authenticate(db,pair['access_token'])
    assert a.authenticate(db,second['access_token'])
    with pytest.raises(a.AccountError): a.refresh(db,pair['refresh_token'])
    assert not a.authenticate(db,second['access_token'])
    third=a.login(db,u['email'],'secure-test-passphrase')
    a.logout(db,a.authenticate(db,third['access_token']))
    assert not a.authenticate(db,third['access_token'])
    with pytest.raises(a.AccountError): a.refresh(db,third['refresh_token'])


def test_password_reset_invalidates_all_sessions(db):
    u=create_account(db)
    pair=a.login(db,u['email'],'secure-test-passphrase')
    with db.transaction() as s: token=a.issue_reset(s,s.get(User,u['id']),None)
    a.reset_password(db,token,'another-secure-passphrase')
    assert not a.authenticate(db,pair['access_token'])
    with pytest.raises(a.AccountError): a.reset_password(db,token,'another-secure-passphrase')
    assert a.login(db,u['email'],'another-secure-passphrase')['user']['id']==u['id']


def test_password_change_revokes_sessions(db):
    u=create_account(db); pair=a.login(db,u['email'],'secure-test-passphrase')
    a.change_password(db,u['id'],'secure-test-passphrase','new-secure-passphrase')
    assert a.authenticate(db,pair['access_token']) is None


def test_rate_limit_commits_failures(db):
    for i in range(2): a.rate_limit(db,'unit','user',2,60)
    with pytest.raises(a.AccountError) as err: a.rate_limit(db,'unit','user',2,60)
    assert err.value.status==429
    with db.transaction() as s: assert s.scalar(select(RateBucket.count))==3


def test_schema_references_and_paths():
    spec=build_spec(); assert spec['info']['version']=='2.0.0'
    schemas=spec['components']['schemas']
    def walk(node):
        if isinstance(node,dict):
            if '$ref' in node: assert node['$ref'].split('/')[-1] in schemas
            for v in node.values(): walk(v)
        elif isinstance(node,list):
            for v in node: walk(v)
    walk(spec)
    assert spec['paths']['/api/auth/login']['post']['security']==[]
    assert spec['paths']['/api/users']['post']['security']==[{'UserToken':[]}]
    assert 'requestBody' in spec['paths']['/api/auth/login']['post']
    assert len(spec['paths'])>=40


def test_radius_toggle_remembers_admin_distance(db,cfg):
    cfg=replace(cfg,base_latitude=-33.84,base_longitude=151.04,radius_km=25)
    for changes, expected in [({'radius_km':80},80),({'radius_enabled':False},0),
                              ({'radius_enabled':True},80)]:
        effective=ss.effective_config(db,cfg)
        with db.transaction() as s: ss.set_filters(s,changes,effective)
        assert ss.effective_config(db,cfg).radius_km==expected


def test_detail_availability_no_invented_documents(db,cfg):
    from app.models_v2 import TenderSupplement
    collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(specification_document_count=3)]))
    id=q.list_tenders(db,cfg,{})['results'][0]['id']
    detail=q.tender_detail(db,id)['detail_availability']
    assert detail['documents']=={'declared_count':3,'available_links':0,'missing_count':3,
                                 'status':'missing','files_downloaded':False}
    assert 'contact' in detail['additional_fields_missing']
    assert detail['provider_detail_access']=='structured_feed_only'
    with db.transaction() as s:
        user=a.new_user(s,'details@example.com','Details','secure-test-passphrase','estimator')
        s.add(TenderSupplement(tender_id=id,updated_by=user['id'],data={
            'contact':'Authorised contact','evidence':'Authorised specification',
            'documents':[{'url':'https://example.org/spec.pdf','name':'Specification'}]}))
    detail=q.tender_detail(db,id)['detail_availability']
    assert detail['documents']['status']=='partial' and detail['documents']['missing_count']==2
    assert detail['fields']['contact']=={'available':True,'origin':'authorised_manual'}
