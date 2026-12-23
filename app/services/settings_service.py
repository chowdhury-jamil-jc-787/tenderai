"""Database-backed settings. URLs and provider approval remain operator-owned."""
from dataclasses import replace
from datetime import timedelta
from sqlalchemy import select
from app.models import SourceState, now
from app.models_v2 import AppSetting, WorkerState
from app.errors import NotFound
from app.services.queries import boolean, bounded_float, bounded_int, STATES, STATUSES
from app.normalization import iso


def read_settings(db):
    with db.transaction() as s:
        return {r.key: r.value for r in s.scalars(select(AppSetting))}


def minimum_interval(cfg, source):
    return cfg.vendorpanel_min_interval if source.id == 'vendorpanel' else 60


def effective_config(db, cfg):
    stored = read_settings(db)
    overrides = stored.get('collection', {})
    sources = {}
    for key, source in cfg.sources.items():
        values = overrides.get(key, {})
        sources[key] = replace(source,
            enabled=bool(values.get('enabled', source.enabled)) and source.format != 'deferred',
            interval_seconds=max(minimum_interval(cfg, source), values.get('interval_seconds', source.interval_seconds)))
    f = stored.get('filters', {})
    return replace(cfg, sources=sources,
        radius_km=f.get('radius_km', cfg.radius_km),
        electrical_only=f.get('electrical_only', cfg.electrical_only),
        states=tuple(f.get('states', cfg.states)),
        country=f.get('country', cfg.country),
        statuses=tuple(f.get('statuses', cfg.statuses)),
        include_unknown=f.get('include_unknown', cfg.include_unknown))


def filter_defaults(cfg):
    return {'radius_km': cfg.radius_km, 'radius_enabled': cfg.radius_km > 0,
            'electrical_only': cfg.electrical_only, 'states': list(cfg.states),
            'country': cfg.country, 'statuses': list(cfg.statuses),
            'include_unknown': cfg.include_unknown, 'base_address': cfg.base_address,
            'base_latitude': cfg.base_latitude, 'base_longitude': cfg.base_longitude}


def setting_row(s, key):
    row = s.scalar(select(AppSetting).where(AppSetting.key == key).with_for_update())
    if row is None:
        raise ValueError('Settings not initialized; run init')
    return row


def initialize(db):
    with db.transaction() as s:
        for key in ('filters', 'collection'):
            if s.get(AppSetting, key) is None:
                s.add(AppSetting(key=key, value={}))
        if s.get(WorkerState, 'scheduler') is None:
            s.add(WorkerState(id='scheduler', state='not_started'))


def set_filters(s, data, cfg):
    allowed = {'radius_km', 'radius_enabled', 'electrical_only', 'states', 'country', 'statuses', 'include_unknown'}
    if not data or set(data) - allowed:
        raise ValueError('Invalid filter settings fields')
    row = setting_row(s, 'filters')
    values = dict(row.value)
    for key in ('electrical_only', 'include_unknown'):
        if key in data:
            values[key] = boolean(data[key], key)
    # Remember the last nonzero radius so toggling the filter does not
    # silently reset an administrator's chosen distance to 25 km.
    if 'radius_km' in data:
        distance = bounded_float(data['radius_km'], 'radius_km', 0, 20000)
        if distance > 0:
            values['last_enabled_radius_km'] = distance
        elif values.get('radius_km', cfg.radius_km) > 0:
            values['last_enabled_radius_km'] = values.get('radius_km', cfg.radius_km)
        values['radius_km'] = distance
    if 'radius_enabled' in data:
        enabled = boolean(data['radius_enabled'], 'radius_enabled')
        if not enabled:
            previous = values.get('radius_km', cfg.radius_km)
            if previous > 0:
                values['last_enabled_radius_km'] = previous
            values['radius_km'] = 0
        elif values.get('radius_km', cfg.radius_km) <= 0:
            values['radius_km'] = values.get('last_enabled_radius_km', 25)
    if values.get('radius_km', cfg.radius_km) > 0 and not (cfg.base_address or cfg.base_latitude is not None):
        raise ValueError('Configure base coordinates or address in ENV_FILE first')
    for key, permitted in [('states', STATES), ('statuses', STATUSES)]:
        if key in data:
            if not isinstance(data[key], list) or any(not isinstance(x, str) or x not in permitted for x in data[key]):
                raise ValueError(f'Invalid {key} list')
            values[key] = sorted(set(data[key]))
    if 'country' in data:
        if not isinstance(data['country'], str) or len(data['country']) > 80:
            raise ValueError('Invalid country')
        values['country'] = data['country'].strip()
    row.value = values
    return values


