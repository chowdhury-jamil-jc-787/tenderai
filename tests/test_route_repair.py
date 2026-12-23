"""Regression checks with fake providers only."""
from dataclasses import replace
import json
import httpx
import pytest
from app.errors import FetchError
from app.models import now
from app.models_v2 import AppSetting
from app.services import route_worker, ors_routes
from app.services.location import LocationResolver
from app.services.opportunities import CBD
from test_site_refresh import live, collect, complete, ROAD
from test_two_way_routes import page
from test_v2 import raw

SITE = dict(state='NSW', latitude=-32.25, longitude=148.60, location_precision='suburb',
            location_verified=True, location_source='government')


def miss(code=2010, message='Could not find routable point within a radius of 350 meters of specified coordinate 1: private'):
    return httpx.Response(404, json={'error':dict(code=code, message=message)})


@pytest.mark.parametrize('inbound', [False, True])
def test_suburb_retry_and_legacy_results(db, live, inbound):
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls)==1:
            return miss(message='Could not find point 0: x') if inbound else miss()
        return httpx.Response(200,json=ROAD)
    with ors_routes.ORSRoutesService(live,db=db,transport=httpx.MockTransport(handler)) as client:
        result = client.compute(SITE, to_cbd=inbound)
        assert client.calls == 2 and client.failures == 0
        assert calls[1]['radiuses'] == ([1000,350] if inbound else [350,1000])
        assert calls[0]['coordinates'] == calls[1]['coordinates']
        assert client.diagnostics == {'ors_wider_attempts':1,'ors_wider_successes':1}
        saved = dict(SITE, **result)
        saved['cbd_name'] = CBD['NSW']['name']
        key = 'route_to_cbd_input_hash' if inbound else 'route_input_hash'
        saved[key] = client.route_key(dict(SITE,location_precision='address'),to_cbd=inbound)
        assert ors_routes.stored_route(saved,live,CBD,now(),to_cbd=inbound)
        assert not ors_routes.stored_route(dict(saved,longitude=149),live,CBD,now(),to_cbd=inbound)


@pytest.mark.parametrize('edits,code,message,kind',[
    ({},2009,'private','connection'),
    ({},2010,'point 0: private','cbd'),
    ({},2010,'point 0: private; point 1: private','unknown'),
    ({'location_source':'manual'},2010,'point 1: private','worksite'),
    ({'location_precision':'address'},2010,'point 1: private','worksite'),
    ({'location_details':{'manual':True}},2010,'point 1: private','worksite'),
])
def test_no_moving_endpoints(db,live,edits,code,message,kind,caplog):
    caplog.set_level('INFO')
    with ors_routes.ORSRoutesService(live,db=db,transport=httpx.MockTransport(lambda r:miss(code,message))) as client:
        assert client.compute(dict(SITE,**edits)) is None
        assert client.calls == client.no_routes == 1 and client.failures == 0
        assert client.diagnostics == {f'ors_{code}_{kind}':1}
    assert 'private' not in caplog.text and live.ors_api_key not in caplog.text


def test_unexpected_404_is_a_failure(db,live):
    def handler(req):
        return httpx.Response(404,text='<html>missing</html>')
    with ors_routes.ORSRoutesService(live,db=db,transport=httpx.MockTransport(handler)) as client:
        assert client.compute(SITE) is None and client.failures == 1
        assert client.diagnostics == {'ors_unknown_404':1} and client.last_miss is None


def test_budget_applies_to_retry(db,live):
    cfg=replace(live,ors_max_calls_per_run=1)
    with ors_routes.ORSRoutesService(cfg,db=db,transport=httpx.MockTransport(lambda r:miss())) as client:
        assert client.compute(SITE) is None
        assert client.calls==1 and client.route_key(SITE) in client.limited and client.last_miss is None


def test_duplicates_across_slices_and_after_fetch(db,live,monkeypatch):
    cfg=replace(live,enrich_after_fetch=True,batch_size=1)
    monkeypatch.setattr(LocationResolver,'_suburb',lambda self,site:(-32.25,148.60,3.,'suburb'))
    calls=[]
    def handler(self,req):
        data=json.loads(req.content)
        calls.append(data)
        if data['coordinates'][0][0]==148.60:
            return miss(2009,'cannot connect')
        if 'radiuses' not in data:
            return miss()
        return httpx.Response(200,json=ROAD)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',handler)
    collect(db,cfg,[raw(code,state='NSW',location='Dubbo NSW') for code in ['ABC','BCD']])
    assert not calls
    complete(db,cfg)
    row=page(db,cfg)
    assert row['route_is_locality_estimate'] and row['distance_from_cbd_km']==23.99
    assert row['distance_to_cbd_km'] is None
    with db.transaction() as s:
        state=s.get(AppSetting,route_worker.KEY).value
        assert 'road_misses' not in state
        stats=state['totals']
        assert stats['ors_duplicate_misses']==stats['ors_2009_connection']==1
        assert stats['ors_wider_successes']==1 and stats['ors_failures']==0
        assert stats['unavailable_to_cbd']==2 and stats['routed']==2
    assert len(calls)==3


def test_cwle_requires_matched_notice(live):
    record=dict(title='Solar PV and battery energy system at CWLE',
                organisation='Forbes Shire Council',
                description='Installation at the Forbes Central West Livestock Exchange.')
    with LocationResolver(live) as resolver:
        hit=resolver.resolve(record)
        assert hit['verified'] and hit['state']=='NSW' and hit['suburb']=='Daroobalgie'
        assert hit['sites'][0]['precision']=='named_place'
        from app.services.au_sites import detect
        for edits in [dict(state='VIC'),dict(organisation='Another council'),dict(description=''),
                      dict(location='Dubbo NSW'),dict(description='Multiple sites at Central West Livestock Exchange')]:
            assert not (detect(resolver,dict(record,**edits)) or {}).get('verified')


def test_lookup_errors_use_safe_categories():
    assert route_worker._lookup_failure(FetchError('Fetch budget exceeded'))=='lookup_budget'
    assert route_worker._lookup_failure(FetchError('HTTP 429: private'))=='lookup_rate_limit'
    assert route_worker._lookup_failure(FetchError('private'))=='lookup_other'
