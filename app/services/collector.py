"""Normalize, apply the collection policy, enrich and atomically ingest tenders."""
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
from math import isfinite
import logging
import time
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.adapters.registry import adapter_for
from app.errors import BusyError, FetchError, LeaseLost, NotFound, safe_error
from app.models import (
    SourceState, FetchRun, now, Tender, NTTender, NTTenderRevision,
    MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED,
)
from app.normalization import prepare, iso, digest
from app.services.filters import business_rejection_reason, location_rejection_reason, electrical_match
from app.services import geo_cache, lifecycle, post_fetch, vendorpanel
from types import SimpleNamespace
from app.services.location import LocationResolver, verified_site_fields
from app.services.gemini_location import GeminiLocationService
from app.services.ors_routes import ORSRoutesService
from app.models_v2 import Opportunity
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
    'suburb', 'postcode', 'location_source', 'cbd_name',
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
        location_details=None, suburb=None, postcode=None,
        location_source=None, location_input_hash=None,
        cbd_name=None, route_input_hash=None, route_to_cbd_input_hash=None,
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
        # A legacy cache entry may contain a straight-line CBD estimate.
        # Never expose that value as a driving route. Office bounds stay intact.
        match = dict(match)
        for field in ('distance_from_cbd_km', 'driving_duration_minutes',
                      'distance_source', 'route_calculated_at', 'route_input_hash',
                      'distance_to_cbd_km', 'driving_duration_to_cbd_minutes',
                      'route_to_cbd_input_hash', 'route_to_cbd_calculated_at',
                      'distance_type', 'cbd_name'):
            match.pop(field, None)
        site = verified_site_fields(match) if verified else None
        if not verified and match.get('state') and match.get('location_source') in ('source','government'):
            data['location_source'] = match['location_source']
        if site:
            for field in ('suburb', 'postcode', 'location_source', 'location_input_hash'):
                data[field] = site[field]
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


_SITE_EDITS = frozenset({'location', 'state', 'country', 'latitude', 'longitude',
                         'suburb', 'postcode'})


def _saved_sites(db, cfg, source, keys):
    """Read existing evidence in batches. Close the transaction before HTTP.

    Use shared opportunity identities for NT when mirroring is enabled.
    No operator-supplied fields, notes or coordinates are sent to Gemini.
    """
    saved, protected = {}, set()
    if db is None or not keys:
        return saved, protected
    shared = source.id != 'nt_tenders' or cfg.nt_workflow
    model = Tender if shared else NTTender
    ids = list(keys)
    size = min(400, cfg.batch_size)
    with db.transaction() as session:
        for start in range(0, len(ids), size):
            stmt = select(model.identity_key, model.location_details, model.location_verified,
                          model.suburb, model.postcode, model.location_source, model.location_input_hash)
            if shared:
                stmt = stmt.add_columns(Opportunity.overrides).outerjoin(
                    Opportunity, Opportunity.tender_id == model.id)
            stmt = stmt.where(model.source_id == source.id, model.identity_key.in_(ids[start:start+size]))
            for row in session.execute(stmt):
                key = row.identity_key
                details = row.location_details or {}
                if not isinstance(details, dict):
                    continue
                if shared and _SITE_EDITS.intersection(row.overrides or {}):
                    protected.add(key)
                manual = details.get('manual') or row.location_source == 'manual'
                if manual:
                    protected.add(key)
                original_key = details.get('feed_input_key') or details.get('input_key')
                if manual or (row.location_verified and original_key == keys[key]):
                    saved[key] = dict(details, suburb=row.suburb, postcode=row.postcode,
                                      location_source='manual' if manual else row.location_source,
                                      location_input_hash=row.location_input_hash)
    return saved, protected


def _cache_read(db, keys, warnings):
    """An unavailable optional cache must not discard a complete provider feed."""
    try:
        return geo_cache.load(db, keys)
    except SQLAlchemyError as exc:
        log.warning('Location cache unavailable (%s)', type(exc).__name__)
        message = 'Location cache unavailable. Continuing within the lookup budget.'
        if message not in warnings:
            warnings.append(message)
        return {}


