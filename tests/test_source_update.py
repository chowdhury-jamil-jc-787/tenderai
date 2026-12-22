"""Offline regression tests. These fixtures contain no portal data."""
from dataclasses import replace
import json
import os
from pathlib import Path
import time
import pytest
from sqlalchemy import select
from app.adapters.wa_html import _weekly_page, WA_HOME, WA_URL
from app.config import Settings
from app.errors import FetchError
from app.http import Response
from app.main import create_app
from app.models import Tender
from app.services import settings_service
from app.services.notice_import import import_file, poll_inbox, parse_export
from test_v2_api import headers

CSV = '''source_id,reference_no,title,state,closing_at,location
sa_tenders,S1,Electrical maintenance,SA,2099-05-16 11:00,Adelaide SA 5000
sa_tenders,S2,Office stationery,SA,2099-05-15,
providers360,P1,Electrical works,WA,2099-05-16T14:00:00+08:00,Perth WA 6000
sl360,P1,Electrical works,WA,2099-05-16T14:00:00+08:00,Perth WA 6000
tamworth,T1,Switchboard upgrade,NSW,04/02/2099 11:00 AM AET,Tamworth NSW 2340
'''


def test_legacy_catalogue(cfg, db, monkeypatch, tmp_path):
    entries = [{'name':sid,'website':'https://example.org/','format':'deferred','enabled':False,'id':sid}
               for sid in ['qld_tenders','tas_tenders','sa_tenders','sl360','tenderlink_tamworth','providers360']]
    for k,v in dict(ENV_FILE=str(tmp_path/'empty'), DATABASE_URL='sqlite://', API_ADMIN_KEY='X'*40,
                    API_READ_KEY='Y'*40, SOURCES_JSON=json.dumps(entries)).items():
        monkeypatch.setenv(k,v)
    settings=Settings.load()
    for sid in ['qld_tenders','tas_tenders']:
        src=settings.sources[sid]
        assert src.enabled and src.url==cfg.sources[sid].url
    assert not any(settings.sources[r['id']].enabled for r in entries[2:])
    with db.transaction() as session:
        settings_service.set_source(session, settings, 'tas_tenders', {'enabled':False})
    assert not settings_service.effective_config(db,settings).sources['tas_tenders'].enabled
    entries[0] = vars(replace(cfg.sources['qld_tenders'],enabled=False))
    monkeypatch.setenv('SOURCES_JSON',json.dumps(entries))
    assert not Settings.load().sources['qld_tenders'].enabled


def test_wa_menu_safe_navigation():
    calls=[]
    class Portal:
        def get(self,url,accept):
            calls.append(url)
            if url == WA_HOME:
                return Response(f'<a href="{WA_URL}&amp;CSRFNONCE=sample">New This Week</a>'.encode(),url)
            raise FetchError('HTTP 403')
    with pytest.raises(FetchError,match='403'):
        _weekly_page(Portal(),'text/html')
    assert calls==[WA_HOME,WA_URL+'&CSRFNONCE=sample']


@pytest.mark.parametrize('link', [WA_URL.replace('www.tenders.wa.gov.au','example.org'),
                                  WA_URL+'&amp;next=other', WA_URL+'&amp;CSRFNONCE=bad%20link'])
def test_wa_untrusted_menu(link):
    class Portal:
        def get(self,url,accept):
            assert url == WA_HOME
            return Response(f'<a href="{link}">New This Week</a>'.encode(),url)
    with pytest.raises(FetchError,match='missing'):
        _weekly_page(Portal(),'text/html')


def test_combined_import_and_api(cfg,db,tmp_path):
    cfg=replace(cfg,electrical_ingest=True,geo_checks_per_run=0)
    path=tmp_path/'notices.csv'
    path.write_text(CSV,encoding='utf-8-sig')
    jobs=import_file(db,cfg,path)
    assert [j['result']['new'] for j in jobs]==[1,1,1]
    assert all(j['result']['unchanged']==1 for j in import_file(db,cfg,path))
    client=create_app(cfg,db).test_client()
    auth=headers(cfg.read_key)
    for method in ['get','post']:
        call=getattr(client,method)
        r=call('/api/tenders/all',headers=auth,**({'query_string':{'tab':'all'}} if method=='get' else {'json':{'tab':'all'}}))
        assert r.status_code==200, r.json
        items=r.json['results']
        assert len(items)==3
        assert {r['source_id'] for r in items}=={'sa_tenders','sl360','tenderlink_tamworth'}
        assert {r['state'] for r in items}=={'SA','WA','NSW'}
        assert all(r['distance_from_cbd_km'] is None for r in items)
        assert next(r for r in items if r['source_id']=='sl360')['closing_at']=='2099-05-16T06:00:00Z'
    report={r['id']:r for r in client.get('/api/sources',headers=auth).json['results']}
    assert report['providers360']['canonical_source_id']=='sl360'
    assert report['sa_tenders']['collection_mode']=='authorised_csv'
    assert report['sa_tenders']['last_received']==2
    assert report['sa_tenders']['last_non_electrical']==1
    assert report['sa_tenders']['last_count']==1
    assert client.get('/api/sources/sa_tenders',headers=auth).json['result']['last_received']==2


@pytest.mark.parametrize('bad', ['sl360,P1,Lighting,WA,2099-05-16 12:00,',
                                 'sa_tenders,S1,Changed title,SA,2099-05-16,',
                                 'unknown,S5,Lightning,NSW,2099-07-11,',
                                 'sa,S3,Lighting,xx,2099-01-03,',
                                 'sa,S4,Lighting,SA,broken,'])
def test_invalid_file_is_rejected_before_writing(db,cfg,tmp_path,bad):
    path=tmp_path/'bad.csv'
    path.write_text(CSV+bad,encoding='utf-8')
    with pytest.raises(FetchError):
        import_file(db,cfg,path)
    with db.transaction() as s:
        assert s.scalar(select(Tender.id)) is None


def test_inbox_files(db,cfg,tmp_path):
    cfg=replace(cfg,electrical_ingest=True,geo_checks_per_run=0)
    tmp_path.chmod(0o700)
    files = [('good.csv',CSV),('bad.csv',CSV+'broken'),('waiting.part',CSV)]
    for name,body in files:
        p=tmp_path/name
        p.write_text(body,encoding='utf-8')
        os.utime(p,(time.time()-70,)*2)
    for _ in range(3):
        poll_inbox(db,cfg,tmp_path)
    assert len(list(tmp_path.glob('*.done')))==1
    assert len(list(tmp_path.glob('*.failed')))==1
    assert (tmp_path/'waiting.part').exists()
    with db.transaction() as s:
        assert len(list(s.scalars(select(Tender.id))))==3
