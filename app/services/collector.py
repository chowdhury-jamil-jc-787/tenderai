"""Normalize, apply the collection policy, enrich and atomically ingest tenders."""
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from math import isfinite
import logging
import time
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.adapters.registry import adapter_for
from app.errors import BusyError, FetchError, LeaseLost, NotFound, safe_error
from app.models import (
    SourceState, FetchRun, now, Tender, NTTender, NTTenderRevision,
    MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED,
)
from app.normalization import prepare, iso, digest
from app.services.filters import business_rejection_reason, location_rejection_reason, electrical_match
from app.services import geo_cache, lifecycle
from types import SimpleNamespace
from app.services.location import LocationResolver
from app.services.ingest import persist

log=logging.getLogger(__name__)


def sync_sources(db,cfg):
    for source_id in cfg.sources:
        try:
            with db.transaction() as s:
                if s.get(SourceState,source_id) is None:
                    s.add(SourceState(id=source_id))
        except IntegrityError:
            with db.transaction() as s:
                if s.get(SourceState,source_id) is None:
                    raise
    return len(cfg.sources)


def source_for(cfg,source_id):
    source=cfg.sources.get(source_id)
    if source is None:
        raise NotFound('Unknown source ID')
    if source.format=='deferred':
        raise FetchError('Source deferred: no verified structured endpoint')
    return source


def claim(db,cfg,source,scheduled=False, respect_interval=False):
    """Lock source only while claiming; never hold database locks during a network call."""
    with db.transaction() as s:
        row=s.scalar(select(SourceState).where(SourceState.id==source.id).with_for_update())
        if row is None:
            raise FetchError('Source not initialized; run python -m app.cli init')
        t=now()
        if row.active_run_id is not None:
            if row.lease_until and row.lease_until>t:
                raise BusyError(f'Source already collecting in run {row.active_run_id}')
            stale=s.get(FetchRun,row.active_run_id)
            if stale and stale.status=='running':
                stale.status,stale.error,stale.finished_at='failed','Worker lease expired; collection interrupted',t
            row.active_run_id=row.lease_until=None
        if scheduled and cfg.daily_collection:
            start = lifecycle.daily_start(t)
            if t < start or (row.last_success_at and row.last_success_at >= start):
                return None
        earliest = row.next_fetch_at
        if row.last_attempt_at is not None:
            earliest = max(earliest, row.last_attempt_at+timedelta(seconds=source.interval_seconds))
        if (scheduled or respect_interval) and earliest>t:
            if scheduled:
                return None
            raise BusyError('Collection is not due; respect source interval and retry backoff')
        run=FetchRun(source_id=source.id,status='running',started_at=t)
        s.add(run)
        s.flush()
        row.active_run_id=run.id
        row.lease_until=t+timedelta(seconds=cfg.lease_seconds)
        row.last_attempt_at=t
        return run.id


# Keep diagnostics bounded. Full business candidates are stored in Tender,
# not in the FetchRun JSON. Non-business candidates are not persisted.
DEFINITE_GEO_REJECTIONS = frozenset({
    'outside_radius', 'state_not_allowed', 'country_not_allowed',
})
SAMPLE_FIELDS = (
    'title', 'external_id', 'reference_no', 'organisation', 'country',
    'state', 'location', 'published_at', 'closing_at', 'closing_date',
    'tender_url', 'categories', 'status', 'closing_precision', 'latitude',
    'longitude', 'distance_km', 'distance_min_km', 'distance_max_km',
    'location_verified', 'location_precision', 'match_status', 'match_reason',
)
DATE_FIELDS = {'published_at', 'closing_at', 'closing_date'}


def _sample(record):
    return {
        key: iso(record[key]) if key in DATE_FIELDS else record[key]
        for key in SAMPLE_FIELDS if key in record
    }


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError('Collection budget exceeded during location filtering')
    return remaining


def _distance(value):
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and isfinite(value) and value >= 0
    )


