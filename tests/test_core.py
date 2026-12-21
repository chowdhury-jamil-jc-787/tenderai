from dataclasses import replace
from datetime import datetime,timedelta
import json
import pytest
from sqlalchemy import select,func
from sqlalchemy.schema import CreateTable,CreateIndex
from sqlalchemy.dialects import mysql
from app.adapters.rss import RSSAdapter
from app.adapters.registry import adapter_for
from app.adapters.json_api import JSONAdapter
from app.adapters.base import FeedResult
from app.config import Source
from app.errors import FetchError,BusyError
from app.models import Tender,SourceState,FetchRun,now
from app.normalization import prepare,normalize,date_parts
from app.services import collector,queries
from app.db import Base

RSS=b'''<?xml version="1.0"?><rss version="2.0" xmlns:x="https://example.org/fields"><channel><title>Fixture only</title><item><guid>VP123</guid><title>Electrical upgrade</title><link>/PublicTenders/123</link><description><![CDATA[<p>Issued by: Test Council</p><p>VP Reference: VP123</p><p>Closing: 31/12/2099 2:00 PM</p>Lighting works]]></description><x:region>NSW</x:region><category>Electrical</category><pubDate>Tue, 01 Dec 2026 00:00:00 GMT</pubDate><enclosure url="/documents/1.pdf" type="application/pdf"/></item></channel></rss>'''

class FixtureAdapter:
    def __init__(self,records):
        self.records=records
    def collect(self,cfg,capture=None):
        return FeedResult(records=self.records,pages=1,warnings=['fixture only'])

@pytest.fixture
def raw(cfg):
    return adapter_for(cfg.sources['vendorpanel']).parse(RSS,cfg.sources['vendorpanel'].url)[0][0]

def test_catalog(cfg):
    assert len(cfg.sources) == 11

    assert {
        s.id for s in cfg.sources.values() if s.enabled
    } == {
        'vendorpanel',
        'austender',
        'nt_tenders',
        'vic_tenders',
        'wa_tenders',
        'tas_tenders',
        'qld_tenders'
    }

    assert all(
        s.format == 'deferred'
        for s in cfg.sources.values()
        if not s.enabled
    )

def test_vendorpanel_mapping(cfg,raw):
    row=normalize(raw,cfg.sources['vendorpanel'])
    assert row['reference_no']=='VP123'
    assert row['organisation']=='Test Council'
    assert row['state']=='NSW'
    assert row['closing_at']==datetime(2099,12,31,3)
    assert row['closing_precision']=='assumed_timezone'
    assert row['documents'][0]['url'].endswith('/documents/1.pdf')
    assert row['tender_url'].endswith('/PublicTenders/123')

def test_austender_title_reference(cfg):
    xml=b'<rss><channel><item><guid>abc</guid><title>S-EST11244: Test construction</title><link>https://www.tenders.gov.au/Atm/Show/abc</link></item></channel></rss>'
    source=cfg.sources['austender']
    row=normalize(adapter_for(source).parse(xml,source.url)[0][0],source)
    assert row['reference_no']=='S-EST11244'
    assert row['closing_at'] is None and row['organisation'] is None

def test_feed_pagination(cfg):
    atom=b'''<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://www.vendorpanel.com.au/feed/"><link rel="next" href="2"/><entry><id>x</id><title>Test</title><link href="item"/><link rel="next" href="not-feed-next"/></entry></feed>'''
    rows,next_=RSSAdapter(cfg.sources['vendorpanel']).parse(atom,'https://www.vendorpanel.com.au/')
    assert rows[0]['tender_url']=='https://www.vendorpanel.com.au/feed/item'
    assert next_=='https://www.vendorpanel.com.au/feed/2'

def test_reject_html_and_entities(cfg):
    adapter=RSSAdapter(cfg.sources['vendorpanel'])
    for bad in [b'<html><body>Login</body></html>',b'<!DOCTYPE x [<!ENTITY a "boom">]><rss><channel><item><title>&a;</title></item></channel></rss>',b'<rss><channel><item><guid>a</guid></item></channel></rss>']:
        with pytest.raises(FetchError):
            adapter.parse(bad,'https://www.vendorpanel.com.au/')

def test_json_mapping(cfg):
    src=Source.parse({'id':'future','name':'Future','format':'json','website':'https://example.com','url':'https://example.com/api','options':{'params':{'status':'open'},'items_path':'data.rows','next_path':'next','fields':{'title':'title','external_id':'id','tender_url':'url'}}})
    adapter=JSONAdapter(src)
    assert 'status=open' in adapter.start_url()
    rows,nxt=adapter.parse(b'{"data":{"rows":[{"id":1,"title":"Test","url":"/1"}]},"next":"/next"}',src.url)
    assert rows[0]['tender_url']=='https://example.com/1' and nxt=='https://example.com/next'

