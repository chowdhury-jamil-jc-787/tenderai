"""Tests for store-first mode. No network calls or production credentials."""
from dataclasses import replace
from pathlib import Path
from time import time

import pytest
from sqlalchemy import select,func

from app.config import Settings
from app.errors import FetchError
from app.main import create_app
from app.models import Tender,now
from app.models_v2 import AppSetting,Opportunity
from app.services import collector,post_fetch,route_worker as worker,settings_service
from app.services.gemini_location import GeminiLocationService
from app.services.location import LocationResolver
from app.services.ors_routes import ORSRoutesService
from test_v2 import raw,Feed
from test_v2_api import headers
from test_site_refresh import live,complete,road,collect


@pytest.fixture
def after(live):
    return replace(live,enrich_after_fetch=True,gemini_location_enabled=True,
                   gemini_api_key='offline-only')


def test_config_defaults(tmp_path,monkeypatch):
    line=next(x for x in (Path(__file__).resolve().parents[1]/'.env.example').read_text().splitlines()
              if x.startswith('SOURCES_JSON='))
    for k,v in dict(ENV_FILE=str(tmp_path/'empty'),DATABASE_URL='sqlite://',API_ADMIN_KEY='a'*40,
                    API_READ_KEY='b'*40,SOURCES_JSON=line.split('=',1)[1][1:-1]).items():
        monkeypatch.setenv(k,v)
    monkeypatch.delenv('ENRICH_AFTER_FETCH',raising=False)
    monkeypatch.delenv('ORS_CACHE_SECONDS',raising=False)
    assert Settings.load().enrich_after_fetch and Settings.load().ors_cache_seconds==86400
    monkeypatch.setenv('ORS_CACHE_SECONDS','7200')
    assert Settings.load().ors_cache_seconds==7200


def test_whole_batch_committed_before_providers(db,after,monkeypatch):
    calls=road(monkeypatch)
    events=[]
    def extract(self,notice,timeout):
        with db.transaction() as s:
            assert post_fetch.current(s)=='enriching'
            assert s.scalar(select(func.count()).select_from(Tender))==2
        events.append('gemini')
        return dict(status='single',evidence_index=0,street='',suburb='Darwin',state='NT',postcode='0800')
    monkeypatch.setattr(GeminiLocationService,'_request',extract)
    original=LocationResolver.resolve
    def resolve(self,*args,**kwargs):
        events.append('resolve')
        return original(self,*args,**kwargs)
    monkeypatch.setattr(LocationResolver,'resolve',resolve)
    notices=[raw('A','Electrical upgrade — Darwin NT 0800',None),raw('x','Office supplies')]
    other=[raw('W',state='WA',location='Albany WA')]
    class Broken:
        def collect(self,cfg,capture=None):
            raise FetchError('Unavailable')
    with post_fetch.stage(db,after):
        a=collect(db,after,notices)
        assert a['new']==1 and a['gemini_calls']==a['ors_calls']==a['location_checks']==0
        assert a['enrichment_mode']=='after_fetch'
        assert worker.tick(db,after) is None
        assert collector.collect(db,after,'tas_tenders',adapter=Broken())['status']=='failed'
        assert collect(db,after,other,'wa_tenders')['new']==1
        with db.transaction() as s:
            assert post_fetch.current(s)=='fetching'
            assert all(t.latitude is None for t in s.scalars(select(Tender)))
        assert worker.tick(db,after) is None
        assert not events and not calls
    complete(db,after)
    assert events.count('gemini')==1 and len(calls)==4
    with db.transaction() as s:
        rows=list(s.scalars(select(Tender).order_by(Tender.id)))
        assert [r.state for r in rows]==['NT','WA']
        assert all(r.distance_from_cbd_km==23.99 and r.distance_to_cbd_km==23.99 for r in rows)
        assert all(r.driving_duration_minutes==30 for r in rows)
        assert post_fetch.current(s)=='idle'
        assert s.get(AppSetting,worker.KEY).value['next'] <= time()+after.ors_cache_seconds+2
    old=events.copy()
    with post_fetch.stage(db,after):
        collect(db,after,notices)
        collect(db,after,other,'wa_tenders')
    complete(db,after)
    assert events==old and len(calls)==4
    client=create_app(after,db).test_client()
    for method in ('GET','POST'):
        r=client.open('/api/tenders/all',method=method,headers=headers(after.read_key),
            **({'json':{'tab':'all'}} if method=='POST' else {}))
        assert r.status_code==200 and len(r.json['results'])==2
        assert all(t['distance_from_cbd_km']==23.99 for t in r.json['results'])
    assert len(calls)==4