def _geographic_reason(record, cfg, match):
    """Separate definitive geography exclusions from uncertain locations."""
    # A reliable, explicit non-matching state is a rejection, even when
    # the resolver cannot supply NSW coordinates.
    state = str(record.get('state') or '').strip().upper()
    if cfg.states and state and state not in cfg.states:
        return 'state_not_allowed'

    reason = location_rejection_reason(record, cfg, location_match=match)
    if reason == 'location_unverified':
        return (match or {}).get('reason') or reason

    # The legacy filter checks representative distance. Override its
    # outside_radius decision with conservative bounds before classifying.
    if reason and reason != 'outside_radius':
        return reason

    radius = getattr(cfg, 'radius_km', 0.0)
    if radius > 0:
        low = match.get('distance_min_km')
        distance = match.get('distance_km')
        high = match.get('distance_max_km')
        if not all(_distance(x) for x in (low, distance, high)):
            return 'distance_unknown'
        if not low <= distance <= high:
            return 'distance_bounds_invalid'
        if low > radius:
            return 'outside_radius'
        if high > radius:
            return 'radius_boundary_unverified'
    return None


def _classification(reason):
    if reason is None:
        return MATCH_CONFIRMED
    if reason in DEFINITE_GEO_REJECTIONS:
        return MATCH_REJECTED
    # Unknown, ambiguous, partial and boundary-overlapping locations
    # require review. Never promote them to confirmed automatically.
    return MATCH_NEEDS_REVIEW


def _with_location(record, match, reason):
    """Persist classification and any available evidence, including uncertainty."""
    data = dict(record)
    classification = _classification(reason)
    data.update(
        latitude=None, longitude=None, distance_km=None,
        distance_min_km=None, distance_max_km=None,
        location_verified=False, location_precision=None,
        location_details=None,
        match_status=classification, match_reason=reason,
    )
    if match is not None:
        sites = match.get('sites') or []
        point = sites[0] if len(sites) == 1 else {}
        # Preserve native fields when an unresolved match returns nulls.
        # Do not invent a state, address, or distance for unknown sites.
        for key in ('country', 'state', 'location'):
            value = match.get(key)
            if isinstance(value, str) and value.strip():
                data[key] = value[:{'country': 80, 'state': 12, 'location': 512}[key]]
        bounds = [match.get(k) for k in (
            'distance_min_km', 'distance_km', 'distance_max_km',
        )]
        valid_bounds = (all(_distance(x) for x in bounds)
                        and bounds[0] <= bounds[1] <= bounds[2])
        verified = match.get('verified') is True and (valid_bounds or match.get('verified_point') is True)
        # If the resolver supplied valid representative coordinates or
        # distance bounds, retain them even for a review candidate.
        lat, lon = point.get('latitude'), point.get('longitude')
        def coordinate(value, limit):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and isfinite(value) and -limit <= value <= limit)
        if not (coordinate(lat, 90) and coordinate(lon, 180)):
            lat = lon = None
        if verified and lat is not None:
            from app.services.opportunities import CBD
            from app.services.location import haversine_km
            ref = CBD.get(data.get('state'))
            if ref:
                match = dict(match, cbd_name=ref['name'], distance_from_cbd_km=round(
                    haversine_km(ref['latitude'], ref['longitude'], lat, lon), 2))
        data.update(
            latitude=lat, longitude=lon,
            distance_km=bounds[1] if valid_bounds else None,
            distance_min_km=bounds[0] if valid_bounds else None,
            distance_max_km=bounds[2] if valid_bounds else None,
            location_verified=verified,
            location_precision=('multiple' if len(sites) > 1 else point.get('precision')),
            location_details=match,
        )
    # The hash includes the new match_status and match_reason as well as
    # geographical fields. A classification transition updates the same row.
    data['content_hash'] = digest({
        key: value for key, value in data.items()
        if key not in {'content_hash', 'raw_payload'}
    })
    return data


def summarize(result, records, duplicates, filtered):
    fields = ('external_id', 'reference_no', 'organisation', 'state',
              'published_at', 'closing_at', 'closing_date', 'tender_url',
              'categories', 'description')
    counts = {key: sum(bool(x.get(key)) for x in records.values()) for key in fields}
    unparsed = sum(x['closing_precision'] == 'unparsed' for x in records.values())
    warnings = list(result.warnings)
    if unparsed:
        warnings.append(f'{unparsed} closing dates could not be parsed; inspect raw data.')
    return {'received': len(result.records), 'unique': len(records),
            'duplicates_in_response': duplicates, 'pages': result.pages,
            'selected': len(filtered), 'filtered_out': len(records) - len(filtered),
            'field_coverage': counts, 'coverage_verified': result.coverage_verified,
            'warnings': warnings}


