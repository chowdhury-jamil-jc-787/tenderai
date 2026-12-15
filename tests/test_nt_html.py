from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
import pytest
from sqlalchemy import select
from app.adapters.nt_html import NTHTMLAdapter, parse_listing, enrich_detail, page_url
from app.adapters.registry import adapter_for
from app.errors import FetchError
from app.http import Response
from app.models import Tender, NTTender, NTTenderRevision, SourceState, FetchRun
from app.models_v2 import TenderRevision
from app.normalization import normalize
from app.services import collector

# Representative HTML fixtures, not live captures.
def card(i, category='Electrical/Mechanical'):
    return f'''<article><div>Tender RFT{i}</div><div>Example Agency</div>
    <h3><a href="/Tender/Details/{i}?status=Current">Tender works {i}</a></h3>
    <p>Scope of works.</p><div>{category}</div>
    <div>Closing 28/01/2099 02:00 PM ACST</div><div>Current</div></article>'''


def listing(start, stop, total=7):
    return ('<main>'+''.join(card(i) for i in range(start,stop))+f'<p>Showing {start} to {stop-1} of {total}</p></main>').encode()

DETAIL=b'<h2>Request For Tender</h2><table><tr><th>Release :</th><td>14/12/2026</td></tr><tr><th>Work location:</th><td>Darwin</td></tr></table>'

class Client:
    def __init__(self, cfg, source): self.calls=[]
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def get(self,url,accept):
        self.calls.append(url)
        if '/SearchResults/' in url:
            q=parse_qs(urlsplit(url).query)
            assert q['category']==['4'] and q['size']==['5']
            page=int(q['page'][0]); body=listing(1,6) if page==1 else listing(6,8)
        else: body=DETAIL
        return Response(body,url)

class FixtureAdapter(NTHTMLAdapter):
    def collect(self,cfg,capture=None,validators=None):
        return super().collect(cfg,client_factory=Client,capture=capture,validators=validators)


def test_nt_mapping(cfg):
    source=cfg.sources['nt_tenders']
    assert isinstance(adapter_for(source),NTHTMLAdapter)
    row=normalize(enrich_detail(parse_listing(listing(1,6))[0][0],DETAIL),source)
    assert row['external_id']=='1' and row['reference_no']=='RFT1'
    assert row['title']=='Tender works 1' and row['organisation']=='Example Agency'
    assert row['categories']==['Electrical/Mechanical'] and row['state']=='NT'
    assert row['description']=='Scope of works.' and row['location']=='Darwin'
    assert row['published_at']==datetime(2026,12,13,14,30)
    assert row['closing_at']==datetime(2099,1,28,4,30)
    assert row['raw_payload']['normalization']['published_precision']=='date'


def test_nt_pagination(cfg):
    result=FixtureAdapter(cfg.sources['nt_tenders']).collect(cfg)
    assert result.pages==2 and len(result.records)==7
    assert all(x['published_at']=='14/12/2026' for x in result.records)

@pytest.mark.parametrize('body',[b'<html>Access denied</html>',card(1,'Hydraulic').encode(),(card(1)+card(2,'Hydraulic')).encode()])
def test_nt_fails_closed(body):
    with pytest.raises(FetchError): parse_listing(body)


def test_nt_empty_and_missing_release():
    assert parse_listing(b'<p>No current tenders found</p>')==([],None)
    with pytest.raises(FetchError): enrich_detail({'raw_payload':{}},b'<p>Access denied</p>')


def test_nt_repeated_page(cfg):
    class Repeated(Client):
        def get(self,url,accept): return Response(listing(1,6),url)
    with pytest.raises(FetchError,match='duplicate'):
        NTHTMLAdapter(cfg.sources['nt_tenders']).collect(cfg,client_factory=Repeated)


def test_nt_storage_replay_isolated(db,cfg):
    source=replace(cfg.sources['nt_tenders'],enabled=True)
    cfg=replace(cfg,sources=dict(cfg.sources,nt_tenders=source))
    def run(adapter): return collector.collect(db,cfg,'nt_tenders',adapter=adapter)
    first=run(FixtureAdapter(source)); assert first['status']=='succeeded',first
    assert first['result']['new']==7
    with db.transaction() as s:
        t=s.scalar(select(NTTender).where(NTTender.external_id=='1'))
        tid=t.id; seen=t.first_seen_at
        assert len(list(s.scalars(select(Tender))))==0
        assert len(list(s.scalars(select(TenderRevision))))==0
        assert len(list(s.scalars(select(NTTenderRevision))))==7
    second=run(FixtureAdapter(source)); assert second['status']=='succeeded',second
    assert second['result']['new']==0 and second['result']['unchanged']==7
    with db.transaction() as s:
        t=s.get(NTTender,tid)
        assert t.first_seen_at==seen and t.electrical_relevant
        assert len(list(s.scalars(select(NTTender))))==7
        assert s.get(SourceState,'nt_tenders').last_success_run_id==second['id']
    class Fail(FixtureAdapter):
        def collect(self,*args,**kwargs): raise FetchError('HTTP 403: blocked')
    failed=run(Fail(source)); assert failed['status']=='failed'
    with db.transaction() as s:
        assert s.get(SourceState,'nt_tenders').last_success_run_id==second['id']
        assert s.get(FetchRun,failed['id']).status=='failed'
        assert len(list(s.scalars(select(NTTender))))==7
        assert len(list(s.scalars(select(Tender))))==0


