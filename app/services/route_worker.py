"""Bounded catch-up of existing opportunities, independent of feed scheduling.

Only the main collection worker runs this pass. Source IDs, feed membership,
last-seen times, release dates, raw notices, user fields and favourites stay intact.
Network requests run between database transactions. A DB lease coordinates workers.
"""
from collections import Counter
from dataclasses import replace
from datetime import timezone
import logging
import time
from uuid import uuid4

from sqlalchemy import select, func
from app.errors import FetchError
from app.models import Tender, NTTender, SourceState, now
from app.models_v2 import AppSetting, Opportunity
from app.normalization import digest, iso
from app.services import collector, geo_cache, ingest, post_fetch
from app.services.location import LocationResolver
from app.services import area_routes
from app.services.gemini_location import GeminiLocationService
from app.services.ors_routes import ORSRoutesService, stored_route, renewal_age

log = logging.getLogger(__name__)
KEY = 'worksite_maintenance_v1'
MODELS = (NTTender, Tender)
PROTECTED = collector._SITE_EDITS | {'distance_from_cbd_km','cbd_name','cbd_latitude','cbd_longitude'}
FIELDS = set(ingest.GEO_FIELDS) | {'match_status','match_reason'}


def _lock(s):
    return s.scalar(select(AppSetting).where(AppSetting.key == KEY).with_for_update())


def _claim(db, cfg, refs):
    stamp = int(time.time())
    with db.transaction() as s:
        if s.get_bind().dialect.name == 'sqlite':
            s.connection().exec_driver_sql('BEGIN IMMEDIATE')
        row = _lock(s)
        if row is None:
            row = AppSetting(key=KEY,value={})
            s.add(row)
        state = dict(row.value)
        if state.get('until',0)>stamp:
            return None
        # Start once at the beginning after the two-direction upgrade.
        if state.get('route_format') != 2:
            state = {}
        if state.get('resume_after',0)>stamp:
            return None
        state.pop('resume_after',None)
        if not state.get('active'):
            # A new successful source run, import, filter or CBD edit triggers
            # another pass even when the daily collection gate is closed.
            runs = sorted((sid, run) for sid,run in s.execute(
                select(SourceState.id,SourceState.last_success_run_id)))
            edits = s.get(AppSetting,'confirmed_route_change')
            version = digest(["area-estimates-v3-replay", edits.value if edits else None, cfg.enrich_after_fetch, runs, refs, cfg.states,cfg.radius_km,cfg.include_unknown,
                              cfg.country,cfg.statuses,cfg.electrical_only,cfg.gemini_model,
                              cfg.gemini_location_ready,cfg.ors_ready,cfg.ors_cache_seconds,cfg.base_latitude,cfg.base_longitude])
            if state.get('version') == version and state.get('next',0)>stamp:
                return None
            state = dict(route_format=2, version=version, started_at=iso(now()), active=True, table=0,
                         cursor=0, totals={}, limits=[s.scalar(select(func.max(m.id))) or 0 for m in MODELS])
        state.update(token=uuid4().hex,until=stamp+max(180,cfg.lease_seconds))
        row.value = state
        return state


def _finish(db, state, totals, retry):
    with db.transaction() as s:
        row = _lock(s)
        if not row or row.value.get('token')!=state['token']:
            return
        accumulated = Counter(state['totals'])
        accumulated.update(totals)
        state.update(totals=dict(accumulated),token=None,until=0,
                     active=state['table']<len(MODELS), retry=retry or state.get('retry',False))
        if not state['active']:
            state.pop('road_misses', None)
            stamp = int(time.time())
            next_pass = stamp + (3600 if state['retry'] else 86400)
            if state.get('next_route_check'):
                next_pass = min(next_pass, max(stamp+60, state['next_route_check']))
            state.update(finished_at=iso(now()), next=next_pass)
            log.info('Worksite refresh completed: %s',dict(accumulated))
        row.value=dict(state)