def pipeline(cfg, source, capture=None, adapter=None, db=None, validators=None):
    """Persist all valid records even when project-site enrichment is unavailable.

    The feed must be complete/valid before writing. Geocoding is optional,
    bounded and cached, and missing evidence is explicitly marked.
    """
    deadline = time.monotonic() + cfg.fetch_budget
    client = adapter or adapter_for(source)
    if db is not None and source.format == 'wa_html' and adapter is None:
        from app.adapters.wa_html import saved_details
        client.load_details = lambda ids: saved_details(db, ids)
    result = client.collect(cfg, capture=capture, validators=validators) if validators and adapter is None else client.collect(cfg, capture=capture)
    if result.not_modified:
        return {}, {'not_modified': True, 'pages': result.pages, 'warnings': result.warnings,
                    'new': 0, 'updated': 0, 'unchanged': 0}
    records, duplicates = prepare(result, source)
    unique_received = len(records)
    if cfg.electrical_ingest and source.id not in (
        'nt_tenders',
        'qld_tenders'
    ):
        # Do not geocode, cache, record sample text or write unrelated notices.
        records = {k: r for k, r in records.items()
                   if electrical_match(r, SimpleNamespace(categories=()))}
    if source.id == 'nt_tenders' and any(
            r['state'] != 'NT' or r['categories'] != ['Electrical/Mechanical'] for r in records.values()):
        raise FetchError('NT record outside category 4; refusing partial save')
    if source.id == 'nt_tenders' and not cfg.nt_workflow:
        retained = {}
        for key, record in records.items():
            record['electrical_relevant'] = True
            retained[key] = _with_location(record, None, 'manual_distance_pending')
        summary = summarize(result, records, duplicates, retained)
        summary.update(storage_table='ti_v1_nt_tenders', retained_candidates=len(retained),
            business_candidates=len(retained), location_checks=0, location_verified=0,
            location_cache_hits=0, radius_km=None, discarded=0, selected_location_verified=0,
            classification_counts={MATCH_CONFIRMED:0,MATCH_NEEDS_REVIEW:len(retained),MATCH_REJECTED:0,MATCH_UNCLASSIFIED:0},
            rejection_reasons={}, rejection_samples={}, not_modified=False,
            _validators={'url':result.validator_url,'etag':result.etag,'last_modified':result.last_modified})
        return retained, summary
    at = now()
    retained, candidates, rejections, samples = {}, {}, Counter(), {}
    cache_updates = {}
    checks = verified = 0
    radius = cfg.radius_km
    # Electrical relevance is independent of the office's preferred categories.
    for key, row in records.items():
        row['electrical_relevant'] = electrical_match(row, SimpleNamespace(categories=()))
        if business_rejection_reason(row, cfg, at) is None:
            candidates[key] = row
    # Prioritize candidates when the lookup budget is limited.
    ordered = sorted(records, key=lambda key: (not records[key]['electrical_relevant'], key not in candidates))
    can_geo = bool(cfg.base_address or cfg.base_latitude is not None or cfg.electrical_ingest)
    keys = {key: geo_cache.key_for(source, cfg, records[key]) for key in ordered} if can_geo else {}
    cached = geo_cache.load(db, keys.values())
    resolver = None
    geo_failed = False
    try:
        for key in ordered:
            record = records[key]
            business_reason = business_rejection_reason(record, cfg, now())
            match = cached.get(keys.get(key))
            if match is None and can_geo and not geo_failed and checks < cfg.geo_checks_per_run and deadline-time.monotonic() > 5:
                try:
                    if resolver is None:
                        resolver = LocationResolver(replace(cfg, radius_km=0, fetch_budget=max(1, int(deadline-time.monotonic()))))
                        resolver.__enter__()
                        if cfg.base_address or cfg.base_latitude is not None:
                            resolver.base_coordinates()
                    checks += 1
                    match = resolver.resolve(record)
                    if not isinstance(match, dict) or type(match.get('verified')) is not bool:
                        raise FetchError('Invalid location resolver response')
                    cache_updates[keys[key]] = match
                except Exception as exc:
                    # Store feed regardless of transient geocoder failures;
                    # don't cache transport errors as permanent negatives.
                    log.warning('Location enrichment paused: %s', safe_error(exc))
                    geo_failed = True
                    match = None
            if match is None and can_geo:
                match = {'verified': False, 'reason': 'location_enrichment_pending'}
            if match is not None and key in keys:
                match = dict(match, input_key=keys[key])
            if match and match.get('verified'):
                verified += 1
            reason = business_reason or _geographic_reason(record, cfg, match or {})
            data = _with_location(record, match, reason)
            if business_reason and business_reason not in DEFINITE_GEO_REJECTIONS:
                data['match_status'] = MATCH_UNCLASSIFIED
                data['content_hash'] = digest({k:v for k,v in data.items() if k not in {'content_hash','raw_payload'}})
            retained[key] = data
            if reason:
                rejections[reason] += 1
                examples = samples.setdefault(reason, [])
                if len(examples) < 3:
                    examples.append({'title': record['title'], 'reference_no': record['reference_no'], 'reason': reason})
    finally:
        if resolver is not None:
            resolver.__exit__(None, None, None)
    geo_cache.save(db, cache_updates)
    confirmed = {k:r for k,r in retained.items() if r['match_status'] == MATCH_CONFIRMED}
    counts = Counter(r['match_status'] for r in retained.values())
    summary = summarize(result, records, duplicates, confirmed)
    summary.update(business_candidates=len(candidates), location_checks=checks,
        location_verified=verified, location_cache_hits=len(cached),
        rejection_reasons=dict(rejections), rejection_samples=samples,
        selected_location_verified=sum(x['location_verified'] for x in confirmed.values()),
        radius_km=radius or None, retained_candidates=len(retained), discarded=0,
        classification_counts={key: counts[key] for key in (MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED)},
        not_modified=False, _validators={'url': result.validator_url, 'etag': result.etag, 'last_modified': result.last_modified})
    if cfg.electrical_ingest:
        rejected = unique_received - len(records)
        summary.update(unique=unique_received, discarded=rejected, skipped_non_electrical=rejected,
                       selected=len(retained), filtered_out=rejected,
                       storage_table=(NTTender if source.id == 'nt_tenders' else Tender).__tablename__)
    if geo_failed:
        summary['warnings'].append('Location service unavailable; feed saved and unresolved locations will be retried.')
    return retained, summary


