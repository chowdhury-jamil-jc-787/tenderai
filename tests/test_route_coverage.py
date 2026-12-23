"""Synthetic and in-memory provider tests. No upstream credentials."""
from dataclasses import replace
from pathlib import Path
import json
import httpx
import pytest
from sqlalchemy import select

from app.main import create_app
from app.models import Tender
from app.models_v2 import AppSetting
from app.services import route_worker,opportunities
from app.services.reviewed_places import reviewed_site, SITES
from app.services.location import LocationResolver
from app.services.portal_files import read_files
from app.services.notice_import import parse_bytes,poll_inbox
from app.adapters.portal_notices import Tamworth, TL, SA, _sa_login
from app.adapters.wa_html import WA_HOME,WA_URL,_weekly_page
from app.errors import FetchError
from app.http import Response
from test_v2_api import new,login,headers
from test_v2 import raw
from test_site_refresh import live,complete,collect
from test_two_way_routes import page

def depot(**kw):
    return dict(dict(title='Rockdale Training Depot Refurbishment, NSW',
                     organisation='Department of Defence - DSRG'),**kw)

@pytest.mark.parametrize('edits',[
    dict(organisation='Other buyer'),dict(location='Brisbane QLD'),
    dict(title='Rockdale Training Depot Refurbishment, WA'),
    dict(description='Multiple sites across NSW'),dict(description='Project location: Perth WA'),
    dict(description='Also at another site in NSW'),dict(state='QLD'),
    dict(description='Site A: Richmond. Site B: Rockdale.'),
    dict(title='Pre-tender inspection at Rockdale Training Depot, NSW'),
    dict(title='Rockdale Training Depot and Richmond Depot Works, NSW'),
])
def test_conflicts_do_not_route(live,edits):
    with LocationResolver(live) as resolver:
        assert not (reviewed_site(resolver,depot(**edits)) or {}).get('verified')

def test_state_only_and_unknown(live):
    with LocationResolver(live) as resolver:
        result=resolver.resolve(dict(title='Fleet Base West and Henderson building works, WA',
                                     organisation='Department of Defence - DSRG'))
        assert result['state']=='WA' and not result['verified'] and not result.get('sites')
        assert reviewed_site(resolver,{'title':'Supply spare parts','organisation':'City of Vincent'}) is None
        assert not resolver.resolve(depot(location_details={'manual':True})).get('sites')
        assert len({gid for _,_,_,_,gid,_,_ in SITES})==len(SITES)

def test_existing_new_and_labels(db,live,monkeypatch):
    cfg=replace(live,enrich_after_fetch=True)
    def bid(code):
        return dict(raw(code,state=None),**depot(title='Rockdale Training Depot Electrical works, NSW'))
    collect(db,replace(cfg,geo_checks_per_run=0),[bid('A')])
    with db.transaction() as s:
        old=s.scalar(select(Tender))
        assert not old.location_verified
        values=opportunities.settings(s)
        values.value=dict(values.value,cbd=dict(values.value['cbd'],NSW=dict(
            name='AMPEC Office (Silverwater)',latitude=-33.84575,longitude=151.04187)))
    calls=[]
    def send(self,request):
        pts=json.loads(request.content)['coordinates']
        calls.append(pts)
        return httpx.Response(200,json={'routes':[{'summary':dict(distance=1000*len(calls),duration=60)}]})
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',send)
    complete(db,cfg)
    view=page(db,cfg)
    assert view['location_source']=='geonames' and view['route_is_locality_estimate']
    assert view['distance_from_cbd_km']==1 and view['distance_to_cbd_km']==2
    assert calls[0][0]==[151.04187,-33.84575] and calls[1]==calls[0][::-1]
    assert 'GeoNames' in view['location_attribution']
    collect(db,cfg,[bid('A'),bid('B')])
    complete(db,cfg)
    with db.transaction() as s:
        assert [r.distance_from_cbd_km for r in s.scalars(select(Tender))]==[1,1]
        assert s.get(AppSetting,route_worker.KEY).value['totals']['reviewed_localities']==2
    assert len(calls)==2

def test_wa_status_stage():
    class MockClient:
        def get(self,url,accept):
            if url==WA_HOME:
                return Response(f'<a href="{WA_URL}">Weekly</a>'.encode(),WA_HOME)
            raise FetchError('HTTP 403: denied')
    with pytest.raises(FetchError,match='403 at WA weekly'):
        _weekly_page(MockClient(),'text/html')