def _eligible(s, row, cfg):
    # Both NT storage copies use the same effective opportunity and deadline.
    if row.source_id == 'manual':
        return False
    from app.services import vendorpanel
    if vendorpanel.enabled(cfg, row.source_id):
        if not vendorpanel.matches(row.categories):
            return False
    elif (cfg.electrical_ingest and row.source_id not in ('qld_tenders','nt_tenders')
            and not row.electrical_relevant):
        return False
    shared_id = row.id
    if isinstance(row, NTTender):
        shared_id = s.scalar(select(Tender.id).where(Tender.source_id=='nt_tenders',
                                                     Tender.identity_key==row.identity_key))
    op = s.get(Opportunity, shared_id) if shared_id is not None else None
    if op and op.workflow not in ('opening','favourite'):
        return False
    status = ((op.overrides or {}) if op else {}).get('status',row.status)
    deadline = (op.expiry_override if op else None) or row.expires_at or row.closing_at
    return status == 'open' and (deadline is None or deadline > now())


def _guard(s, row, lock=False):
    evidence = row.location_details or {}
    opted_in = (isinstance(row,Tender) and row.source_id!='nt_tenders' and row.location_verified
                and row.location_precision=='manual' and row.location_source=='manual'
                and evidence.get('manual') and evidence.get('route_via_ors') is True)
    if (row.source_id=='manual' or row.distance_source=='manual'
            or ((row.location_source=='manual' or evidence.get('manual')) and not opted_in)):
        return True
    shared_id = row.id
    if isinstance(row, NTTender):
        peer = s.scalar(select(Tender).where(Tender.source_id=='nt_tenders',
                                             Tender.identity_key==row.identity_key))
        if peer is None:
            return False
        if (peer.location_source=='manual' or peer.distance_source=='manual'
                or (peer.location_details or {}).get('manual')):
            return True
        shared_id = peer.id
    stmt = select(Opportunity.overrides).where(Opportunity.tender_id==shared_id)
    return bool(PROTECTED.intersection(s.scalar(stmt.with_for_update() if lock else stmt) or {}))


def _token(row):
    return (row.identity_key,row.content_hash,row.updated_at,row.last_seen_run_id,
            row.state,row.latitude,row.longitude,row.route_input_hash,row.route_calculated_at,
            row.route_to_cbd_input_hash,row.route_to_cbd_calculated_at)


def _commit(db, row, data, state):
    with db.transaction() as s:
        lease = _lock(s)
        if not lease or lease.value.get('token')!=state['token'] or lease.value['until']<=time.time():
            return False
        current = s.get(type(row),row.id,with_for_update=True)
        if current is None or _token(current)!=_token(row) or _guard(s,current,True):
            return False
        fields=FIELDS
        if current.location_source=='manual':
            # Explicit routing permission only allows road metrics and their input keys.
            fields=set(ingest._ROUTE_RESULTS+ingest._RETURN_RESULTS+ingest._ROUTE_INPUTS)
        changed = {k for k in fields if data.get(k)!=getattr(current,k)}
        if changed:
            before = ingest.snapshot(current)
            for key in changed:
                setattr(current,key,data.get(key))
            if current.location_source!='manual':
                current.content_hash = ingest.source_hash(data)
            current.updated_at = now()
            ingest.record_revision(s,current,before,kind='site_refresh')
        return True


