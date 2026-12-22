"""End-to-end checks with synthetic, deliberately asymmetric road measurements."""
from dataclasses import replace
from datetime import timedelta
import json
import time

import httpx
import pytest
from sqlalchemy import select

from app.main import create_app
from app.models import Tender, NTTender, now
from app.models_v2 import AppSetting, Opportunity
from app.services import route_worker, ors_routes, opportunities
from app.services.ors_routes import ORSRoutesService, stored_route
from test_site_refresh import live, collect, complete
from test_v2 import raw
from test_v2_api import headers

CITY = [151.2065, -33.8731]
SITE = [148.60, -32.25]
COLUMNS = ('distance_to_cbd_km','driving_duration_to_cbd_minutes',
           'route_to_cbd_input_hash','route_to_cbd_calculated_at')


def dubbo():
    return dict(raw('ABC',state='NSW',location='Dubbo NSW'), organisation='Example Buyer')


def page(db, cfg, method='GET'):
    client = create_app(cfg,db).test_client()
    params = {'json': {'tab':'all'}} if method=='POST' else {}
    response = client.open('/api/tenders/all',method=method,headers=headers(cfg.read_key),**params)
    assert response.status_code==200, response.json
    return response.json['results'][0]


def install_roads(monkeypatch, missing=None):
    from app.services.location import LocationResolver
    monkeypatch.setattr(LocationResolver,'_suburb',lambda self, site: (SITE[1],SITE[0],3.0,'suburb'))
    requests=[]
    def reply(self, request):
        points=json.loads(request.content)['coordinates']
        assert points in ([CITY,SITE], [SITE,CITY])
        requests.append(points)
        inbound=points[0]==SITE
        if inbound==missing:
            return httpx.Response(200,json={'routes':[]})
        metrics = dict(distance=407123,duration=22320) if inbound else dict(distance=401456,duration=21000)
        return httpx.Response(200,json={'routes':[{'summary':metrics}]})
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',reply)
    return requests


def test_upgrade_incomplete_scan_and_replay(db,live,monkeypatch):
    requests=install_roads(monkeypatch)
    collect(db,live,[dubbo()])
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        original=(row.id,row.first_seen_at,row.last_seen_at,row.last_seen_run_id)
        # Original installation has a fresh forward measurement only.
        with ORSRoutesService(live,db=db) as routes:
            result=routes.compute(row)
            for key,value in result.items():
                setattr(row,key,value)
        s.add(AppSetting(key=route_worker.KEY,value=dict(active=True,table=1,cursor=row.id,until=0,
            totals={},limits=[0,row.id],next=int(time.time())+86400)))
    with db.engine.begin() as c:
        for m in (Tender,NTTender):
            for col in COLUMNS:
                c.exec_driver_sql(f'ALTER TABLE {m.__tablename__} DROP COLUMN {col}')
    assert db.schema_status()['schema']=='incomplete'
    db.initialize()
    db.initialize()
    assert db.schema_status()['schema']=='ready'
    ors_routes._CACHE.pop(db,None)
    complete(db,live)
    assert requests==[[CITY,SITE],[SITE,CITY]]
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        assert original==(row.id,row.first_seen_at,row.last_seen_at,row.last_seen_run_id)
        assert row.route_to_cbd_input_hash!=row.route_input_hash
        assert s.get(AppSetting,route_worker.KEY).value['totals']['routed_to_cbd']==1
        for refs, at in [(opportunities.CBD,now()+timedelta(days=1)),
                (dict(opportunities.CBD,NSW=dict(opportunities.CBD['NSW'],latitude=-33.7)),now())]:
            assert stored_route(row,live,refs,at,to_cbd=True) is None
    ors_routes._CACHE.pop(db,None)
    collect(db,live,[dubbo()])
    complete(db,live)
    for method in ('GET','POST'):
        item=page(db,live,method)
        assert item['state']=='NSW' and item['state_capital']=='Sydney'
        assert item['route_to_cbd_from'].startswith('Dubbo')
        assert item['route_to_cbd_to']=='Sydney CBD (Town Hall)'
        assert item['route_to_cbd_label']==item['route_to_cbd_from']+' → '+item['cbd_name']
        assert item['route_from_cbd_label']==item['cbd_name']+' → '+item['route_to_cbd_from']
        assert item['distance_from_cbd_km']==401.456 and item['driving_duration_minutes']==350
        assert item['distance_to_cbd_km']==407.123 and item['driving_duration_to_cbd_minutes']==372
        assert item['route_to_cbd_calculated_at'].endswith('Z')
        assert item['route_to_cbd_status']=='available' and item['route_to_cbd_is_locality_estimate']
        assert 'route_to_cbd_input_hash' not in item
    assert len(requests)==2