def test_tamworth_challenge_and_saved_files(cfg,tmp_path):
    with pytest.raises(FetchError,match='verification'):
        Tamworth(None).parse(b'<script src="/_Incapsula_Resource"></script>',TL)
    p=tmp_path/'tamworth.html'
    p.write_text('The following 1 tender notice is current. TAMW-992 Electrical work 17/12/2099 11:00 AM AET')
    content=read_files([p])
    info=parse_bytes(cfg,content)['tenderlink_tamworth'][0]
    assert info['external_id']=='TAMW-992' and info['closing_at']=='2099-12-17T00:00:00Z'
    assert b'<script' not in content
    with pytest.raises(FetchError):read_files([p,p])

def test_sa_pages(cfg,tmp_path):
    pages=[]
    for i in (1,2):
        p=tmp_path/f'sa-{i}.html'
        p.write_text(f'''Records: 2 <div id="tenderRow{i}" data-tender-code="AB{i}">
        <a class="tenderRowTitle" href="/tender/view?id={i}">Electrical works</a>
        <span class="tender-row-state">Open</span><span class="closing_date">12/01/2099 10:30 AM</span>
        <input type="hidden" name="_csrf" value="private-data"></div>''')
        pages.append(p)
    with pytest.raises(FetchError,match='Incomplete SA'):read_files(pages[:1])
    content=read_files(pages)
    assert b'private-data' not in content
    assert len(parse_bytes(cfg,content)['sa_tenders'])==2

def test_wa_identity_and_admin(db,cfg):
    cfg=replace(cfg,enrich_after_fetch=True,electrical_ingest=True)
    c=create_app(cfg,db).test_client()
    csv='source_id,reference_no,title,state,closing_at,external_id\nwa,WA-11,Electrical services,WA,2099-07-02,60123\n'
    def post(auth,content=csv):
        return c.post('/api/sources/notice-import',headers=headers(auth),json={'csv':content})
    assert post(cfg.admin_key).status_code==401
    new(db,'reader@test.example','viewer')
    assert post(login(c,'reader@test.example')['access_token']).status_code==403
    new(db,'admin@test.example','admin')
    token=login(c,'admin@test.example')['access_token']
    assert post(token,csv.replace('60123','bad')).status_code!=200
    assert post(token,csv.replace('2099-07-02','')).status_code!=200
    assert post(token,csv.replace('2099-07-02','2001-01-01')).status_code!=200
    result=post(token)
    assert result.status_code==200,result.json
    assert result.json['result'][0]['new']==1
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        row.raw_payload={'fields':{'detail':{'unspsc':['electric']}}}
        row.description='Electrical works from detail page'
    assert post(token).json['result'][0]['new']==0
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        assert row.description=='Electrical works from detail page'
        assert row.raw_payload['fields']['detail']['unspsc']==['electric']
        assert row.external_id=='60123' and '?id=60123&' in row.tender_url

def test_auto_import(tmp_path,db,cfg):
    sid='tenderlink_tamworth'
    cfg=replace(cfg,sources={**cfg.sources,sid:replace(cfg.sources[sid],enabled=True,format='tamworth_html')})
    import time,os
    tmp_path.chmod(0o700)
    p=tmp_path/'tamworth.html'
    p.write_text('The following 1 tender notice is current. TAMW-991 Electrical work 17/12/2099 11:00 AM AET')
    os.utime(p,(time.time()-45,)*2)
    poll_inbox(db,replace(cfg,enrich_after_fetch=True),tmp_path)
    assert len(list(tmp_path.glob('*.done')))==1
    with db.transaction() as s:
        assert s.scalar(select(Tender)).external_id=='TAMW-991'


def test_sa_supplier_form_and_redirect(monkeypatch):
    from bs4 import BeautifulSoup
    from types import SimpleNamespace
    from urllib.parse import parse_qs
    form=BeautifulSoup('''<form id="supplierLoginForm" action="/login" method="post">
        <input name="_csrf" value="synthetic"/><input name="username"/><input name="password"/>
        <input name="tenantCode" value="sa"/><input name="businessType" value="SUPPLIER"/>
        </form>''','html.parser')
    monkeypatch.setenv('SA_TENDERS_USERNAME','synthetic-supplier')
    monkeypatch.setenv('SA_TENDERS_PASSWORD','test-only')
    calls=[]
    def login_request(request):
        assert str(request.url)==SA+'/login' and request.method=='POST'
        assert request.headers['Origin']==SA
        assert parse_qs(request.content.decode())['_csrf']==['synthetic']
        calls.append(1)
        return httpx.Response(302,headers={'Location':'/supplier/'})
    with httpx.Client(transport=httpx.MockTransport(login_request)) as http:
        c=SimpleNamespace(client=http,validate=lambda url:url,remaining=lambda:10,
                          cfg=SimpleNamespace(delay_ms=0,http_timeout=3))
        _sa_login(c,form)
        form.select_one('input[name="_csrf"]').decompose()
        with pytest.raises(FetchError):
            _sa_login(c,form)
        assert len(calls)==1