def _process(db,cfg,row,resolver,gemini,routes,deadline,state,totals):
    data = {c.name:getattr(row,c.name) for c in row.__table__.columns}
    source = cfg.sources.get(row.source_id)
    retry = False
    if not row.location_verified and source and cfg.geo_checks_per_run:
        key = collector._site_key(source,cfg,data)
        cached = geo_cache.load(db,[key]).get(key)
        if cached and cached.get('verified') and not cached.get('manual'):
            hit = cached
        else:
            # Only public notice fields can enter the resolver. A previous
            # negative lookup does not block improved deterministic rules.
            public = {k:data.get(k) for k in ('source_id','state','country','title','description',
                                               'organisation','location','reference_no')}
            ai_key = gemini.cache_key(public) if cfg.gemini_location_ready else None
            if ai_key:
                gemini._cache.update(geo_cache.load(db,[ai_key]))
            failures = gemini.failures
            hit = resolver.resolve(public)
            retry = bool(hit.get('retry_location') or gemini.failures>failures)
            if ai_key and ai_key in gemini.cache_updates:
                geo_cache.save(db,{ai_key:gemini.cache_updates[ai_key]})
        if hit and not hit.get('manual'):
            hit = dict(hit,input_key=key)
            if hit.get('verified') and not (cached or {}).get('verified'):
                geo_cache.save(db,{key:hit})
            if hit.get('verified') or not retry or hit.get('state'):
                data = collector._with_location(data,hit,None)
    if cfg.geo_checks_per_run and cfg.ors_ready:
        fix = area_routes.repair(data,resolver)
        if fix:
            data = collector._with_location(data,fix,None)
            totals['repaired_centroids']+=1
    area_routes.reviewed_state(data)
    ingest._reclassify(data,cfg,now())
    if data.get('location_verified'):
        totals['verified']+=1
        if data.get('location_source')=='geonames':
            totals['reviewed_localities']+=1
    if data.get('state'):
        totals['with_state']+=1
    if cfg.ors_ready:
        for inbound, fingerprint, results, counted, missing in (
            (False, 'route_input_hash', ingest._ROUTE_RESULTS, 'routed', 'unavailable'),
            (True, 'route_to_cbd_input_hash', ingest._RETURN_RESULTS, 'routed_to_cbd', 'unavailable_to_cbd'),
        ):
            route = stored_route(data,cfg,routes.cbd_refs,now(),to_cbd=inbound)
            key = routes.route_key(data,to_cbd=inbound)
            stamp_field = 'route_to_cbd_calculated_at' if inbound else 'route_calculated_at'
            renew = route and (now()-route[stamp_field]).total_seconds() >= renewal_age(cfg)
            if key and (not route or renew) and cfg.ors_cache_seconds:
                # Avoid re-requesting identical unavailable journeys for
                # mirror rows or shared worksites across slices of this pass.
                misses = state.setdefault('road_misses', {})
                if key in misses:
                    totals['ors_duplicate_misses'] += 1
                else:
                    route = routes.compute(data,deadline=deadline,to_cbd=inbound) or route
                    if routes.last_miss in (2009, 2010) and len(misses) < 256:
                        misses[key] = routes.last_miss
                if not route:
                    totals[missing]+=1
                    retry |= bool(routes.limited or routes.failures or routes.skipped)
            if route:
                data.update(route)
                if cfg.enrich_after_fetch:
                    # A manual collection can occur between daily runs. Do not
                    # postpone refresh until a full day after that collection.
                    calculated = route['route_to_cbd_calculated_at' if inbound else 'route_calculated_at']
                    due = int(calculated.replace(tzinfo=timezone.utc).timestamp()) + renewal_age(cfg) + 1
                    state['next_route_check'] = min(state.get('next_route_check', due), due)
                totals[counted]+=1
            else:
                data.update(dict.fromkeys(results))
            data[fingerprint] = key
        data['cbd_name'] = routes.cbd_refs[data['state']]['name'].strip() if data['route_input_hash'] else None
        if (cfg.geo_checks_per_run and cfg.enrich_after_fetch
                and data.get('distance_from_cbd_km') is None and data.get('location_source')!='manual'):
            retry |= area_routes.calculate(data,row.location_details or {},cfg,routes,deadline,totals,state)
    # Source comparisons use the feed as received. The geocoding lookup may
    # use an enriched state or locality, which has a different cache key.
    old = row.location_details or {}
    original = old.get('feed_input_key') or old.get('input_key')
    evidence = data.get('location_details') or {}
    if (original and evidence and original != evidence.get('input_key')
            and row.location_source != 'manual' and not old.get('manual')):
        data['location_details'] = dict(evidence, feed_input_key=original)
    if not _commit(db,row,data,state):
        totals['changed_during_refresh']+=1
        retry = True
    return retry


