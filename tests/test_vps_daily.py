"""VPS queue and portal response tests. Never contact a live provider."""
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from sqlalchemy import select
from app import cli
from app.adapters import web_portals as web, wa_html as wa
from app.adapters.portal_notices import TL, Tamworth, wait_tamworth
from app.errors import FetchError
from app.http import Response
from app.models import Tender, SourceState
from app.services import collector, queries
from test_web_routes import portals

WA='wa_tenders'
TAM='tenderlink_tamworth'
AT=datetime(2026,12,23,8,0)
MENU=f'<a href="{wa.WA_URL}">View Now</a>'.encode()
WEEK=b"""<table id="tenderSearchResultsTable"><tbody>
<tr><td>Agency</td><td>Electrical</td>
<td><b>WA1</b><span class="tenderState">Current</span><br>Request</td>
<td><a href="/watenders/tender/display/tender-details.action?id=71852&amp;CSRFNONCE=test-secret">Electrical switchboards</a></td>
<td><span class="SUMMARY_CLOSINGDATE">1 Feb, 2099 2:30 PM</span></td></tr></tbody></table>"""
HEAD='The following 2 tender notices are current.'
ONE='TAMW-101 Electrical lighting 14/1/2099 11:00 AM AET'
TWO='TAMW-102 Office stationery 18/2/2099 11:00 AM AET'

class Offline:
    def __init__(self,cfg,source):
        self.cfg=cfg
    def __enter__(self): return self
    def __exit__(self,*a): pass
    def remaining(self): return 120
    def get(self,url,accept):
        if url==TL:
            return Response(' '.join([HEAD,ONE,TWO]).encode(),url)
        if url==wa.WA_HOME:
            return Response(MENU,url)
        if url==wa.WA_URL:
            return Response(WEEK,url)
        if url.startswith(wa.DETAIL_BASE):
            raise FetchError('HTTP 403 detail refused',86400)
        raise AssertionError('unexpected request')

@pytest.fixture
def daily(db,portals,monkeypatch):
    monkeypatch.setattr(web,'PortalBrowser',Offline)
    monkeypatch.setattr(collector,'now',lambda:AT)
    monkeypatch.setattr(wa,'_mode',lambda: pytest.fail('date form must not run'))
    cfg=replace(portals,daily_collection=True,electrical_ingest=True)
    collector.sync_sources(db,cfg)
    with db.transaction() as s:
        for sid in (WA,TAM):
            s.get(SourceState,sid).next_fetch_at=AT-timedelta(days=1)
    return cfg

def test_main_worker_once_at_two(db,daily,monkeypatch):
    monkeypatch.setattr(collector,'now',lambda: AT-timedelta(seconds=1))
    assert collector.due_sources(db,daily)==[]
    assert cli.collect_due_source(db,daily,WA) is None
    monkeypatch.setattr(collector,'now',lambda:AT)
    assert {WA,TAM}<=set(collector.due_sources(db,daily))
    assert cli.vps_order(['sl360',WA,'sa_tenders',TAM],True,False)==[TAM,WA,'sl360','sa_tenders']
    for sid in (TAM,WA):
        assert cli.scheduled_here(db,sid,False)
        assert not cli.scheduled_here(db,sid,True)
        result=cli.collect_due_source(db,daily,sid)
        assert result['status']=='succeeded', result
        summary=result['result']
        assert summary['portal_scheduled'] and summary['new']==1
        assert summary['received']==(1 if sid==WA else 2)
        assert cli.collect_due_source(db,daily,sid) is None
    with db.transaction() as s:
        assert set(s.scalars(select(Tender.reference_no)))=={'WA1','TAMW-101'}
        assert not any('test-secret' in str(t.raw_payload) for t in s.scalars(select(Tender)))
    status={r['id']:r for r in queries.list_sources(db,daily)}
    assert status[WA]['last_details_pending']==1 and status[WA]['last_detail_refusal']
    assert status[WA]['last_missing_publication_dates']==1
    assert status[TAM]['last_non_electrical']==1 and status[TAM]['last_portal_scheduled']
    assert 'portal_revision' not in status['sa_tenders']
    monkeypatch.setattr(collector,'now',lambda:AT+timedelta(days=1))
    for sid in (WA,TAM):
        assert cli.collect_due_source(db,daily,sid)['result']['new']==0

def test_wa_block_does_not_erase_or_claim_success(db,daily,monkeypatch):
    assert cli.collect_due_source(db,daily,WA)['status']=='succeeded'
    at=AT+timedelta(days=1)
    monkeypatch.setattr(collector,'now',lambda:at)
    calls=[]
    def refused(self,url,accept):
        calls.append(url)
        if url==wa.WA_HOME: return Response(MENU,url)
        raise FetchError('HTTP 403',90000)
    monkeypatch.setattr(Offline,'get',refused)
    result=cli.collect_due_source(db,daily,WA)
    assert result['status']=='failed' and '403 at WA weekly' in result['error']
    assert calls==[wa.WA_HOME,wa.WA_URL]
    assert cli.collect_due_source(db,daily,WA) is None
    with db.transaction() as s:
        state=s.get(SourceState,WA)
        assert state.next_fetch_at>=at+timedelta(seconds=90000)
        assert state.last_success_at==AT
        assert s.scalar(select(Tender.reference_no))=='WA1'

def test_empty_electrical_success(db,daily,monkeypatch):
    monkeypatch.setattr(Offline,'get',lambda self,url,accept:Response(
        (HEAD+' '+ONE.replace('Electrical lighting','Office desks')+' '+TWO).encode(),url))
    run=cli.collect_due_source(db,daily,TAM)
    assert run['status']=='succeeded'
    assert run['result']['received']==run['result']['skipped_non_electrical']==2
    assert run['result']['new']==0

def test_menu_navigation_and_partial_render(portals):
    client=web.PortalBrowser(portals,portals.sources[WA])
    page=client.page=Mock()
    page.url=wa.WA_HOME
    nodes=page.locator.return_value
    nodes.count.return_value=2
    node=nodes.nth.return_value
    node.is_visible.side_effect=[False,True]
    node.evaluate.return_value=wa.WA_URL
    event=SimpleNamespace(value='weekly')
    from contextlib import nullcontext
    page.expect_navigation.return_value=nullcontext(event)
    assert client._open_wa_week(wa.WA_URL)=='weekly'
    node.click.assert_called_once()
    page.goto.assert_not_called()
    page.evaluate.side_effect=[HEAD,HEAD+' '+ONE,HEAD+' '+ONE+' '+TWO]
    wait_tamworth(client)
    assert page.wait_for_timeout.call_count==2

@pytest.mark.parametrize('page',[HEAD+' '+ONE,HEAD+' '+ONE+' '+ONE,
    'Access denied. '+HEAD+' '+ONE+' '+TWO,'Sign in','All Current Tenders no current tenders '+ONE])
def test_tamworth_does_not_accept_partial_or_refused(page):
    with pytest.raises(FetchError):
        Tamworth(None).parse(page,TL)

def test_tamworth_explicit_empty_and_tables():
    assert Tamworth(None).parse('All Current Tenders. No current tenders',TL)==([],None)
    markup='<table>'+''.join('<tr><td>'+s+'</td></tr>' for s in (ONE,TWO))+'</table>'
    assert len(Tamworth(None).parse(HEAD+markup,TL)[0])==2