@pytest.mark.parametrize('missing',[True,False])
def test_no_substitution_on_one_way_failure(db,live,monkeypatch,missing):
    install_roads(monkeypatch,missing)
    collect(db,live,[dubbo()])
    complete(db,live)
    ors_routes._CACHE.pop(db,None)
    item=page(db,live)
    assert item['distance_from_cbd_km']==(401.456 if missing else None)
    assert item['distance_to_cbd_km']==(None if missing else 407.123)
    assert item['route_to_cbd_status']==('unavailable' if missing else 'available')
    assert item['route_attribution']==ors_routes.ATTRIBUTION
    assert item['driving_duration_to_cbd_minutes']==(None if missing else 372)
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        s.add(Opportunity(tender_id=row.id,overrides={'location':'Other worksite'}))
    corrected=opportunities.details(db,live,item['id'])
    assert corrected['distance_to_cbd_km'] is None and corrected['route_to_cbd_label'] is None


def test_single_shared_budget_and_later_recovery(db,live,monkeypatch):
    requests=install_roads(monkeypatch)
    collect(db,live,[dubbo()])
    item=page(db,replace(live,ors_max_calls_per_day=1))
    assert requests==[[CITY,SITE]]
    assert item['route_to_cbd_status']=='limited' and item['distance_to_cbd_km'] is None
    assert item['distance_from_cbd_km']==401.456
    complete(db,live)
    assert requests==[[CITY,SITE],[SITE,CITY]]
    assert page(db,live)['distance_to_cbd_km']==407.123


@pytest.mark.parametrize('index',[0,1])
def test_return_snap_only_at_worksite(index,db,live):
    calls=[]
    def send(req):
        calls.append(json.loads(req.content))
        if len(calls)==1:
            return httpx.Response(404,json={'error':{'code':2010,'message':f'Could not find point {index}: test'}})
        return httpx.Response(200,json={'routes':[{'summary':dict(distance=500,duration=120)}]})
    site=dict(state='NSW',latitude=SITE[1],longitude=SITE[0],
              location_precision='gazetteer_locality',location_verified=True)
    with ORSRoutesService(live,db=db,transport=httpx.MockTransport(send)) as routes:
        result=routes.compute(site,to_cbd=True)
        assert calls[0]['coordinates']==[SITE,CITY]
        if index==0:
            assert calls[1]['radiuses']==[1000,350] and result['distance_to_cbd_km']==0.5
        else:
            assert len(calls)==1 and result is None


def test_worker_can_split_one_pair_across_slices(db,live,monkeypatch):
    requests=install_roads(monkeypatch)
    collect(db,live,[dubbo()])
    cfg=replace(live,ors_max_calls_per_run=1)
    complete(db,cfg)
    assert requests==[[CITY,SITE],[SITE,CITY]]
    with db.transaction() as s:
        totals=s.get(AppSetting,route_worker.KEY).value['totals']
        assert totals['examined']==totals['routed']==totals['routed_to_cbd']==1
    ors_routes._CACHE.pop(db,None)
    assert page(db,cfg)['distance_to_cbd_km']==407.123
    assert len(requests)==2
