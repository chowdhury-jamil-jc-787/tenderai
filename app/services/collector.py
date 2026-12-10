"""Shared collection: persist eligible business candidates with a match classification."""
from collections import Counter
from contextlib import nullcontext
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
    SourceState, FetchRun, now,
    MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED,
)
from app.normalization import prepare, iso, digest
from app.services.filters import business_rejection_reason, location_rejection_reason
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


def claim(db,cfg,source,scheduled=False):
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
        if scheduled and row.next_fetch_at>t:
            return None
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
        verified = bool(match.get('verified') is True and valid_bounds
                        and classification != MATCH_NEEDS_REVIEW)
        # If the resolver supplied valid representative coordinates or
        # distance bounds, retain them even for a review candidate.
        lat, lon = point.get('latitude'), point.get('longitude')
        def coordinate(value, limit):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and isfinite(value) and -limit <= value <= limit)
        if not (coordinate(lat, 90) and coordinate(lon, 180)):
            lat = lon = None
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


def pipeline(cfg, source, capture=None, adapter=None):
    """Return all retained business candidates and the collection summary."""
    # Feed retrieval and geocoding share one total time budget.
    deadline = time.monotonic() + cfg.fetch_budget
    result = (adapter or adapter_for(source)).collect(cfg, capture=capture)
    records, duplicates = prepare(result, source)
    _remaining(deadline)
    at = now()
    candidates, retained = {}, {}
    rejections = Counter()
    samples = {}
    radius = getattr(cfg, 'radius_km', 0.0)
    location_checks = 0
    location_verified = 0

    def reject(record, reason, match=None):
        # Backward-compatible diagnostic counts: these represent all
        # non-confirmed records, including saved needs-review candidates.
        rejections[reason] += 1
        examples = samples.setdefault(reason, [])
        if len(examples) < 3:
            example = {
                'reference_no': record.get('reference_no'),
                'title': record['title'],
                'state': record.get('state'),
                'location': record.get('location'),
                'reason': reason,
            }
            if match:
                for key in ('state', 'location', 'distance_km',
                            'distance_min_km', 'distance_max_km'):
                    if match.get(key) is not None or key.startswith('distance_'):
                        example[key] = match.get(key)
                example['resolver_reason'] = match.get('reason')
            examples.append(example)

    # Cheap business filters first. No storage or location lookup for
    # unrelated, closed or otherwise ineligible business candidates.
    for key, record in records.items():
        reason = business_rejection_reason(record, cfg, at)
        if reason:
            reject(record, reason)
        else:
            candidates[key] = record

    log.info('Source %s: %d/%d records passed business filters',
             source.id, len(candidates), len(records))

    # One resolver/cache per run. A network/service exception aborts the
    # run rather than downgrading every existing match to needs_review.
    use_geo = radius > 0 and bool(candidates)
    context = (LocationResolver(replace(cfg, fetch_budget=_remaining(deadline)))
               if use_geo else nullcontext(None))
    with context as resolver:
        if resolver is not None:
            resolver.base_coordinates()
        for key, record in candidates.items():
            _remaining(deadline)
            match = None
            if resolver is not None:
                match = resolver.resolve(record)
                if not isinstance(match, dict) or type(match.get('verified')) is not bool:
                    raise FetchError('Invalid location resolver response')
                location_checks += 1
                location_verified += int(match['verified'])
            reason = _geographic_reason(record, cfg, match)
            # Retain all business-eligible records, not merely matches.
            retained[key] = _with_location(record, match, reason)

    # A collection can cross a closing deadline. Check every class before
    # finalizing the summary, not just confirmed tenders.
    finished = now()
    for key, record in list(retained.items()):
        reason = business_rejection_reason(records[key], cfg, finished)
        if reason:
            reject(record, reason)
            del retained[key]
        elif record['match_reason']:
            reject(record, record['match_reason'], record['location_details'])
    _remaining(deadline)

    confirmed = {key: row for key, row in retained.items()
                 if row['match_status'] == MATCH_CONFIRMED}
    counts = Counter(row['match_status'] for row in retained.values())
    summary = summarize(result, records, duplicates, confirmed)
    summary.update(
        business_candidates=len(candidates),
        location_checks=location_checks,
        location_verified=location_verified,
        rejection_reasons=dict(sorted(rejections.items())),
        rejection_samples=dict(sorted(samples.items())),
        selected_location_verified=sum(x['location_verified'] for x in confirmed.values()),
        radius_km=radius or None,
        retained_candidates=len(retained),
        discarded=len(records)-len(retained),
        classification_counts={
            MATCH_CONFIRMED: counts[MATCH_CONFIRMED],
            MATCH_NEEDS_REVIEW: counts[MATCH_NEEDS_REVIEW],
            MATCH_REJECTED: counts[MATCH_REJECTED],
        },
    )
    if use_geo and not confirmed:
        summary['warnings'].append(
            'No confirmed matches. Review retained candidates and rejection_samples; '
            'zero matches does not prove there are no suitable tenders.'
        )
    log.info('Source %s: confirmed=%d needs_review=%d rejected_electrical=%d discarded=%d',
             source.id, counts[MATCH_CONFIRMED], counts[MATCH_NEEDS_REVIEW],
             counts[MATCH_REJECTED], summary['discarded'])
    return retained, summary


def probe(cfg, source_id, capture=None, adapter=None):
    source = source_for(cfg, source_id)
    rows, summary = pipeline(cfg, source, capture=capture, adapter=adapter)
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
    if not source.enabled:
        raise FetchError('Source is disabled in .env')
    run_id=claim(db,cfg,source,scheduled)
    if run_id is None:
        return None
    log.info('Run %d source=%s fetching',run_id,source_id)
    try:
        records,summary=pipeline(cfg,source,adapter=adapter)
        # Lock only this source while applying all writes and finalizing its run.
        with db.transaction() as s:
            row=fenced(s,source_id,run_id)
            if row.lease_until is None or row.lease_until<=now():
                raise LeaseLost('Run lease expired before commit')
            at=now()
            summary.update(persist(s,cfg,source_id,run_id,records,at))
            run=s.get(FetchRun,run_id)
            run.status,run.finished_at,run.result='succeeded',now(),summary
            row.last_success_at=at
            row.last_success_run_id=run_id
            # Preserve last_count as the confirmed count. All retained rows
            # are included in the persistence counters.
            row.last_count=summary['selected']
            row.last_error=None
            row.active_run_id=row.lease_until=None
            row.next_fetch_at=now()+timedelta(seconds=source.interval_seconds)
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
                delay=max(cfg.retry_seconds,getattr(exc,'retry_after',None) or 0)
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
    with db.transaction() as s:
        return list(s.scalars(select(SourceState.id).where(SourceState.id.in_(ids),SourceState.next_fetch_at<=at,
               (SourceState.active_run_id.is_(None)) | (SourceState.lease_until<=at)).order_by(SourceState.next_fetch_at,SourceState.id)))
