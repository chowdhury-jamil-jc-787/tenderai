"""Offline tests for the two-list VendorPanel policy."""
from dataclasses import replace
from sqlalchemy import select, func
from app.main import create_app
from app.models import Tender
from app.services import collector, queries, route_worker, vendorpanel
from app.services.paged_tender_queries import mobile_page
from test_v2 import Feed, raw

ELECTRONIC = 'Electronic Components & Supplies'
ENGINEERING = 'Engineer, Research, Tech services'
OTHER = 'ELEC, Lighting, Equip & Services'


def policy(cfg):
    return replace(cfg, vendorpanel_marketplace=True, electrical_only=True,
                   electrical_ingest=True, categories=(OTHER,), keywords=('switchboard',),
                   statuses=('open',), include_unknown=False, states=tuple(sorted(queries.STATES)),
                   geo_checks_per_run=0, enrich_after_fetch=True)


def notice(key, *categories, **extra):
    row = raw(key, 'Landscape design', state=None)
    row.update(categories=list(categories), reference_no=key, **extra)
    return row


def collect(db, cfg, rows, sid='vendorpanel'):
    job = collector.collect(db, cfg, sid, adapter=Feed(rows))
    assert job['status'] == 'succeeded', job
    return job['result']


def test_both_lists_open_unique_and_no_keyword_gate(db, cfg):
    cfg = policy(cfg)
    a = notice('VP1', ENGINEERING)
    rows = [a, a, notice('VP2', ELECTRONIC), notice('VP3', OTHER, ENGINEERING, ELECTRONIC),
            notice('VP4', OTHER, title='Electrical switchboard'),
            notice('VP5', 'Engineer', 'Research', 'Tech services', title=ELECTRONIC),
            notice('VP6', ENGINEERING, status='closed'),
            notice('VP7', ENGINEERING, closing_at='2001-01-01T00:00:00Z'),
            notice('VP8', 'Other ' + ENGINEERING), notice('VP9')]
    r = collect(db, cfg, rows)
    assert r['new'] == r['selected'] == r['business_candidates'] == 3
    assert r['marketplace_counts'] == {ELECTRONIC: 2, ENGINEERING: 2}
    assert r['skipped_non_electrical'] == 0 and r['duplicates_in_response'] == 1
    assert r['outside_marketplace'] == 4 and r['marketplace_not_open'] == 2
    assert collect(db, cfg, rows)['new'] == 0
    with db.transaction() as s:
        assert s.scalar(select(func.count(Tender.id))) == 3
        civil = s.scalar(select(Tender).where(Tender.external_id == 'VP1'))
        assert not civil.electrical_relevant and route_worker._eligible(s, civil, cfg)
        assert civil.match_reason not in ('not_electrical', 'keyword_not_matched')
    assert queries.list_tenders(db, cfg, {})['count'] == 3
    assert queries.list_tenders(db, cfg, {'state': 'WA'})['count'] == 0


def test_upgrade_archives_unlisted_without_deleting_favourites(db, cfg):
    old = notice('VPOLD', OTHER, title='Electrical switchboard')
    collect(db, cfg, [old])
    cfg = policy(cfg)
    collect(db, cfg, [old, notice('VPNEW', ENGINEERING)])
    with db.transaction() as s:
        old = s.scalar(select(Tender).where(Tender.external_id == 'VPOLD'))
        assert old and not route_worker._eligible(s, old, cfg)
        old_id = old.id
    c = create_app(cfg, db).test_client()
    headers = {'Authorization': 'Bearer ' + cfg.read_key}
    body = dict(tab='opening', source_id='vendorpanel')
    r = c.post('/api/tenders/all', json=body, headers=headers).get_json()
    assert [i['reference_no'] for i in r['results']] == ['VPNEW']
    assert r['open_source_counts']['vendorpanel'] == r['total'] == 1
    assert c.get('/api/tenders/all', query_string=body, headers=headers).get_json()['count'] == 1
    stats = next(i for i in queries.list_sources(db, cfg) if i['id'] == 'vendorpanel')
    assert stats['last_vendorpanel_policy'] == stats['vendorpanel_policy'] == vendorpanel.POLICY
    assert stats['last_outside_marketplace'] == 1 and stats['last_non_electrical'] == 0
    keys = [f'vendorpanel:id:{old_id}']
    assert mobile_page(db, cfg, dict(body, favorite_keys=keys, summary_only=True))['open_source_counts']['vendorpanel'] == 1
    assert mobile_page(db, cfg, dict(body, favorite_keys=keys, tab='favorite'))['count'] == 1


def test_other_sources_keep_electrical_filter(db, cfg):
    cfg = policy(cfg)
    rows = [notice('X1', ENGINEERING), notice('X2', OTHER, title='Electrical switchboard')]
    result = collect(db, cfg, rows, 'austender')
    assert result['new'] == result['skipped_non_electrical'] == 1
    assert 'vendorpanel_policy' not in result
    assert mobile_page(db, cfg, {'tab':'opening'})['results'][0]['reference_no'] == 'X2'


def test_bad_feed_preserves_success(db, cfg):
    cfg = policy(cfg)
    collect(db, cfg, [notice('VP1', ENGINEERING)])
    bad = collector.collect(db, cfg, 'vendorpanel', adapter=Feed([notice('VP2')]))
    assert bad['status'] == 'failed'
    assert mobile_page(db, cfg, {})['total'] == 1
