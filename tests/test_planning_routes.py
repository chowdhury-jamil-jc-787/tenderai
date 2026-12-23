from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from app.services import area_routes as areas
from app.services.location import LocationResolver
from app.services.opportunities import CBD
from app.models import now,Tender
from test_site_refresh import live,road,collect,complete
from test_two_way_routes import page
from test_v2 import raw


@pytest.fixture
def configured(live):
    return replace(live,enrich_after_fetch=True)


def test_multisite_route_views(configured,db,monkeypatch):
    calls=road(monkeypatch)
    row=dict(raw('example',state='WA'),organisation='Department of Defence - DSRG',
             title='Fleet Base West and Henderson Electrical Works, WA')
    collect(db,configured,[row])
    complete(db,configured)
    view=page(db,configured)
    assert view['distance_from_cbd_km'] is None and not view['location_verified']
    assert len(calls)==1
    assert view['planning_routes'][0]['destination']=='Henderson WA'
    assert view['planning_routes'][0]['driving_km']==23.99
    with db.transaction() as s:
        tender=s.scalar(select(Tender))
        for changed,at,refs in [(True,now(),CBD),(False,now()+timedelta(days=1),CBD),
            (False,now(),{**CBD,'WA':dict(CBD['WA'],name='Changed')})]:
            check=dict(view)
            areas.display(tender,check,configured,refs,at,changed)
            assert check['planning_routes']==[]


def test_centroids(db,configured,monkeypatch):
    calls=road(monkeypatch)
    collect(db,configured,[dict(raw('w',state='NSW'),title='Walgett electrical work')])
    with db.transaction() as s:
        t=s.scalar(select(Tender))
        t.location_verified=True
        t.latitude,t.longitude=-29.9830005,148.004152
        t.location='Walgett NSW'
        t.location_precision='suburb'
        t.suburb='Walgett'
        t.location_details={'verified':True}
    complete(db,configured)
    view=page(db,configured)
    assert view['distance_from_cbd_km']==23.99
    assert view['route_is_locality_estimate']
    assert calls[0]['coordinates'][1]==[148.11566,-30.02461]
    assert calls[1]['coordinates']==calls[0]['coordinates'][::-1]


def test_missing_and_manual(configured):
    v=dict(state='NSW',suburb='Holsworthy',latitude=-34.0682934,longitude=150.9053976,
           location_precision='suburb',location_verified=True)
    with LocationResolver(configured) as r:
        assert areas.repair(v,r)['suburb']=='Holsworthy'
        for edit in [dict(location_precision='address'),dict(location_source='manual'),
                     dict(distance_to_cbd_km=2),dict(latitude=-33),dict(location_details={'manual':True})]:
            assert not areas.repair(dict(v,**edit),r)
    assert areas.selection({'state':'QLD','title':'Australia-wide register'}) is None
    i=dict(state='NT',location_verified=True,suburb='Wurrumiyanga',location_precision='gazetteer_locality')
    areas.display(SimpleNamespace(),i,configured,CBD,now(),False)
    assert 'island' in i['route_note'].lower() and not i['planning_routes']


def test_route_confirmed_point_opt_in(db,configured,monkeypatch):
    from test_v2_api import headers,new,login
    from app.main import create_app
    calls=road(monkeypatch)
    collect(db,configured,[raw('first'),raw('second')])
    new(db,'est@example.com','estimator')
    c=create_app(configured,db).test_client()
    h=headers(login(c,'est@example.com')['access_token'])
    loc=dict(latitude=-33.85,longitude=151.04,address='Operator point',state='NSW',evidence='Actual plan')
    with db.transaction() as s:
        a,b=[x.id for x in s.scalars(select(Tender).order_by(Tender.id))]
    def apply(i,**extra):
        return c.patch(f'/api/tenders/{i}/location',headers=h,json=dict(loc,**extra))
    assert apply(a).status_code==200
    assert apply(b).status_code==200
    complete(db,configured)
    assert not calls
    assert apply(a,route_via_ors='false').status_code==400
    assert apply(a,route_via_ors=True).status_code==200
    complete(db,configured)
    assert len(calls)==2
    with db.transaction() as s:
        assert s.get(Tender,a).distance_from_cbd_km==23.99
        assert s.get(Tender,a).location_source=='manual'
        assert s.get(Tender,b).distance_from_cbd_km is None