def test_dedup(cfg,raw):
    records,duplicates=prepare(FeedResult([raw,raw]),cfg.sources['vendorpanel'])
    assert len(records)==1 and duplicates==1
    with pytest.raises(FetchError):
        prepare(FeedResult([raw,dict(raw,title='Different')]),cfg.sources['vendorpanel'])

def test_dates():
    timestamp,d,expiry,precision=date_parts('2027-01-05','Australia/Sydney')
    assert timestamp is None and d.isoformat()=='2027-01-05' and expiry==datetime(2027,1,5,13) and precision=='date'
    assert date_parts('not a date','Australia/Sydney')[3]=='unparsed'
    assert date_parts('2027-01-05T12:00:00+11:00','Australia/Sydney')[0]==datetime(2027,1,5,1)

def test_filter_and_probe(cfg,raw):
    cfg=replace(cfg,keywords=('electrical',),states=('NSW',),categories=('electrical',))
    result=collector.probe(cfg,'vendorpanel',adapter=FixtureAdapter([raw,dict(raw,external_id='other',state='WA')]))
    assert result['selected']==1 and result['filtered_out']==1
    assert result['field_coverage']['closing_at']==2

def test_insert_update_and_replay(db,cfg,raw):
    def run(items):
        return collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter(items))
    assert run([raw])['result']['new']==1
    assert run([raw])['result']['unchanged']==1
    assert run([dict(raw,title='Changed title')])['result']['updated']==1
    rows=queries.list_tenders(db,cfg,{})['results']
    assert len(rows)==1 and rows[0]['title']=='Changed title'
    assert queries.tender_detail(db,rows[0]['id'])['documents']

def test_empty_does_not_delete(db,cfg,raw):
    first=collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([raw]))
    assert first['status']=='succeeded'
    current=queries.list_tenders(db,cfg,{})
    assert current['count']==1
    tender_id=current['results'][0]['id']

    empty=collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([]))
    assert empty['status']=='succeeded'
    assert queries.stats(db)['total']==1
    assert queries.list_tenders(db,cfg,{'current_only':'true'})['count']==0
    assert queries.list_tenders(db,cfg,{})['count']==0

    history=queries.list_tenders(db,cfg,{'current_only':'false'})
    assert history['count']==1
    assert history['results'][0]['id']==tender_id
    assert history['results'][0]['seen_in_latest_collection'] is False

def test_failure_preserves_previous_data(db,cfg,raw):
    collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([raw]))
    failed=collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([dict(raw,title='')]))
    assert failed['status']=='failed'
    assert queries.stats(db)['total']==1
    assert queries.stats(db)['seen_in_latest_collection']==1
    assert queries.get_run(db,failed['id'])['status']=='failed'

def test_transaction_rollback(db,cfg,raw,monkeypatch):
    original=collector.persist
    collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([raw]))
    def fail(*a,**k):
        original(*a,**k)
        raise FetchError('simulated write failure')
    monkeypatch.setattr(collector,'persist',fail)
    r=collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([dict(raw,title='Should rollback'),dict(raw,external_id='NEW')]))
    assert r['status']=='failed'
    assert queries.list_tenders(db,cfg,{})['results'][0]['title']=='Electrical upgrade'
    assert queries.stats(db)['total']==1

def test_pagination_search_and_category(db,cfg,raw):
    collector.collect(db,cfg,'vendorpanel',adapter=FixtureAdapter([dict(raw,external_id=str(i),title=f'Lighting {i}') for i in range(5)]))
    page=queries.list_tenders(db,cfg,{'limit':2,'q':'Lighting','state':'NSW','category':'Electrical'})
    second=queries.list_tenders(db,cfg,{'limit':2,'cursor':page['next_cursor'],'q':'Lighting','category':'Electrical'})
    third=queries.list_tenders(db,cfg,{'limit':2,'cursor':second['next_cursor'],'q':'Lighting'})
    ids=[r['id'] for p in [page,second,third] for r in p['results']]
    assert len(ids)==len(set(ids))==5 and ids==sorted(ids,reverse=True)
    assert not third['has_more']

def test_lock_and_recovery(db,cfg):
    source=cfg.sources['vendorpanel']
    first=collector.claim(db,cfg,source)
    with pytest.raises(BusyError):
        collector.claim(db,cfg,source)
    with db.transaction() as s:
        s.get(SourceState,source.id).lease_until=now()-timedelta(seconds=1)
    second=collector.claim(db,cfg,source)
    assert first!=second and queries.get_run(db,first)['status']=='failed'
    with db.transaction() as s:
        with pytest.raises(Exception,match='stale result'):
            collector.fenced(s,source.id,first)

def test_mysql_schema_compiles():
    for table in Base.metadata.sorted_tables:
        ddl=str(CreateTable(table).compile(dialect=mysql.dialect()))
        assert 'CREATE TABLE' in ddl
        for index in table.indexes:
            expected = 'CREATE UNIQUE INDEX' if index.unique else 'CREATE INDEX'
            assert expected in str(CreateIndex(index).compile(dialect=mysql.dialect()))
