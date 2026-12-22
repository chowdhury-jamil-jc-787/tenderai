"""Offline tests for existing records, new collections and mobile routes."""
from dataclasses import replace
from datetime import timedelta
import json
import httpx
import pytest
from sqlalchemy import select
from app.main import create_app
from app.models import Tender, NTTender, now
from app.models_v2 import AppSetting, Opportunity
from app.services import collector, settings_service, route_worker as worker, ors_routes
from app.services.location import LocationResolver
from app.services.opportunities import CBD
from app.services.ors_routes import ORSRoutesService
from test_v2 import Feed, raw
from test_v2_api import headers

POINTS = {'malvern east':('VIC',-37.87,145.06),'prahran':('VIC',-37.85,145.0),
          'darwin':('NT',-12.45,130.85),'albany':('WA',-35.,117.8),'mount nasura':('WA',-32.13,116.02),
          'dubbo':('NSW',-32.25,148.60),'bundaberg':('QLD',-24.86,152.34),
          'rockhampton':('QLD',-23.38,150.51),'gladstone':('QLD',-23.84,151.26)}
ROAD = {'routes':[{'summary':{'distance':23990,'duration':1800}}]}


@pytest.fixture
def live(cfg,monkeypatch):
    def places(self,names,kinds):
        rows=[(n.lower(),'locality',*POINTS[n.lower()]) for n in names if n.lower() in POINTS]
        if 'gladstone' in names:
            rows.append(('gladstone','locality','NSW',-31.,152.))
        return rows
    monkeypatch.setattr(LocationResolver,'_gazetteer',places)
    def offline(self,request):
        pytest.fail('Unexpected provider call')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',offline)
    return replace(cfg,batch_size=2,geo_checks_per_run=4,electrical_ingest=True,nt_workflow=True,
                   states=tuple(CBD),radius_km=0,base_latitude=-33.84575,base_longitude=151.04187,
                   ors_enabled=True,ors_api_key='offline-route-test-value',ors_cache_seconds=3600)


def collect(db,cfg,rows,sid='vendorpanel'):
    result=collector.collect(db,cfg,sid,adapter=Feed(rows))
    assert result['status']=='succeeded',result['error']
    return result['result']


def complete(db,cfg):
    for _ in range(12):
        if worker.tick(db,cfg) is None:
            return
    pytest.fail('No checkpoint reached')


def road(monkeypatch):
    calls=[]
    def send(self,request):
        assert request.url.host=='api.heigit.org'
        calls.append(json.loads(request.content))
        return httpx.Response(200,json=ROAD)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',send)
    return calls


@pytest.mark.parametrize('description,expected,state',[
    ('Electrical upgrade at 425 Waverley Rd, Malvern East VIC 3145','Malvern East','VIC'),
    ('Project location: Mount Nasura WA 6112','Mount Nasura','WA'),
    ('Site address: Albany WA 6330','Albany','WA'),
    ('Work across GPC sites located in Gladstone, Rockhampton and Bundaberg.',None,'QLD'),
    ('Multiple sites in Australia',None,None),
    ('Postal address: 425 Waverley Rd, Malvern East VIC 3145',None,None),
    ('Site location: Albany WA 6330\nSite location: Prahran VIC 3181',None,None),
])
def test_worksite_not_office(live,description,expected,state):
    with LocationResolver(live) as resolver:
        match=resolver.resolve(dict(raw(state=None),description=description))
    assert match.get('state')==state and match.get('suburb')==expected
    assert bool(match.get('verified'))==bool(expected)


