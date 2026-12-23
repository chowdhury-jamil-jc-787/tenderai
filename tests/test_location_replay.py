"""Regression checks for post-fetch locality and route replay."""
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from app.models import Tender,now
from app.services import route_worker,area_routes
from app.services.location import LocationResolver
from app.services.opportunities import CBD
from app.services.reviewed_places import reviewed_site,DEFENCE
from test_site_refresh import live,collect,complete,road
from test_two_way_routes import page
from test_v2 import raw


@pytest.mark.parametrize('buyer,title,locality',[
 ('Alpine Resorts Victoria','Mt Buller Lighting Experience','Mount Buller VIC'),
 (DEFENCE,'Rockdale Training Depot Building Refurbishment, NSW','Rockdale NSW'),
 (DEFENCE,'RAAF Base Richmond Refurbishment Works, NSW','Richmond NSW'),
 (DEFENCE,'Fishermans Bend Building Refurbishment, VIC','Port Melbourne VIC')])
def test_replay_matching_locality(live,db,monkeypatch,buyer,title,locality):
    cfg=replace(live,enrich_after_fetch=True)
    calls=road(monkeypatch)
    state=locality.split()[-1]
    notice=dict(raw('repeat',state=state,location=locality),organisation=buyer,title=title)
    collect(db,cfg,[notice])
    complete(db,cfg)
    original=page(db,cfg)
    assert original['location']==locality and original['route_is_locality_estimate']
    assert original['distance_from_cbd_km']==23.99 and original['distance_to_cbd_km']==23.99
    collect(db,cfg,[notice])
    assert page(db,cfg)['distance_from_cbd_km']==23.99
    complete(db,cfg)
    assert len(calls)==2
    with LocationResolver(cfg) as resolver:
        for change in [dict(organisation='Other buyer'),dict(state='QLD'),dict(location='Different town '+state),
                       dict(location='12 Example Street, '+locality),dict(description='Multiple sites across Australia')]:
            assert not (reviewed_site(resolver,dict(notice,**change)) or {}).get('verified')


def test_area_survives_replay_until_input_changes(live,db,monkeypatch):
    cfg=replace(live,enrich_after_fetch=True)
    calls=road(monkeypatch)
    ref='GWEOS/RFT/107645/1'
    record=dict(raw(ref,state=None),reference_no=ref,organisation='Department of Defence - CASG',
                title='Hazardous Area Electrical Support Services Contract')
    for _ in range(3):
        collect(db,cfg,[record])
        if _:
            v=page(db,cfg)
            assert v['state']=='SA' and len(v['planning_routes'])==2
            assert v['distance_from_cbd_km'] is None
        complete(db,cfg)
        assert len(page(db,cfg)['planning_routes'])==2
    assert len(calls)==2
    with db.transaction() as s:
        t=s.scalar(select(Tender))
        for at,refs in [(now()+timedelta(days=2),CBD),(now(),dict(CBD,SA=dict(CBD['SA'],name='Changed')))]:
            view=page(db,cfg)
            area_routes.display(t,view,cfg,refs,at,False)
            assert not view['planning_routes']
    collect(db,cfg,[dict(record,title='Different electrical work',description='A new scope')])
    assert not page(db,cfg)['planning_routes']


def test_changed_address_invalidates_review(live,db,monkeypatch):
    cfg=replace(live,enrich_after_fetch=True)
    road(monkeypatch)
    notice=dict(raw('changed',state='VIC',location='Mount Buller VIC'),organisation='Alpine Resorts Victoria',
                title='Mt Buller Lighting Experience')
    collect(db,cfg,[notice])
    complete(db,cfg)
    assert page(db,cfg)['distance_from_cbd_km']==23.99
    collect(db,cfg,[dict(notice,location='Melbourne VIC')])
    result=page(db,cfg)
    assert result['distance_from_cbd_km'] is None and result['distance_to_cbd_km'] is None
