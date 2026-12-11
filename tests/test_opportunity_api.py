"""HTTP and authorization tests; use fixture DB only, never the production URL."""
import pytest
pytest.importorskip('flask')
pytest.importorskip('flask_swagger_ui')
from app.main import create_app
from app.services import collector
from test_v2 import Feed, raw
from test_v2_api import headers, new, login


def test_shared_workflow_http(db,cfg):
    new(db,'editor@example.com','estimator'); new(db,'reader@example.com','viewer'); new(db,'admin@example.com','super_admin')
    assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw()]))['status']=='succeeded'
    c=create_app(cfg,db).test_client()
    eh=headers(login(c,'editor@example.com')['access_token'])
    vh=headers(login(c,'reader@example.com')['access_token'])
    ah=headers(login(c,'admin@example.com')['access_token'])
    assert c.get('/api/opportunities').status_code==401
    assert c.get('/api/opportunities',headers=headers(cfg.read_key)).status_code==401
    r=c.get('/api/opportunities?period=all',headers=vh)
    assert r.status_code==200 and r.json['count']==1
    item=r.json['results'][0]; path=f'/api/opportunities/{item["id"]}'
    payload={'version':item['version'],'fields':{'fit_with':'Both companies','title':'Reviewed title','distance_from_cbd_km':52.5}}
    assert c.patch(path,json=payload,headers=vh).status_code==403
    r=c.patch(path,json=payload,headers=eh); assert r.status_code==200,r.get_json()
    item=r.json['result']; assert item['title']=='Reviewed title'
    assert c.patch(path,json=payload,headers=eh).status_code==409
    r=c.post(path+'/workflow',json={'version':item['version'],'workflow':'favourite'},headers=eh)
    assert r.status_code==200
    assert c.get('/api/opportunities?tab=favourite',headers=vh).json['count']==1
    assert c.get(path+'/history',headers=vh).json['count']>=3
    assert 'Both companies' in c.get('/api/opportunities/options',headers=vh).json['result']['choices']['fit_with']
    assert c.put('/api/opportunities/options/fit_with',headers=eh,json={'values':['TEC']}).status_code==403
    assert c.put('/api/opportunities/options/fit_with',headers=ah,json={'values':['TEC']}).status_code==200
    assert c.patch('/api/opportunities/settings',headers=ah,json={'timezone':'Australia/Perth'}).status_code==200
    assert c.get('/api/opportunities/settings',headers=vh).json['result']['timezone']=='Australia/Perth'
    assert c.post('/api/opportunities',headers=vh,json={'fields':{'title':'No access'}}).status_code==403
    assert c.post('/api/opportunities',headers=eh,json={'fields':{'title':'Manual project'}}).status_code==201
    detail=c.get(path,headers=vh).json['result']; assert detail['fetched_values']['title']=='Electrical upgrade'
    assert detail['title']=='Reviewed title'
    if pytest.importorskip('PIL'):
        r=c.get(path+'/share.png',headers=vh)
        assert r.status_code==200 and r.mimetype=='image/png' and r.data.startswith(b'\x89PNG\r\n\x1a\n')
        assert 'attachment' in r.headers['Content-Disposition'] and r.headers['Cache-Control']=='no-store'