def test_nt_read_endpoints(db,cfg):
    from app.main import create_app
    source=replace(cfg.sources['nt_tenders'],enabled=True)
    cfg=replace(cfg,sources=dict(cfg.sources,nt_tenders=source))
    result=collector.collect(db,cfg,'nt_tenders',adapter=FixtureAdapter(source))
    assert result['status']=='succeeded',result
    client=create_app(cfg,db).test_client()
    headers={'Authorization':'Bearer '+cfg.read_key}
    assert client.get('/api/nt/tenders').status_code==401
    page=client.get('/api/nt/tenders?limit=3',headers=headers).get_json()
    assert page['count']==3 and page['has_more']
    second=client.get('/api/nt/tenders?limit=3&cursor='+str(page['next_cursor']),headers=headers).get_json()
    assert len(set(x['id'] for x in page['results']+second['results']))==6
    item=page['results'][0]
    assert client.get('/api/nt/tenders/'+str(item['id']),headers=headers).get_json()['result']['source_id']=='nt_tenders'
    assert client.get('/api/tenders/'+str(item['id']),headers=headers).status_code==404


def test_additive_nt_setup(db):
    from create_nt_tables import create_nt_tables
    assert create_nt_tables(db)==0
    assert create_nt_tables(db)==0


def test_nt_read_queries(db,cfg):
    from app.services.nt_queries import list_nt_tenders, nt_tender_detail
    from app.services import queries
    source=replace(cfg.sources['nt_tenders'],enabled=True)
    cfg=replace(cfg,sources=dict(cfg.sources,nt_tenders=source),states=('NSW',),radius_km=25)
    result=collector.collect(db,cfg,'nt_tenders',adapter=FixtureAdapter(source))
    assert result['status']=='succeeded',result
    assert result['result']['selected']==7
    first=list_nt_tenders(db,cfg,{'limit':'3','current_only':'true'})
    second=list_nt_tenders(db,cfg,{'limit':'3','cursor':str(first['next_cursor'])})
    assert first['count']==3 and first['has_more'] and second['count']==3
    assert len({r['id'] for r in first['results']+second['results']})==6
    assert list_nt_tenders(db,cfg,{'q':'Tender works 1'})['count']==1
    assert nt_tender_detail(db,first['results'][0]['id'])['source_id']=='nt_tenders'
    assert queries.list_tenders(db,cfg,{'scope':'all','current_only':'false'})['count']==0


def test_nt_and_vendorpanel_ids_are_isolated(db,cfg):
    from app.adapters.base import FeedResult
    from app.services.nt_queries import nt_tender_detail
    from app.models_v2 import Opportunity
    class VendorFixture:
        def collect(self,cfg,capture=None):
            return FeedResult(records=[dict(external_id='1',title='Legacy electrical works',state='NSW',categories=['Electrical'],status='open',closing_at='28/01/2099 02:00 PM')],pages=1)
    legacy=collector.collect(db,cfg,'vendorpanel',adapter=VendorFixture())
    assert legacy['status']=='succeeded',legacy
    with db.transaction() as s:
        legacy_row=s.scalar(select(Tender)); legacy_id=legacy_row.id
        s.add(Opportunity(tender_id=legacy_id,workflow='favourite',overrides={'fit_with':'TEC'},version=1))
    source=replace(cfg.sources['nt_tenders'],enabled=True)
    cfg=replace(cfg,sources=dict(cfg.sources,nt_tenders=source))
    result=collector.collect(db,cfg,'nt_tenders',adapter=FixtureAdapter(source))
    assert result['status']=='succeeded',result
    with db.transaction() as s:
        assert len(list(s.scalars(select(Tender))))==1
        assert s.get(Tender,legacy_id).title=='Legacy electrical works'
        assert s.get(Opportunity,legacy_id).workflow=='favourite'
        assert s.get(NTTender,legacy_id).source_id=='nt_tenders'
        assert len(list(s.scalars(select(TenderRevision))))==1
        assert len(list(s.scalars(select(NTTenderRevision))))==7
    assert nt_tender_detail(db,legacy_id)['title']!='Legacy electrical works'