def _route_origin(db):
    """Use the same operator-configured CBD references as the opportunity API."""
    from app.services.opportunities import CBD, settings
    if db is None:
        return CBD
    with db.transaction() as session:
        return settings(session).value.get('cbd', {})


def _site_key(source, cfg, record):
    # Invalidate old straight-line entries and distinguish different input and
    # model versions. Never include API credentials in cache keys.
    return digest(['worksite-v5', geo_cache.key_for(source, cfg, record),
                   record.get('country'), record.get('organisation'),
                   cfg.gemini_model if cfg.gemini_location_ready else None])


def _add_route_inputs(data, routes):
    """Prepare verified endpoints without paying for routes at collection time.

    This step computes local endpoint fingerprints only. The worker uses
    them to reuse stored measurements when both endpoints still match.
    """
    if routes is None or not data['location_verified'] or data.get('state') not in routes.cbd_refs:
        return False
    key = routes.route_key(data)
    if not key:
        return False
    data['route_input_hash'] = key
    data['route_to_cbd_input_hash'] = routes.route_key(data, to_cbd=True)
    data['cbd_name'] = routes.cbd_refs[data['state']]['name'].strip()
    return True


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
    from app.adapters import web_portals
    if adapter is None and web_portals.reader(source.id):
        result = web_portals.collect(client, cfg, capture)
    else:
        result = client.collect(cfg, capture=capture, validators=validators) if validators and adapter is None else client.collect(cfg, capture=capture)
    if result.not_modified:
        return {}, {'not_modified': True, 'pages': result.pages, 'warnings': result.warnings,
                    'new': 0, 'updated': 0, 'unchanged': 0}
    records, duplicates = prepare(result, source)
    unique_received = len(records)
    marketplace = vendorpanel.enabled(cfg, source.id)
    if marketplace:
        if records and not any(r['categories'] for r in records.values()):
            raise FetchError('VendorPanel feed missing all marketplace categories')
        records, marketplace_stats = vendorpanel.select_open(records, now())
    elif cfg.electrical_ingest and source.id not in (
        'nt_tenders',
        'qld_tenders'
    ):
        # Do not geocode, cache, record sample text or write unrelated notices.
        records = {k: r for k, r in records.items()
                   if electrical_match(r, cfg)}
    if source.id == 'nt_tenders' and any(
            r['state'] != 'NT' or r['categories'] != ['Electrical/Mechanical'] for r in records.values()):
        raise FetchError('NT record outside category 4; refusing partial save')
    if (source.id == 'nt_tenders' and not cfg.nt_workflow
            and not (cfg.gemini_location_ready or cfg.ors_ready)):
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
    # Use the same eligibility test for storage and mobile visibility in trade-only mode.
    for key, row in records.items():
        row['electrical_relevant'] = electrical_match(row, cfg if cfg.electrical_ingest else SimpleNamespace(categories=()))
        if business_rejection_reason(row, cfg, at, source_id=source.id) is None:
            candidates[key] = row
    # Prioritize candidates when the lookup budget is limited.
    ordered = sorted(records, key=lambda key: (not records[key]['electrical_relevant'], key not in candidates))
    # Probes and saved-file previews must not incur Gemini or Routes charges.
    deferred = db is not None and cfg.enrich_after_fetch
    enrich = db is not None and cfg.gemini_location_ready
    can_geo = bool(cfg.base_address or cfg.base_latitude is not None or cfg.electrical_ingest
                   or enrich or cfg.ors_ready)
    geo_cfg = replace(cfg, radius_km=0, gemini_location_enabled=enrich)
    keys = {k: _site_key(source, geo_cfg, records[k]) for k in ordered} if can_geo else {}
    saved, protected = _saved_sites(db, cfg, source, keys)
    cached = _cache_read(db, keys.values(), result.warnings)
    cache_hits = reused = route_candidates = 0
    geo_failed = False
    with ExitStack() as stack:
        resolver = gemini = routes = None
        if cfg.ors_ready and db is not None:
            try:
                routes = stack.enter_context(ORSRoutesService(cfg, cbd_refs=_route_origin(db)))
            except (SQLAlchemyError, ValueError, TypeError) as exc:
                log.warning('CBD settings unavailable (%s)', type(exc).__name__)
                result.warnings.append('CBD references unavailable. Route preparation deferred.')
        if not deferred and enrich and cfg.geo_checks_per_run and deadline - time.monotonic() > 5:
            answers = {}
            gemini = stack.enter_context(GeminiLocationService(geo_cfg, cache=answers))
            # Only prepare AI cache lookups for records that can actually be
            # examined in this run. No remote calls occur while reading the cache.
            pending = [k for k in ordered if k not in protected and keys[k] not in cached]
            answer_keys = {gemini.cache_key(records[k]) for k in pending[:cfg.geo_checks_per_run]}
            answer_keys.discard(None)
            if answer_keys:
                answers.update(_cache_read(db, answer_keys, result.warnings))

        for key in ordered:
            record = records[key]
            business_reason = business_rejection_reason(record, cfg, now(), source_id=source.id)
            input_key = keys.get(key)
            previous = saved.get(key)
            match = cached.get(input_key)
            if key in protected:
                # Manual site edits remain in Opportunity.overrides. Do not copy
                # private changes into source records or the shared lookup cache.
                match = previous or match or {'verified': False, 'reason': 'manual_location_pending'}
            elif deferred and previous:
                # Saved evidence for identical source inputs outranks stale negatives.
                match = previous
                reused += 1
            elif match is not None and (not deferred or match.get('verified')):
                cache_hits += 1
            elif (not deferred and can_geo and not geo_failed and checks < cfg.geo_checks_per_run
                  and deadline - time.monotonic() > 5):
                try:
                    if resolver is None:
                        remaining = max(1, int(deadline - time.monotonic()))
                        options = dict(gemini=gemini, deadline=deadline) if gemini else {}
                        resolver = stack.enter_context(LocationResolver(
                            replace(geo_cfg, fetch_budget=remaining), **options))
                        if cfg.base_address or cfg.base_latitude is not None:
                            resolver.base_coordinates()
                    checks += 1
                    match = resolver.resolve(record)
                    if not isinstance(match, dict) or type(match.get('verified')) is not bool:
                        raise FetchError('Invalid location resolver response')
                    # Retry transient failures and unprocessed items. Never let
                    # exhausted Gemini quota turn into a cached negative decision.
                    if match.get('retry_location'):
                        if not match.get('state'):
                            match = None
                    elif match.get('verified') or gemini is None:
                        cache_updates[input_key] = match
                    else:
                        ai_key = gemini.cache_key(record)
                        if (match.get('reason') in {'locality_ambiguous', 'multiple_or_conflicting_sites',
                                                   'outside_australia', 'named_place_ambiguous'}
                                or not ai_key or ai_key in answers or ai_key in gemini.cache_updates):
                            cache_updates[input_key] = match
                        else:
                            match = None
                except Exception as exc:
                    log.warning('Location enrichment paused (%s)', type(exc).__name__)
                    geo_failed = True
                    match = None
            if deferred and match and not match.get('verified') and key not in protected:
                match = None
            if match is None and previous:
                match = previous
                reused += 1
            if match is None and can_geo:
                match = {'verified': False, 'reason': 'location_enrichment_pending'}
            if match is not None and input_key and not match.get('manual'):
                match = dict(match, input_key=input_key)
            if match and match.get('verified'):
                verified += 1
            reason = business_reason or _geographic_reason(record, cfg, match or {})
            data = _with_location(record, match, reason)
            if _add_route_inputs(data, routes):
                route_candidates += 1
            if business_reason and business_reason not in DEFINITE_GEO_REJECTIONS:
                data['match_status'] = MATCH_UNCLASSIFIED
            if data['route_input_hash'] or data['match_status'] == MATCH_UNCLASSIFIED:
                data['content_hash'] = digest({k:v for k,v in data.items() if k not in {'content_hash','raw_payload'}})
            retained[key] = data
            if reason:
                rejections[reason] += 1
                examples = samples.setdefault(reason, [])
                if len(examples) < 3:
                    examples.append({'title': record['title'], 'reference_no': record['reference_no'], 'reason': reason})
        if gemini:
            cache_updates.update(gemini.cache_updates)
    try:
        geo_cache.save(db, cache_updates)
    except SQLAlchemyError as exc:
        log.warning('Location cache update skipped (%s)', type(exc).__name__)
        result.warnings.append('Location cache update failed. Tender processing continued.')
    confirmed = {k:r for k,r in retained.items() if r['match_status'] == MATCH_CONFIRMED}
    counts = Counter(r['match_status'] for r in retained.values())
    summary = summarize(result, records, duplicates, confirmed)
    summary.update(enrichment_mode='after_fetch' if deferred else 'inline',
        ors_calls=0, business_candidates=len(candidates), location_checks=checks,
        location_verified=verified, location_cache_hits=cache_hits,
        location_reused=reused, manual_sites_protected=len(protected),
        gemini_calls=gemini.calls if gemini else 0,
        gemini_cache_hits=gemini.cache_hits if gemini else 0,
        gemini_failures=gemini.failures if gemini else 0,
        gemini_verified=sum(r.get('location_source') == 'gemini' and r['location_verified']
                            for r in retained.values()),
        driving_route_candidates=route_candidates,
        rejection_reasons=dict(rejections), rejection_samples=samples,
        selected_location_verified=sum(x['location_verified'] for x in confirmed.values()),
        radius_km=radius or None, retained_candidates=len(retained), discarded=0,
        classification_counts={key: counts[key] for key in (MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED)},
        not_modified=False, _validators={'url': result.validator_url, 'etag': result.etag, 'last_modified': result.last_modified})
    if marketplace:
        rejected = unique_received - len(records)
        summary.update(marketplace_stats, unique=unique_received, discarded=rejected,
                       skipped_non_electrical=0, selected=len(retained), filtered_out=rejected,
                       storage_table=Tender.__tablename__)
    elif cfg.electrical_ingest:
        rejected = unique_received - len(records)
        summary.update(unique=unique_received, discarded=rejected, skipped_non_electrical=rejected,
                       selected=len(retained), filtered_out=rejected,
                       storage_table=(NTTender if source.id == 'nt_tenders' else Tender).__tablename__)
    if adapter is None and source.id in ('wa_tenders','tenderlink_tamworth'):
        summary['portal_revision'] = 'vps_daily_1'
        summary['portal_missing_dates'] = sum(not item.get('published_at') for item in retained.values())
        if source.id == 'wa_tenders' and web_portals.reader(source.id)=='portal_browser':
            summary['portal_detail_pending'] = sum(
                not (r.get('raw_payload') or {}).get('detail') for r in result.records)
    if gemini and gemini.failures:
        summary['warnings'].append('Gemini lookup failed for one or more notices. Unresolved sites can be retried.')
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
    with post_fetch.stage(db,cfg):
        return _collect(db,cfg,source_id,scheduled,adapter)


def _collect(db,cfg,source_id,scheduled=False,adapter=None):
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
        # Always read the complete public marketplace feed on eligible runs.
        if adapter is None and not vendorpanel.enabled(cfg, source_id):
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
                from app.adapters.web_portals import reader
                summary['collection_method'] = (reader(source_id) if adapter is None else None) or source.format
                if summary.get('portal_revision'):
                    summary['portal_scheduled'] = bool(scheduled)
                    log.info('VPS portal %s scheduled=%s received=%s electrical=%s missing_dates=%s detail_pending=%s',
                        source_id,scheduled,summary.get('received'),summary.get('retained_candidates'),
                        summary['portal_missing_dates'],summary.get('portal_detail_pending'))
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
