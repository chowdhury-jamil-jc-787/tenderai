"""End-to-end Flask HTTP contracts. CI installs required Flask dependencies."""
import pytest
pytest.importorskip('flask')
pytest.importorskip('flask_swagger_ui')
from dataclasses import replace
from app.main import create_app
from app.services import accounts as a, collector
from app.models_v2 import User
from test_v2 import Feed, raw


def headers(token): return {'Authorization':'Bearer '+token}


def new(db,email,role):
    with db.transaction() as s:
        return a.new_user(s,email,'Fixture user','secure-test-passphrase',role)


def login(client,email,password='secure-test-passphrase'):
    result=client.post('/api/auth/login',json={'email':email,'password':password})
    assert result.status_code==200,result.get_json()
    return result.json['result']


def test_login_and_rbac_http(db,cfg):
    new(db,'super@example.com','super_admin'); new(db,'view@example.com','viewer')
    c=create_app(cfg,db).test_client()
    assert c.get('/api/tenders').status_code==401
    assert c.post('/api/auth/login',json={'email':'view@example.com','password':'bad'}).status_code==401
    viewer=login(c,'view@example.com'); vh=headers(viewer['access_token'])
    assert c.get('/api/auth/me',headers=vh).json['result']['role']=='viewer'
    assert c.get('/api/tenders',headers=vh).status_code==200
    assert c.get('/api/users',headers=vh).status_code==403
    assert c.get('/api/users',headers=headers(cfg.admin_key)).status_code==401
    admin=login(c,'super@example.com'); ah=headers(admin['access_token'])
    created=c.post('/api/users',headers=ah,json={'email':'est@example.com','name':'Estimator','role':'estimator','password':'another-secure-passphrase'})
    assert created.status_code==201,created.get_json()
    uid=created.json['result']['id']
    assert c.get('/api/users',headers=ah).json['count']==3
    assert c.get('/api/roles',headers=ah).json['count']==4
    assert c.get('/api/audit-logs',headers=ah).status_code==200
    ep=login(c,'est@example.com','another-secure-passphrase')
    assert c.patch(f'/api/users/{uid}',headers=ah,json={'active':False}).status_code==200
    assert c.get('/api/auth/me',headers=headers(ep['access_token'])).status_code==401
    assert c.post('/api/auth/logout',headers=vh).status_code==200
    assert c.get('/api/auth/me',headers=vh).status_code==401


def test_http_tender_details_filters_and_favourites(db,cfg):
    cfg=replace(cfg,radius_km=25,base_latitude=-33.84,base_longitude=151.04,geo_checks_per_run=0,include_unknown=False)
    new(db,'est@example.com','estimator');new(db,'view@example.com','viewer')
    collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(specification_document_count=3),raw('VP2','Road upgrade','WA')]))
    c=create_app(cfg,db).test_client()
    eh=headers(login(c,'est@example.com')['access_token']); vh=headers(login(c,'view@example.com')['access_token'])
    rows=c.get('/api/tenders?scope=all',headers=vh).json['results']; assert len(rows)==2
    id=next(r['id'] for r in rows if r['external_id']=='VP1')
    assert c.get('/api/tenders',headers=vh).json['count']==0
    assert c.get('/api/tenders?radius_enabled=false',headers=vh).json['count']==2
    assert c.get('/api/tenders/filters',headers=vh).status_code==200
    assert c.get(f'/api/tenders/{id}/documents',headers=vh).json['result']['declared_count']==3
    loc={'latitude':-33.85,'longitude':151.04,'state':'NSW','address':'Verified fixture site','evidence':'Fixture plan'}
    assert c.patch(f'/api/tenders/{id}/location',headers=vh,json=loc).status_code==403
    assert c.patch(f'/api/tenders/{id}/location',headers=eh,json=loc).status_code==200
    assert c.get('/api/tenders',headers=vh).json['count']==1
    supplement={'evidence':'Authorized fixture document','notes':'Review scope','documents':[{'url':'https://example.org/fixture.pdf','name':'Fixture PDF','kind':'specification'}]}
    assert c.patch(f'/api/tenders/{id}/details',headers=eh,json=supplement).status_code==200
    assert c.get(f'/api/tenders/{id}/documents',headers=vh).json['result']['available_count']==1
    assert c.get(f'/api/tenders/{id}/history',headers=vh).json['count']>=3
    for _ in range(2): assert c.put(f'/api/favourites/{id}',headers=vh).status_code==200
    assert c.get('/api/favourites',headers=vh).json['count']==1
    assert c.get('/api/favourites',headers=eh).json['count']==0
    assert c.delete(f'/api/favourites/{id}',headers=vh).status_code==200
    # Recollection must not overwrite a human-verified project site or details.
    collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(specification_document_count=3)]))
    detail=c.get(f'/api/tenders/{id}',headers=vh).json['result']
    assert detail['location_precision']=='manual' and detail['detail_status']=='supplemented'


def test_http_settings_refresh_and_openapi(db,cfg):
    cfg=replace(cfg,vendorpanel_min_interval=60)
    new(db,'admin@example.com','admin'); c=create_app(cfg,db).test_client()
    h=headers(login(c,'admin@example.com')['access_token'])
    res=c.patch('/api/sources/vendorpanel',headers=h,json={'interval_seconds':60})
    assert res.status_code==200,res.get_json()
    assert res.json['result']['interval_seconds']==60
    assert c.patch('/api/settings/filters',headers=h,json={'electrical_only':True,'states':['NSW'],'radius_enabled':False}).status_code==200
    assert c.get('/api/settings/filters',headers=h).json['result']['electrical_only']
    assert c.get('/api/worker/status',headers=h).status_code==200
    spec=c.get('/api/openapi.json').json
    from re import sub
    actual={(sub(r'<(?:[^:>]+:)?([^>]+)>',r'{\1}',str(rule)),method.lower())
        for rule in c.application.url_map.iter_rules() if str(rule).startswith('/api/') and str(rule)!='/api/openapi.json'
        for method in rule.methods if method not in ('OPTIONS','HEAD')}
    documented={(path,method) for path,methods in spec['paths'].items() for method in methods}
    assert actual==documented, (actual-documented,documented-actual)


def test_disable_legacy_keys(db,cfg):
    cfg=replace(cfg,legacy_keys_enabled=False)
    new(db,'viewer@example.com','viewer')
    c=create_app(cfg,db).test_client()
    assert c.get('/api/tenders',headers=headers(cfg.read_key)).status_code==401
    assert c.get('/api/tenders',headers=headers(login(c,'viewer@example.com')['access_token'])).status_code==200
