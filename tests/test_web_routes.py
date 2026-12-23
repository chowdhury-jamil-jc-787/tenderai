"""Offline portal, worker and API checks."""
from dataclasses import replace
from types import SimpleNamespace
from datetime import timedelta
import pytest
from sqlalchemy import select
from app.adapters import web_portals as web
from app.adapters.portal_notices import TL, SA, _sa_login
from app.adapters.registry import adapter_for
from app.adapters.wa_html import WA_HOME, WA_URL
from app.errors import FetchError
from app.http import FeedClient,Response
from app.models import Tender,now
from app.services import area_routes,collector,queries
from app.services.ors_routes import renewal_age,stored_route
from app.services.opportunities import CBD
from test_site_refresh import live,road,collect,complete
from test_two_way_routes import page
from test_v2 import raw


@pytest.fixture
def portals(cfg,monkeypatch):
    from app.adapters.portal_notices import PORTALS
    sources=dict(cfg.sources)
    for sid,(prefix,host) in web.SOURCES.items():
        monkeypatch.delenv(prefix+'_APPROVED_FEED_URL',raising=False)
        monkeypatch.delenv(prefix+'_PORTAL_READER',raising=False)
        fmt,url,zone=PORTALS.get(sid,('wa_html',WA_URL,'Australia/Perth'))
        sources[sid]=replace(sources[sid],enabled=True,url=url,format=fmt,allowed_hosts=(host,),timezone=zone)
    return replace(cfg,sources=sources,geo_checks_per_run=0,enrich_after_fetch=True)


@pytest.mark.parametrize('sid',['tenderlink_tamworth','wa_tenders','sa_tenders'])
def test_web_reader(portals,sid,db,monkeypatch):
    class Offline:
        def __init__(self,cfg,source):
            assert source.id==sid
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def remaining(self): return 2
        def get(self,url,accept):
            if url==TL:
                body='The following 1 tender notice is current. TAMW-123 Electrical works 23/12/2099 11:00 AM AET'
            elif url.startswith(SA+'/'):
                body="""Records: 1 <div id="tenderRow2" data-tender-code="SA01">
                    <a class="tenderRowTitle" href="/tender/view?id=2">Electrical works</a>
                    <span class="tender-row-state">Open</span><span class="closing_date">12/01/2099 10:30 AM</span>
                    <input type="hidden" name="_csrf" value="private-data"></div>"""
            elif url==WA_HOME:
                body=f'<a href="{WA_URL}">New This Week</a>'
            else:
                assert url==WA_URL
                body="""<table id="tenderSearchResultsTable"><tbody>
                    <tr><td>Agency</td><td>Electrical</td>
                    <td><b>WA1</b><span class="tenderState">Current</span><br>Request</td>
                    <td><a href="/watenders/tender/display/tender-details.action?id=1&amp;CSRFNONCE=private-data">Electrical works</a></td>
                    <td><span class="SUMMARY_CLOSINGDATE">1 Feb, 2099 2:30 PM</span></td></tr></tbody></table>"""
            return Response(body.encode(),url)
    monkeypatch.setattr(web,'PortalBrowser',Offline)
    collector.sync_sources(db,portals)
    job=collector.collect(db,portals,sid)
    assert job['status']=='succeeded',job
    assert job['result']['collection_method']=='portal_browser'
    assert job['result']['new']==1
    with db.transaction() as session:
        assert 'private-data' not in str(session.scalar(select(Tender)).raw_payload)


def test_access_denied_does_not_change_reader(portals,monkeypatch):
    source=portals.sources['wa_tenders']
    b=web.PortalBrowser(portals,source)
    assert b.allowed(WA_HOME) and not b.allowed(WA_HOME.replace('.au/','.au.example/'))
    b.observe(SimpleNamespace(request=SimpleNamespace(resource_type='document'),status=403,headers={}))
    with pytest.raises(FetchError,match='HTTP 403'):
        b.get(WA_HOME,None)
    assert b.refused.retry_after>=86400


def test_auth_required(portals,monkeypatch):
    from bs4 import BeautifulSoup
    monkeypatch.delenv('SA_TENDERS_USERNAME',raising=False)
    with pytest.raises(FetchError,match='supplier access'):
        _sa_login(None,BeautifulSoup('','html.parser'))
    assert queries.source_dict(portals.sources['sa_tenders'],None)['scheduled_reader']=='portal_browser'


@pytest.mark.parametrize('sid,prefix,ref',[('sa_tenders','SA','SA2'),('wa_tenders','WA','W3'),
                                             ('tenderlink_tamworth','TAMWORTH','TAMW-1')])