def test_no_live_requests_when_viewing_or_filtering(db,after,monkeypatch):
    collect(db,after,[raw('A',state='WA',location='Albany WA')])
    def fail(*a,**kw):pytest.fail('Provider called during read')
    monkeypatch.setattr(ORSRoutesService,'compute',fail)
    monkeypatch.setattr(ORSRoutesService,'compute_many',fail)
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        row.location_verified=True
        row.location_precision='address'
        row.latitude,row.longitude=-35.0,117.8
        key=row.id
    from app.services import opportunities as ops
    assert ops.details(db,after,key)['distance_from_cbd_km'] is None
    page,scanned=ops._distance_page(db,[({'distance_from_cbd_km':None},None,1)],after,{},5,100,False)
    assert not page and scanned==1
    client=create_app(after,db).test_client()
    assert client.post('/api/tenders/all',json={'tab':'all'},headers=headers(after.read_key)).status_code==200


def test_skip_closed_and_discarded(db,after,monkeypatch):
    def fail(*a,**kw):pytest.fail('Ineligible record consumed quota')
    monkeypatch.setattr(LocationResolver,'resolve',fail)
    collect(db,after,[dict(raw('past'),closing_at='2001-01-01'),raw('discarded')])
    with db.transaction() as s:
        t=s.scalar(select(Tender).where(Tender.external_id=='discarded'))
        s.add(Opportunity(tender_id=t.id,workflow='discarded',overrides={},version=1))
    assert worker.tick(db,after)['ineligible']==2


def test_error_releases_lock_and_stale_lease_recovers(db,after):
    with pytest.raises(RuntimeError):
        with post_fetch.stage(db,after):
            raise RuntimeError()
    with db.transaction() as s:
        lock=s.get(AppSetting,post_fetch.KEY)
        assert not lock.value
        lock.value={'phase':'fetching','token':'expired','until':time()-1}
    with post_fetch.stage(db,after):
        assert worker.tick(db,after) is None
    settings_service.heartbeat(db,'idle')
    status=settings_service.worker_status(db,after)
    assert status['processing_phase']=='idle' and status['enrichment_mode']=='after_fetch'


def test_api_fetch_all_keeps_batch_lease(db,after,monkeypatch):
    calls=[]
    sources={k:after.sources[k] for k in ('vendorpanel','nt_tenders','wa_tenders')}
    cfg=replace(after,sources=sources)
    def fake(d,c,sid):
        with d.transaction() as s:
            assert post_fetch.current(s)=='fetching'
        assert worker.tick(db,cfg) is None
        calls.append(sid)
        if sid=='nt_tenders':
            raise FetchError('Temporary source failure')
        return {'status':'succeeded','source_id':sid}
    monkeypatch.setattr(collector,'collect',fake)
    r=create_app(cfg,db).test_client().post('/api/fetch/all',headers=headers(cfg.admin_key))
    assert r.status_code==200 and calls==list(sources)
    with db.transaction() as s:
        assert post_fetch.current(s)=='idle'


def test_manual_fetch_all_ends_before_worker(db,after,monkeypatch):
    import sys
    from app import cli
    sources={k:after.sources[k] for k in ('vendorpanel','wa_tenders','tas_tenders')}
    cfg=replace(after,sources=sources)
    collected=[]
    def manual(d,c,sid):
        assert worker.tick(d,c) is None
        collected.append(sid)
        if sid=='wa_tenders':
            raise FetchError('Unavailable')
        return collector.collect(d,c,sid,adapter=Feed([raw(sid)]))
    monkeypatch.setattr(cli,'settings',lambda:cfg)
    monkeypatch.setattr(cli,'Database',lambda c:db)
    monkeypatch.setattr(cli,'collect_manual',manual)
    monkeypatch.setattr(sys,'argv',['app.cli','fetch-all'])
    assert cli.main()==1
    assert collected==list(sources)
    with db.transaction() as s:
        assert post_fetch.current(s)=='idle'
        assert s.scalar(select(func.count()).select_from(Tender))==2
