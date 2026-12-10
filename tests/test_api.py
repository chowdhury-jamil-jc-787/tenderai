import pytest
pytest.importorskip('flask')
pytest.importorskip('flask_swagger_ui')
from app.main import create_app
from app.services import collector


def test_api_auth_and_docs(db,cfg):
    app=create_app(cfg,db)
    app.testing=True
    client=app.test_client()
    assert client.get('/api/health').status_code==200
    assert client.get('/api/tenders').status_code==401
    read={'Authorization':'Bearer '+cfg.read_key}
    admin={'Authorization':'Bearer '+cfg.admin_key}
    assert client.get('/api/sources',headers=read).json['count']==11
    assert client.post('/api/sources/vendorpanel/test',headers=read).status_code==403
    assert client.get('/api/tenders?limit=0',headers=admin).status_code==400
    assert client.get('/api/tenders',headers=admin).json['results']==[]
    spec=client.get('/api/openapi.json').json
    assert '/api/tenders' in spec['paths']
    assert client.get('/docs/').status_code==200


def test_api_collection_mock(db,cfg,monkeypatch):
    monkeypatch.setattr(collector,'collect',lambda *a,**k:{'id':1,'source_id':'vendorpanel','status':'succeeded','result':{'new':2},'error':None})
    client=create_app(cfg,db).test_client()
    assert client.post('/api/sources/vendorpanel/fetch',headers={'Authorization':'Bearer '+cfg.admin_key}).json['result']['result']['new']==2