def test_full_refresh_new_and_existing(db,live,monkeypatch):
    calls=road(monkeypatch)
    rows=[dict(raw('first',state=None),description='Site location: Malvern East VIC 3145'),
          raw('second',state='WA',location='Albany WA'),
          dict(raw('third',state='QLD'),description='Multiple sites in Australia')]
    collect(db,replace(live,states=('NSW',),geo_checks_per_run=0),rows)
    with db.transaction() as s:
        before=[(r.id,r.last_seen_run_id,r.last_seen_at,r.first_seen_at) for r in s.scalars(select(Tender).order_by(Tender.id))]
    assert worker.tick(db,live)['examined']==2
    complete(db,live)
    assert len(calls)==4
    assert calls[0]['coordinates']==[[144.9631,-37.8136],[145.06,-37.87]]
    with db.transaction() as s:
        data=list(s.scalars(select(Tender).order_by(Tender.id)))
        assert [(r.id,r.last_seen_run_id,r.last_seen_at,r.first_seen_at) for r in data]==before
        assert data[0].distance_from_cbd_km==23.99 and data[0].driving_duration_minutes==30
        assert not data[2].location_verified and data[2].distance_from_cbd_km is None
        assert all(r.match_reason!='state_not_allowed' for r in data)
        assert s.get(AppSetting,worker.KEY).value['totals']['examined']==3
    # Simulate an independent API process with no local memory cache.
    ors_routes._CACHE.pop(db,None)
    c=create_app(live,db).test_client()
    for method in ('GET','POST'):
        r=c.open('/api/tenders/all',method=method,headers=headers(live.read_key),
                 **({'json':{'tab':'all'}} if method=='POST' else {}))
        assert r.status_code==200,r.json
        first=next(x for x in r.json['results'] if x['external_id']=='first')
        assert first['state']=='VIC' and first['distance_from_cbd_km']==23.99
        assert first['route_is_locality_estimate'] and first['route_status']=='available'
    assert len(calls)==4
    collect(db,live,[rows[1],raw('fourth',state='VIC',location='Prahran VIC')])
    complete(db,live)
    assert len(calls)==6
    with db.transaction() as s:
        r=s.scalar(select(Tender).where(Tender.external_id=='fourth'))
        assert r.distance_source=='openrouteservice' and r.location_verified
        refs=dict(CBD,VIC=dict(CBD['VIC'],longitude=144.8))
        assert not ors_routes.stored_route(r,live,refs,now())
        assert not ors_routes.stored_route(r,live,CBD,now()+timedelta(days=1))


def test_manual_and_private_edits_untouched(db,live):
    collect(db,replace(live,geo_checks_per_run=0),[raw('a'),raw('b')])
    with db.transaction() as s:
        a,b=s.scalars(select(Tender).order_by(Tender.id))
        a.location_details={'manual':True}
        a.distance_source='manual'
        a.distance_from_cbd_km=0
        s.add(Opportunity(tender_id=b.id,overrides={'location':'Private correction'}))
    assert worker.tick(db,live)['protected']==2
    with db.transaction() as s:
        a,b=s.scalars(select(Tender).order_by(Tender.id))
        assert a.distance_from_cbd_km==0 and not b.latitude


def test_nt_mirror_and_import(db,live,monkeypatch):
    calls=road(monkeypatch)
    notice=dict(raw('n',state='NT',location='Darwin NT'),categories=['Electrical/Mechanical'])
    collect(db,replace(live,geo_checks_per_run=0),[notice],'nt_tenders')
    complete(db,live)
    with db.transaction() as s:
        for model in (NTTender,Tender):
            row=s.scalar(select(model))
            assert row.state=='NT' and row.distance_from_cbd_km==23.99
            assert row.distance_to_cbd_km==23.99
    assert len(calls)==2


def test_busy_and_race(db,live,monkeypatch):
    collect(db,replace(live,geo_checks_per_run=0),[raw('w',state='WA',location='Albany WA')])
    def concurrent(self,request):
        assert worker.tick(db,live) is None
        with db.transaction() as s:
            row=s.scalar(select(Tender))
            row.location_details={'manual':True}
            row.location='Private site'
        return httpx.Response(200,json=ROAD)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',concurrent)
    assert worker.tick(db,live)['changed_during_refresh']==1
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        assert row.location=='Private site' and row.distance_from_cbd_km is None


@pytest.mark.parametrize('precision,code,requests',[('gazetteer_locality',2010,2),
                                                    ('address',2010,1),('gazetteer_locality',2009,1)])
def test_road_snap_limited_to_localities(db,live,precision,code,requests):
    calls=[]
    def send(request):
        calls.append(json.loads(request.content))
        if len(calls)==1:
            return httpx.Response(404,json={'error':{'code':code,'message':'Could not find point 1: test'}})
        return httpx.Response(200,json=ROAD)
    site=dict(state='WA',location_verified=True,latitude=-32.14,longitude=115.79,location_precision=precision)
    with ORSRoutesService(live,db=db,transport=httpx.MockTransport(send)) as ors:
        result=ors.compute(site)
        assert len(calls)==ors.calls==requests
        assert (result is None)==(requests==1)
        if result:
            assert calls[1]['radiuses']==[350,1000] and result['distance_from_cbd_km']==23.99