def set_source(s, cfg, source_id, data):
    if not data or set(data) - {'enabled', 'interval_seconds'}:
        raise ValueError('Only enabled and interval_seconds may be changed')
    source = cfg.sources.get(source_id)
    if source is None:
        raise NotFound('Unknown source ID')
    row = setting_row(s, 'collection')
    values = dict(row.value)
    item = dict(values.get(source_id, {}))
    if 'enabled' in data:
        item['enabled'] = boolean(data['enabled'], 'enabled')
        if item['enabled'] and source.format == 'deferred':
            raise ValueError('Source has no verified structured endpoint')
    if 'interval_seconds' in data:
        item['interval_seconds'] = bounded_int(data['interval_seconds'], 'interval_seconds', minimum_interval(cfg, source), 86400)
    values[source_id] = item
    row.value = values
    state = s.scalar(select(SourceState).where(SourceState.id == source_id).with_for_update())
    # Never shorten an active lease or provider Retry-After/backoff.
    if state and state.active_run_id is None and not state.last_error:
        interval = max(minimum_interval(cfg, source), item.get('interval_seconds', source.interval_seconds))
        state.next_fetch_at = max(now(), state.last_attempt_at + timedelta(seconds=interval)) if state.last_attempt_at else now()
    return item


def heartbeat(db, state, source_id=None, error=None):
    with db.transaction() as s:
        row = s.get(WorkerState, 'scheduler')
        if row:
            row.heartbeat_at, row.state, row.source_id, row.error = now(), state, source_id, error


def worker_status(db, cfg):
    with db.transaction() as s:
        row = s.get(WorkerState, 'scheduler')
        if row is None or row.state == 'not_started':
            return {'state': 'not_started', 'healthy': False, 'heartbeat_at': None}
        from app.services.route_worker import KEY
        from app.services import post_fetch
        state = s.get(AppSetting, KEY)
        progress = {k:v for k,v in (state.value if state else {}).items()
                    if k in ('active','started_at','finished_at','totals')}
        age = max(0, (now() - row.heartbeat_at).total_seconds())
        threshold = cfg.lease_seconds if row.state == 'collecting' else max(60, cfg.poll_seconds * 3)
        return {'state': row.state, 'healthy': row.state in ('idle', 'collecting') and age < threshold,
                'heartbeat_at': iso(row.heartbeat_at), 'age_seconds': int(age),
                'source_id': row.source_id, 'last_error': row.error, 'site_refresh': progress,
                'enrichment_mode': 'after_fetch' if cfg.enrich_after_fetch else 'inline',
                'processing_phase': post_fetch.current(s) if cfg.enrich_after_fetch else 'inline'}


def cleanup_history(db):
    """Bound maintenance work. Never delete tenders or their revision history."""
    from sqlalchemy import delete
    from app.models import FetchRun, Tender
    from app.models_v2 import LocationCache
    with db.transaction() as s:
        cutoff=now()-timedelta(days=90)
        ids=list(s.scalars(select(FetchRun.id).where(FetchRun.finished_at<cutoff,
            ~select(SourceState.id).where((SourceState.last_success_run_id==FetchRun.id) | (SourceState.active_run_id==FetchRun.id)).exists(),
            ~select(Tender.id).where(Tender.last_seen_run_id==FetchRun.id).exists()).limit(1000)))
        if ids: s.execute(delete(FetchRun).where(FetchRun.id.in_(ids)))
        keys=list(s.scalars(select(LocationCache.key).where(LocationCache.expires_at<now()-timedelta(days=30)).limit(1000)))
        if keys: s.execute(delete(LocationCache).where(LocationCache.key.in_(keys)))
