"""Offline checks for the automatic national tender readers and deadline policy."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.adapters.portal_notices import SA, TL, Tamworth, SouthAustralia, sl_page, sa_page
from app.adapters.registry import adapter_for
from app.adapters.tas_html import SEARCH_URL
from app.config import Settings
from app.errors import FetchError
from app.http import Response
from app.models import Tender
from app.models_v2 import Opportunity
from app.services import collector, lifecycle
from app.services.filters import electrical_match
from app.services.paged_tender_queries import mobile_page
from test_v2 import raw, Feed


def test_old_open_unknown_and_extended(db,cfg,monkeypatch):
    at=datetime(2026,12,23,8)
    monkeypatch.setattr(collector,'now',lambda:at)
    monkeypatch.setattr('app.services.paged_tender_queries.now',lambda:at)
    cfg=replace(cfg,electrical_ingest=True,geo_checks_per_run=0,retention_days=10)
    rows=[dict(raw(str(k),'Generator replacement',published_at='2020-01-01'),closing_at=d)
          for k,d in enumerate(['2027-01-01',None,'2026-12-23','2026-01-01'])]
    run=collector.collect(db,cfg,'vendorpanel',adapter=Feed(rows))
    assert run['result']['new']==3 and run['result']['expired_skipped']==1
    # An empty subsequent feed cannot close open notices.
    collector.collect(db,cfg,'vendorpanel',adapter=Feed([]))
    assert lifecycle.clean(db,cfg,apply=True,at=at)['count']==0
    assert mobile_page(db,cfg,dict(tab='opening',source_id='all'))['total']==3
    with db.transaction() as s:
        record=s.scalar(select(Tender).where(Tender.external_id=='2'))
        s.add(Opportunity(tender_id=record.id,workflow='opening',version=1,
                          overrides={},expiry_override=datetime(2027,5,1)))
    assert lifecycle.clean(db,cfg,apply=True,at=datetime(2027,1,20))['count']==1
    with db.transaction() as s:
        assert set(s.scalars(select(Tender.external_id)))=={'1','2'}


@pytest.mark.parametrize('phrase',[
    'Main switch-board replacement', 'LV distribution works','11kV feeder renewal',
    'Supply of BESS','standby diesel generator installation', 'EV-charging infrastructure',
    'Solar Project','Floodlights','Test & Tag','Fibre-optic cabling','GPO replacement',
    'Earthing upgrade', 'sub-mains', 'Electricity Retail Services','carpark streetlights'])
def test_trade_in_scope(cfg,phrase):
    assert electrical_match(dict(title='Council works',description=phrase),cfg)


@pytest.mark.parametrize('phrase',['Power BI support','Cleaning services','Office stationery',
                                   'Solar hot water only','Cable ferry maintenance','Uniforms'])
def test_broad_terms_do_not_match(cfg,phrase):
    assert not electrical_match(dict(title=phrase),cfg)


def test_deployed_catalogue(monkeypatch,tmp_path):
    example=Path(__file__).resolve().parents[1]/'.env.example'
    data=next(x.split('=',1)[1][1:-1] for x in example.read_text().splitlines() if x.startswith('SOURCES_JSON='))
    for k,v in dict(ENV_FILE=str(tmp_path/'empty'), DATABASE_URL='sqlite://',API_ADMIN_KEY='a'*40,
                    API_READ_KEY='b'*40,SOURCES_JSON=data).items():
        monkeypatch.setenv(k,v)
    cfg=Settings.load()
    assert cfg.database_url.get_backend_name()=='sqlite'
    assert {k for k,v in cfg.sources.items() if not v.enabled}=={'providers360'}
    assert all(adapter_for(v) for v in cfg.sources.values() if v.enabled)
    # Explicitly disabled configured adapters stay disabled.
    entries=[vars(replace(cfg.sources['sl360'],enabled=False))]
    monkeypatch.setenv('SOURCES_JSON',json.dumps(entries))
    assert not Settings.load().sources['sl360'].enabled


def test_tamworth_listing():
    page=b'All Current Tenders The following 1 tender notice is current. <table><tr><td>TAMW-101</td><td>Switchboards</td><td>14/1/2027 11:00 AM AET</td></tr></table>'
    rows,_=Tamworth(None).parse(page,TL)
    assert rows[0]['title']=='Switchboards'
    assert rows[0]['closing_at']=='14/1/2027 11:00 AM'
    for text in (page.replace(b'1 tender',b'3 tender'),b'Request unsuccessful',b'Sign in'):
        with pytest.raises(FetchError):
            Tamworth(None).parse(text,TL)


def test_sl_public():
    job=dict(JobID=124,JobName='Generator installation',JobDetails='<p>Standby</p>',
             IsPublic=True,IsSandpit=False,UtcClosingDate='2027-01-20T06:00:00Z')
    at=datetime(2026,12,23)
    rows,total,offset,previous,done=sl_page({'value':[job],'odata.count':2},at,0)
    assert len(rows)==1 and rows[0]['description']=='Standby' and not done
    old=dict(job,JobID=125,UtcClosingDate='2026-01-20T06:00:00Z')
    assert sl_page({'value':[old],'odata.count':2},at,offset,previous)[0]==[]
    for bad in (dict(job,IsPublic=False), dict(job,IsSandpit=True),dict(job,UtcClosingDate='invalid')):
        with pytest.raises(FetchError):
            sl_page({'value':[bad],'odata.count':1},at,0)


def test_sa_shape_and_access(monkeypatch,cfg):
    page=b'''Records: 1 <div id="tenderRow123" data-tender-code="SA-AB">
    <a class="tenderRowTitle" href="/tender/view?id=123">New switchboard</a>
    <span class="tender-row-state">Open</span><span class="closing_date">01/05/2027</span></div>'''
    rows,count,next_url=sa_page(page,SA+'/tender/search?preset=open')
    assert count==1 and next_url is None and rows[0]['reference_no']=='SA-AB'
    class Client:
        def __init__(self,*args): pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,*args):return Response(b'Sign in',SA+'/login')
    monkeypatch.delenv('SA_TENDERS_USERNAME',raising=False)
    with pytest.raises(FetchError,match='supplier access'):
        SouthAustralia(SimpleNamespace(url=SA+'/tender/search?preset=open')).collect(cfg,Client)


def test_tas_verified_description(cfg,monkeypatch):
    adapter=adapter_for(cfg.sources['tas_tenders'])
    row=dict(reference_no='REF1',external_id='123',title='New road works',
             tender_url='https://www.tenders.tas.gov.au/OpenForBids/Details/123')
    monkeypatch.setattr(adapter,'parse',lambda body,url:([dict(row)],None))
    class Client:
        def __init__(self,*args):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,url,*args):
            if url==SEARCH_URL:return Response(b'listing',url)
            return Response(b'''<ul name="TRTitle"><li>New road works</li></ul>
                <ul name="UniqueId"><li>REF1</li></ul>
                <div class="itemrow"><label for="Description">Description</label>
                <div class="richTextDisplay">Install solar PV</div></div>''',url)
    assert adapter.collect(cfg,Client).records[0]['description']=='Install solar PV'