def tick(db,cfg):
    with post_fetch.stage(db,cfg,refresh=True) as acquired:
        if acquired:
            return _tick(db,cfg)
    return None


def _lookup_failure(exc):
    # Never print URLs, query parameters, site text or exception messages.
    for prefix, label in (
        ('Fetch budget exceeded', 'budget'), ('HTTP 429:', 'rate_limit'),
        ('HTTP network error', 'network'), ('HTTP ', 'http'),
        ('National gazetteer', 'gazetteer'), ('NSW ', 'nsw'),
        ('Government location API', 'response'), ('Base address', 'base'),
    ):
        if str(exc).startswith(prefix):
            return 'lookup_' + label
    return 'lookup_other'


def _tick(db,cfg):
    """Process a short slice and checkpoint. Never run in a web request or init."""
    refs=collector._route_origin(db)
    state=_claim(db,cfg,refs)
    if not state:
        return None
    totals=Counter()
    retry=False
    seconds=min(25,cfg.fetch_budget)
    deadline=time.monotonic()+seconds
    limit=min(8,cfg.geo_checks_per_run or 8,cfg.batch_size)
    local=replace(cfg,fetch_budget=seconds,radius_km=0,
                  gemini_location_enabled=bool(cfg.gemini_location_ready and cfg.geo_checks_per_run))
    try:
        with GeminiLocationService(local) as ai, LocationResolver(local,gemini=ai,deadline=deadline) as resolver, \
                ORSRoutesService(cfg,cbd_refs=refs,db=db) as routes:
            while (state['table']<len(MODELS) and totals['examined']<limit
                   and time.monotonic()<deadline-2):
                model=MODELS[state['table']]
                with db.transaction() as s:
                    row=s.scalar(select(model).where(model.id>state['cursor'],
                                 model.id<=state['limits'][state['table']]).order_by(model.id).limit(1))
                    if row is None:
                        state.update(table=state['table']+1,cursor=0)
                        continue
                    protected=_guard(s,row)
                    eligible=not cfg.enrich_after_fetch or _eligible(s,row,cfg)
                totals['examined']+=1
                if protected:
                    totals['protected']+=1
                elif not eligible:
                    totals['ineligible']+=1
                else:
                    try:
                        row_totals = Counter()
                        again = _process(db,cfg,row,resolver,ai,routes,deadline,state,row_totals)
                        # A slice or rate window can end between the two directions.
                        # Keep the first measurement. Resume this row once without
                        # double-counting it or blocking other sites indefinitely.
                        marker = [state['table'],row.id]
                        if routes.limited and state.get('deferred') != marker:
                            state['deferred'] = marker
                            if routes.calls < cfg.ors_max_calls_per_run:
                                state['resume_after'] = int(time.time()) + 60
                            totals['examined'] -= 1
                            totals['deferred'] += 1
                            break
                        totals.update(row_totals)
                        retry |= again
                    except Exception as exc:
                        # Keep advancing on isolated provider/data errors.
                        totals['errors']+=1
                        retry=True
                        kind = type(exc).__name__
                        if isinstance(exc, FetchError):
                            kind = _lookup_failure(exc)
                            totals[kind] += 1
                        log.warning('Worksite refresh deferred for %s %d (%s)',row.source_id,row.id,kind)
                state.pop('deferred',None)
                state['cursor']=row.id
                if (ai.calls and ai.calls>=cfg.gemini_max_calls_per_run) or (
                        routes.calls and routes.calls>=cfg.ors_max_calls_per_run):
                    break
            totals.update(routes.diagnostics)
            totals.setdefault("ors_wider_attempts", 0)
            totals.setdefault("reviewed_localities", 0)
            totals.setdefault("area_candidates", 0)
            totals.update(gemini_calls=ai.calls,ors_calls=routes.calls,
                          gemini_cache_hits=ai.cache_hits,ors_cache_hits=routes.cache_hits,
                          gemini_failures=ai.failures,ors_failures=routes.failures)
    finally:
        _finish(db,state,totals,retry)
    return dict(totals)