def probe(cfg, source_id, capture=None, adapter=None):
    source = source_for(cfg, source_id)
    rows, summary = pipeline(cfg, source, capture=capture, adapter=adapter)
    summary.pop('_validators', None)
    summary['source_id'] = source_id
    # Preserve the meaning of the original sample: confirmed matches only.
    def sample_for(status):
        return [_sample(row) for row in rows.values()
                if row['match_status'] == status][:5]
    summary['sample'] = sample_for(MATCH_CONFIRMED)
    summary['review_sample'] = sample_for(MATCH_NEEDS_REVIEW)
    summary['rejected_sample'] = sample_for(MATCH_REJECTED)
    return summary


def fenced(s,source_id,run_id):
    row=s.scalar(select(SourceState).where(SourceState.id==source_id).with_for_update())
    if row is None or row.active_run_id!=run_id:
        raise LeaseLost('Run lease replaced; stale result discarded')
    return row


def collect(db,cfg,source_id,scheduled=False,adapter=None):
    source=source_for(cfg,source_id)
    if source.id == 'vendorpanel':
        source=replace(source,interval_seconds=max(source.interval_seconds,cfg.vendorpanel_min_interval))
    if not source.enabled:
        raise FetchError('Source is disabled in .env')
    if source_id == 'nt_tenders':
        from sqlalchemy import inspect
        inspector = inspect(db.engine)
        if not all(inspector.has_table(m.__tablename__) for m in (NTTender, NTTenderRevision)):
            raise FetchError('NT storage not initialized; run python create_nt_tables.py')
    run_id=claim(db,cfg,source,scheduled, respect_interval=adapter is None)
    if run_id is None:
        return None
    log.info('Run %d source=%s fetching',run_id,source_id)
    try:
        validators = None
        if adapter is None:
            with db.transaction() as s:
                state = s.get(SourceState, source_id)
                # Periodically force a full feed to enrich pending sites and
                # detect changes even when a provider's validators are stale.
                if (state.feed_url == adapter_for(source).start_url() and state.last_full_fetch_at
                        and state.last_full_fetch_at > now()-timedelta(minutes=15)):
                    validators = {k:v for k,v in {'If-None-Match':state.feed_etag,
                        'If-Modified-Since':state.feed_last_modified}.items() if v}
        records,summary=pipeline(cfg,source,adapter=adapter,db=db,validators=validators)
        # Lock only this source while applying all writes and finalizing its run.
        with db.transaction() as s:
            row=fenced(s,source_id,run_id)
            if row.lease_until is None or row.lease_until<=now():
                raise LeaseLost('Run lease expired before commit')
            at=now()
            meta = summary.pop('_validators', {})
            if not summary.get('not_modified'):
                summary.update(persist(s,cfg,source_id,run_id,records,at))
                if source_id == 'nt_tenders' and cfg.nt_workflow:
                    # Same normalized identity, independent PKs. Combined reads exclude mirrors.
                    summary['workflow_rows'] = persist(s, cfg, source_id, run_id, records, at, target=Tender)
                if summary.get('expired_skipped'):
                    summary['retained_candidates'] = len(records) - summary['expired_skipped']
                    if cfg.electrical_ingest:
                        summary['selected'] = summary['retained_candidates']
                        summary['filtered_out'] += summary['expired_skipped']
                row.last_success_run_id=run_id
                row.last_full_fetch_at=at
                row.feed_url=meta.get('url')
                row.feed_etag=(meta.get('etag') or '')[:512] or None
                row.feed_last_modified=(meta.get('last_modified') or '')[:128] or None
                row.last_count=len(records) - summary.get('expired_skipped', 0)
            else:
                # A 304 is not an empty feed. Keep latest full-run membership.
                previous = s.get(FetchRun,row.last_success_run_id) if row.last_success_run_id else None
                summary['selected'] = (previous.result or {}).get('selected',0) if previous else 0
                summary['retained_candidates'] = row.last_count
                summary['unique'] = row.last_count
            row.consecutive_failures=0
            run=s.get(FetchRun,run_id)
            run.status,run.finished_at,run.result='succeeded',now(),summary
            row.last_success_at=at
            row.last_error=None
            row.active_run_id=row.lease_until=None
            row.next_fetch_at=max(now(), run.started_at+timedelta(seconds=source.interval_seconds))
        log.info('Run %d committed: new=%d updated=%d unchanged=%d',run_id,summary['new'],summary['updated'],summary['unchanged'])
        return {'id':run_id,'source_id':source_id,'status':'succeeded','result':summary,'error':None}
    except Exception as exc:
        message=safe_error(exc)
        log.error('Run %d failed: %s',run_id,message)
        try:
            with db.transaction() as s:
                row=fenced(s,source_id,run_id)
                run=s.get(FetchRun,run_id)
                run.status,run.error,run.finished_at='failed',message,now()
                row.last_error=message
                row.active_run_id=row.lease_until=None
                row.consecutive_failures += 1
                delay=max(cfg.retry_seconds * min(2 ** min(row.consecutive_failures-1, 6), 64),
                          source.interval_seconds, getattr(exc,'retry_after',None) or 0)
                # Bound values to datetime's representable range; extremely long provider waits require operator review.
                row.next_fetch_at=now()+timedelta(seconds=min(delay,365*86400))
        except LeaseLost:
            log.warning('Run %d lost ownership; not updating newer state',run_id)
        except Exception as write_error:
            log.error('Run %d failure could not be persisted: %s; lease will expire',run_id,safe_error(write_error))
        return {'id':run_id,'source_id':source_id,'status':'failed','result':None,'error':message}


def due_sources(db,cfg):
    ids=[x.id for x in cfg.sources.values() if x.enabled and x.format!='deferred']
    if not ids:
        return []
    at=now()
    criteria = []
    if cfg.daily_collection:
        start = lifecycle.daily_start(at)
        if at < start:
            return []
        criteria.append(SourceState.last_success_at.is_(None) | (SourceState.last_success_at < start))
    with db.transaction() as s:
        return list(s.scalars(select(SourceState.id).where(*criteria, SourceState.id.in_(ids),SourceState.next_fetch_at<=at,
               (SourceState.active_run_id.is_(None)) | (SourceState.lease_until<=at)).order_by(SourceState.next_fetch_at,SourceState.id)))