def test_scheduled_export(portals,monkeypatch,sid,prefix,ref):
    monkeypatch.setenv(prefix+'_APPROVED_FEED_URL','https://supplier.example/latest.csv')
    adapter=adapter_for(portals.sources[sid])
    def get(self,url,accept):
        assert self.source.allowed_hosts==('supplier.example',)
        assert url=='https://supplier.example/latest.csv'
        return Response(body.encode(),url)
    monkeypatch.setattr(FeedClient,'get',get)
    ident='123' if prefix=='WA' else ref
    body=f'source_id,reference_no,title,closing_at,external_id\n{sid},{ref},Electrical,2099-01-01,{ident}\n'
    assert web.collect(adapter,portals).records[0]['external_id']==ident
    body=body.replace('2099','2000')
    with pytest.raises(FetchError):
        web.collect(adapter,portals)
    monkeypatch.setenv(prefix+'_APPROVED_FEED_URL','http://localhost/private')
    with pytest.raises(FetchError):
        web.collect(adapter,portals)


def test_reviewed_service_towns(live,db,monkeypatch):
    live=replace(live,enrich_after_fetch=True)
    calls=road(monkeypatch)
    ref='GWEOS/RFT/107645/1'
    record=dict(raw(ref,state=None),reference_no=ref,organisation='Department of Defence - CASG',
                title='Hazardous Area Electrical Support Services Contract')
    collect(db,live,[record])
    complete(db,live)
    result=page(db,live)
    assert result['state']=='SA'
    assert [p['destination'] for p in result['planning_routes']]==['Edinburgh SA','Port Wakefield SA']
    assert len(calls)==2 and result['distance_from_cbd_km'] is None
    assert not area_routes.selection(dict(record,state='WA'))
    assert not area_routes.selection(dict(record,state='SA',location_source='manual'))
    assert not area_routes.selection(dict(record,state='SA',organisation='Another buyer'))


def test_road_only(live,db,monkeypatch):
    from app.services import area_routes as a
    d=dict(organisation='Power and Water Corporation',state='NT',reference_no='RFT0891',
           title='Wurrumiyanga - New Substation',location_verified=True,
           suburb='Wurrumiyanga',location_precision='gazetteer_locality')
    assert a.selection(d)[1]==('Cullen Bay Ferry',)
    view=dict(d,distance_from_cbd_km=50)
    a.display(SimpleNamespace(),view,live,CBD,now(),False)
    assert not view['planning_routes']
    assert not a.selection(dict(d,location_precision='address'))
    for ref in a.MISSING:
        view=dict(reference_no=ref)
        a.display(SimpleNamespace(),view,live,CBD,now(),False)
        assert view['route_note'] and not view['planning_routes']


def test_renewal_window(live,db,monkeypatch):
    from test_two_way_routes import install_roads
    install_roads(monkeypatch)
    collect(db,live,[dict(raw('ABC',state='NSW',location='Dubbo NSW'), organisation='Example Buyer')])
    complete(db,live)
    with db.transaction() as s:
        row=s.scalar(select(Tender))
        assert renewal_age(live)==3240
        assert stored_route(row,live,CBD,row.route_calculated_at+timedelta(seconds=3300))
        assert not stored_route(row,live,CBD,row.route_calculated_at+timedelta(seconds=3600))


def test_sa_form_session(portals,monkeypatch):
    from bs4 import BeautifulSoup
    monkeypatch.setenv('SA_TENDERS_USERNAME','sample')
    monkeypatch.setenv('SA_TENDERS_PASSWORD','test-only')
    doc=BeautifulSoup("""<form id="supplierLoginForm" action="/login" method="post">
      <input name="_csrf" value="one"><input name="username"><input name="password">
      <input name="businessType" value="SUPPLIER"><input name="tenantCode" value="sa"></form>""",'html.parser')
    client=web.PortalBrowser(portals,portals.sources['sa_tenders'])
    client.error=TimeoutError
    calls=[]
    def sent(url,**kwargs):
        assert url==SA+'/login' and kwargs['max_redirects']==0
        assert kwargs['form']['_csrf']=='one'
        calls.append(1)
        return SimpleNamespace(status=302,headers={'location':location},dispose=lambda:None)
    client.page=SimpleNamespace(url=SA+'/login',request=SimpleNamespace(post=sent))
    location='/dashboard'
    _sa_login(client,doc)
    location='https://wrong.invalid/auth'
    with pytest.raises(FetchError,match='incomplete'):
        _sa_login(client,doc)
    client.page.url='https://wrong.invalid/login'
    with pytest.raises(FetchError,match='origin'):
        _sa_login(client,doc)
    assert len(calls)==2


def test_wa_search_session(portals):
    from app.adapters.wa_html import _post_day,SEARCH_BASE
    client=web.PortalBrowser(portals,portals.sources['wa_tenders'])
    client.error=TimeoutError
    def sent(url,**kwargs):
        assert url.startswith(SEARCH_BASE+'?') and kwargs['max_redirects']==0
        assert kwargs['form']['state']=='Open'
        assert kwargs['form']['openingDateFromString']==kwargs['form']['openingDateToString']
        return SimpleNamespace(status=200,headers={'content-type':'text/html'},dispose=lambda:None,body=lambda:b'page')
    client.page=SimpleNamespace(request=SimpleNamespace(post=sent))
    assert _post_day(client,portals,'text/html',SEARCH_BASE+'?action=search',now().date())==b'page'
