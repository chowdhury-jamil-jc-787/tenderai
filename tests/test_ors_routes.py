"""Offline checks for OpenRouteService quotas, caching and safe failure modes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
import time

import httpx
import pytest

from app.db import Database
from app.models_v2 import AppSetting
from app.openapi_schema import _combined_example
from app.services import ors_routes as ors
from app.services.opportunity_image import render_png

SITE = dict(state='NSW', country='AU', latitude=-33.85, longitude=151.12,
            location_verified=True, location_precision='address')


@pytest.fixture
def clock(monkeypatch):
    seconds = [time.time()]
    monkeypatch.setattr(ors, 'time', SimpleNamespace(time=lambda: seconds[0], monotonic=lambda: seconds[0]))
    return seconds


@pytest.fixture
def enabled(cfg):
    return replace(cfg, ors_enabled=True, ors_api_key='example-private-routing-key', ors_cache_seconds=0)


def ok(_request):
    return httpx.Response(200, json={'routes': [{'summary': {'distance': 18200.5, 'duration': 985.2}}]})


def service(db, config, handler=ok):
    return ors.ORSRoutesService(config, db=db, transport=httpx.MockTransport(handler))


def test_shared_windows_and_expiry(db, enabled, clock):
    cfg = replace(enabled, ors_max_calls_per_minute=1, ors_max_calls_per_day=2)
    start = clock[0]
    other = Database(cfg)
    try:
        # A new worker, even after a restart, must see earlier attempts.
        for offset, worker, allowed in [(0, db, True), (3, other, False), (61, other, True),
                                        (125, db, False), (86401, other, True)]:
            with service(worker, cfg) as client:
                clock[0] = start + offset
                assert (client.compute(SITE) is not None) is allowed
                assert client.calls == int(allowed)
                assert bool(client.limited) is not allowed
        with db.transaction() as session:
            usage = session.get(AppSetting, ors._QUOTA).value
            assert set(usage) == {'ms', 'until'} and len(usage['ms']) == 2
            assert cfg.ors_api_key not in str(usage) and cfg.ors_api_key not in repr(cfg)
    finally:
        other.engine.dispose()


def test_concurrent_reservations_cannot_overspend(db, enabled):
    cfg = replace(enabled, ors_max_calls_per_minute=2)

    def fetch(_index):
        with service(db, cfg) as client:
            return client.compute(SITE) is not None

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(fetch, range(8))) == 2


def test_provider_cooldown_is_shared(db, enabled, clock, caplog):
    def busy(_request):
        return httpx.Response(429, headers={'Retry-After': '120'}, text=enabled.ors_api_key)

    with service(db, enabled, busy) as client:
        assert client.compute_many([SITE, dict(SITE, longitude=151.19)]) == [None, None]
        assert client.calls == 1 and len(client.limited) == 2
    assert enabled.ors_api_key not in caplog.text
    clock[0] += 90
    with service(db, enabled) as client:
        assert client.compute(SITE) is None and client.calls == 0
    clock[0] += 31
    with service(db, enabled) as client:
        assert client.compute(SITE) is not None


def test_cache_uses_both_endpoints_and_expires(db, enabled, clock):
    cfg = replace(enabled, ors_cache_seconds=120)
    with service(db, cfg) as client:
        first, duplicate = client.compute_many([SITE, SITE])
        assert first == duplicate and first is not duplicate and client.calls == 1
        assert first['distance_from_cbd_km'] == pytest.approx(18.2005)
        assert first['driving_duration_minutes'] == 16.42
        first['distance_from_cbd_km'] = 1
    with service(db, cfg) as client:
        assert client.compute(SITE) == duplicate and client.cache_hits == 1
        assert client.compute(dict(SITE, longitude=151.16))
        assert client.compute(SITE, overrides={'cbd_latitude': -33.82, 'cbd_longitude': 151.11})
        assert client.calls == 2
    clock[0] += 121
    with service(db, cfg) as client:
        assert client.compute(SITE) and client.calls == 1


@pytest.mark.parametrize('changes', [
    dict(ors_api_key=''), dict(ors_api_key='YOUR_ORS_API_KEY'), dict(ors_enabled=False),
    dict(ors_max_calls_per_run=0), dict(ors_max_calls_per_minute=0), dict(ors_max_calls_per_day=0),
])
def test_disabled_never_calls_provider(db, enabled, changes):
    with service(db, replace(enabled, **changes)) as client:
        assert client.compute(SITE) is None and client.calls == 0


def test_missing_usage_store_and_stale_coordinates(db, enabled):
    with service(None, enabled) as client:
        assert client.compute(SITE) is None and client.calls == 0
    with service(db, enabled) as client:
        for changes in [dict(location_verified=False), dict(location_precision='multiple'),
                        dict(location_details={'state': 'VIC'}), dict(country='NZ'),
                        dict(overrides={'location': 'Another street'}), dict(latitude=float('nan')),
                        dict(overrides={'distance_from_cbd_km': 0})]:
            assert client.compute(dict(SITE, **changes)) is None
        assert client.calls == 0


@pytest.mark.parametrize('summary', [
    {}, {'distance': -1, 'duration': 1}, {'distance': 2, 'duration': None},
    {'distance': 0, 'duration': True}, {'distance': 77, 'duration': '120s'},
])
def test_bad_results_never_become_distances(db, enabled, summary):
    def bad(_request):
        return httpx.Response(200, json={'routes': [{'summary': summary}]})
    with service(db, enabled, bad) as client:
        assert client.compute(SITE) is None and client.failures == 1


def test_shared_png_reports_provider_and_distance(monkeypatch):
    from PIL import Image, ImageDraw
    original = ImageDraw.ImageDraw.text
    drawn = []

    def record_text(self, xy, text, *args, **kwargs):
        drawn.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', record_text)
    item = _combined_example('available')
    assert item['route_attribution'] == ors.ATTRIBUTION
    with Image.open(render_png(item)) as image:
        assert image.width == 1080 and image.format == 'PNG'
        image.verify()
    text = ' '.join(drawn)
    for part in ('12.345 km', '15.5 min', 'openrouteservice.org', 'OpenStreetMap', 'Darwin CBD'):
        assert part in text
