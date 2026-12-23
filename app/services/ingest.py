"""Persist source evidence, retaining valid worker routes for unchanged endpoints."""
import logging

from sqlalchemy import select

from app.models import (
    MATCH_UNCLASSIFIED, NTTender, NTTenderRevision, WORKSITE_ROUTE_COLUMNS,
    tender_model_for_source,
)
from app.models_v2 import TenderRevision
from app.normalization import digest, iso
from app.services.filters import business_rejection_reason

log = logging.getLogger(__name__)

HISTORY_FIELDS = (
    'title', 'description', 'organisation', 'country', 'state', 'location', 'categories',
    'published_at', 'closing_at', 'closing_date', 'expires_at', 'status', 'tender_url',
    'documents', 'specification_document_count', 'electrical_relevant', 'latitude',
    'longitude', 'distance_km', 'distance_min_km', 'distance_max_km', 'location_verified',
    'location_precision', 'match_status', 'match_reason', 'suburb', 'postcode',
    'location_source', 'cbd_name',
)
# Keep internal fingerprints, private evidence and live road metrics out of revisions.
_DATE_FIELDS = {'published_at', 'closing_at', 'closing_date', 'expires_at'}
GEO_FIELDS = (
    'country', 'state', 'location', 'latitude', 'longitude', 'distance_km',
    'distance_min_km', 'distance_max_km', 'location_verified', 'location_precision',
    'location_details',
) + WORKSITE_ROUTE_COLUMNS
_ROUTE_RESULTS = (
    'distance_from_cbd_km', 'driving_duration_minutes', 'distance_source',
    'route_calculated_at',
)
_RETURN_RESULTS = ('distance_to_cbd_km', 'driving_duration_to_cbd_minutes', 'route_to_cbd_calculated_at')
_RESPONSE_FIELDS = ('distance_type', 'route_attribution', 'cbd_distance_origin')
_ROUTE_INPUTS = ('cbd_name', 'route_input_hash', 'route_to_cbd_input_hash')


def snapshot(row):
    return {key: iso(getattr(row, key)) if key in _DATE_FIELDS else getattr(row, key)
            for key in HISTORY_FIELDS}


def record_revision(s, row, before, kind='source_update', actor_id=None):
    # The location review endpoints also call this function, outside collection.
    # A replacement address cannot inherit the old suburb, route or input hashes.
    if kind in ('manual_location', 'manual_location_cleared'):
        for field in WORKSITE_ROUTE_COLUMNS:
            setattr(row, field, None)
        if kind == 'manual_location':
            row.location_source = 'manual'
    after = snapshot(row)
    changed = {key: {'before': before.get(key), 'after': val}
               for key, val in after.items() if before.get(key) != val}
    if changed:
        revision_model = NTTenderRevision if isinstance(row, NTTender) else TenderRevision
        s.add(revision_model(tender_id=row.id, kind=kind, changes=changed, actor_id=actor_id))


def _evidence(value):
    """Copy JSON so that processing one NT table cannot modify the other's input."""
    if not isinstance(value, dict):
        return {}
    details = dict(value)
    for field in _ROUTE_RESULTS + _RESPONSE_FIELDS + _ROUTE_INPUTS:
        details.pop(field, None)
    return details


def _refresh_office_distance(data, evidence, cfg):
    """Only the existing office-radius filter uses a straight-line measurement."""
    from app.services.location import haversine_km

    base = (cfg.base_latitude, cfg.base_longitude)
    if None in base or base == (evidence.get('base_latitude'), evidence.get('base_longitude')):
        return
    try:
        distance = haversine_km(*base, data['latitude'], data['longitude'])
    except (ValueError, TypeError, OverflowError):
        distance = None
    bounds = dict(distance_km=distance, distance_min_km=distance, distance_max_km=distance)
    data.update(bounds)
    evidence.update(bounds, base_latitude=base[0], base_longitude=base[1])


def _reclassify(data, cfg, now, source_id=None):
    # Local import avoids a cycle with collector.persist.
    from app.services.collector import _classification, _geographic_reason

    business = business_rejection_reason(data, cfg, now, source_id=source_id or data.get('source_id'))
    reason = business or _geographic_reason(data, cfg, data.get('location_details') or {})
    data.update(match_reason=reason,
                match_status=MATCH_UNCLASSIFIED if business else _classification(reason))


def _prepare_site(data, prev, cfg, now, source_id):
    """Merge the collector's source evidence with the currently locked row."""
    incoming = _evidence(data.get('location_details'))
    saved = _evidence(prev.location_details) if prev is not None else {}
    manual = prev is not None and (saved.get('manual') or prev.location_source == 'manual')
    incoming_manual = incoming.get('manual') or data.get('location_source') == 'manual'
    # The worker can enrich an unchanged notice with a state or planning
    # routes before a single worksite has been verified. Preserve that evidence
    # while a new pass is pending. API reads still check origin, key and expiry.
    old_input = saved.get('feed_input_key') or saved.get('input_key')
    pending = (prev is not None and incoming.get('reason') == 'location_enrichment_pending'
               and old_input and old_input == incoming.get('input_key')
               and (prev.location_verified or (cfg.enrich_after_fetch and
                    (saved.get('area_routes') or (prev.state and saved.get('state') == prev.state)))))

    for field in _RESPONSE_FIELDS:
        data.pop(field, None)
    for field in WORKSITE_ROUTE_COLUMNS:
        data.setdefault(field, None)
    data['location_details'] = incoming or None
    # Reuse a newly prepared CBD only if it belongs to the locked manual point.
    same_point = (prev is not None and prev.location_verified and data.get('location_verified')
                  and all(getattr(prev, f) == data.get(f) for f in ('state', 'latitude', 'longitude')))
    route = {field: data[field] for field in _ROUTE_INPUTS}

    if manual or pending or (incoming_manual and prev is not None):
        # Manual evidence from the shared NT workflow must never be copied into
        # the independent source row. Each table retains its own locked site.
        for field in GEO_FIELDS:
            data[field] = getattr(prev, field)
        if manual:
            data['location_source'] = 'manual'
            _refresh_office_distance(data, saved, cfg)
            if incoming_manual and same_point and route['route_input_hash']:
                data.update(route)
        data['location_details'] = saved or None
        _reclassify(data, cfg, now, source_id)
    elif incoming_manual:
        # A manual edit was cleared/deleted after the collector read it. A feed
        # may not recreate that private address, even on a new NT mirror row.
        data.update(dict.fromkeys(GEO_FIELDS))
        data.update(country='Australia', state='NT' if source_id == 'nt_tenders' else None,
                    location_verified=False,
                    location_details={'verified': False, 'reason': 'location_enrichment_pending'})
        _reclassify(data, cfg, now, source_id)

    details = data.get('location_details') or {}
    sites = details.get('sites')
    single = (data.get('location_verified') is True and data.get('location_precision') != 'multiple'
              and data.get('state') and data.get('latitude') is not None
              and data.get('longitude') is not None and details.get('verified') is not False
              and (sites is None or (isinstance(sites, list) and len(sites) == 1)))
    if not single or not data['route_input_hash'] or not data['cbd_name']:
        data.update(dict.fromkeys(_ROUTE_INPUTS))

    # Never import a road result from feed data, a calculated office distance
    # or a live provider response. User edits in Opportunity.overrides are separate.
    data.update(dict.fromkeys(_ROUTE_RESULTS + _RETURN_RESULTS))
    if (single and prev is not None and prev.distance_source != 'manual'
            and data['route_to_cbd_input_hash'] and data['route_to_cbd_input_hash'] == prev.route_to_cbd_input_hash
            and data['cbd_name'] == prev.cbd_name
            and all(getattr(prev, f) == data.get(f) for f in ('state', 'latitude', 'longitude'))):
        for field in _RETURN_RESULTS:
            data[field] = getattr(prev,field)
    if (single and prev is not None and prev.distance_source == 'openrouteservice'
            and data['route_input_hash'] and data['route_input_hash'] == prev.route_input_hash
            and data['cbd_name'] == prev.cbd_name
            and all(getattr(prev, f) == data.get(f) for f in ('state', 'latitude', 'longitude'))):
        for field in _ROUTE_RESULTS:
            data[field] = getattr(prev,field)
    if (single and prev is not None and prev.distance_source == 'manual'
            and all(getattr(prev, f) == data.get(f) for f in ('state', 'latitude', 'longitude'))
            and (not data['route_input_hash'] or data['route_input_hash'] == prev.route_input_hash)):
        for field in _ROUTE_RESULTS + _ROUTE_INPUTS:
            data[field] = getattr(prev, field)


def source_hash(data):
    # Updating a drive time alone must not create a source revision on replay.
    auto = data.get('distance_source') == 'openrouteservice'
    return digest({k: None if k in _RETURN_RESULTS or (auto and k in _ROUTE_RESULTS) else v for k,v in data.items()
                   if k not in {'id','content_hash','raw_payload','source_id','first_seen_at',
                                'last_seen_at','updated_at','last_seen_run_id'}})


def persist(s, cfg, source_id, run_id, records, now, *, target=None):
    from app.services.lifecycle import release_cutoff

    model = target or tender_model_for_source(source_id)
    cutoff = release_cutoff(cfg, source_id, now)
    keys = list(records)
    stats = {'new': 0, 'updated': 0, 'unchanged': 0}
    for offset in range(0, len(keys), cfg.batch_size):
        batch = keys[offset:offset + cfg.batch_size]
        stmt = select(model).where(model.source_id == source_id, model.identity_key.in_(batch))
        existing = {r.identity_key: r for r in s.scalars(stmt.with_for_update())}
        new_rows = []
        for key in batch:
            data = dict(records[key])
            prev = existing.get(key)
            # A rolling feed must not recreate yesterday's expired rows.
            # Existing favourites and saved overrides continue receiving updates.
            deadline = data.get('expires_at') or data.get('closing_at')
            if prev is None and cutoff and deadline and deadline < cutoff:
                stats['expired_skipped'] = stats.get('expired_skipped', 0) + 1
                continue
            # A saved listing may omit detail fields already confirmed by
            # the portal. Never erase those fields on a matching summary.
            if (prev is not None and source_id in ('wa_tenders','sa_tenders','tenderlink_tamworth')
                    and ((data.get('raw_payload') or {}).get('fields') or {}).get('origin')=='authorised_csv'
                    and prev.reference_no==data.get('reference_no') and prev.title==data.get('title')):
                if not data.get('published_at'):
                    data['published_at']=prev.published_at
                for name in ('documents','organisation','categories','description','tender_url'):
                    if not data.get(name):
                        data[name]=getattr(prev,name)
                if data.get('specification_document_count') is None:
                    data['specification_document_count']=prev.specification_document_count
                previous_fields=(prev.raw_payload or {}).get('fields') or {}
                if source_id=='wa_tenders' and isinstance(previous_fields,dict) and previous_fields.get('detail'):
                    data['raw_payload']=dict(data['raw_payload'],fields={**previous_fields,**data['raw_payload']['fields']})
                    if len(prev.description or '')>len(data.get('description') or ''):
                        data['description']=prev.description
            _prepare_site(data, prev, cfg, now, source_id)
            # Use the same normalized content on insert and replay.
            data['content_hash'] = source_hash(data)
            if prev is not None:
                # Check migrated or manually modified columns even on a hash hit.
                if (prev.content_hash != data['content_hash']
                        or prev.specification_document_count != data['specification_document_count']
                        or prev.electrical_relevant != data['electrical_relevant']
                        or any(getattr(prev, f) != data[f] for f in WORKSITE_ROUTE_COLUMNS)):
                    before = snapshot(prev)
                    for field, value in data.items():
                        setattr(prev, field, value)
                    prev.updated_at = now
                    record_revision(s, prev, before)
                    stats['updated'] += 1
                else:
                    if prev.raw_payload != data['raw_payload']:
                        prev.raw_payload = data['raw_payload']
                    stats['unchanged'] += 1
                prev.last_seen_at = now
                prev.last_seen_run_id = run_id
            else:
                row = model(**data, source_id=source_id, first_seen_at=now, last_seen_at=now,
                            updated_at=now, last_seen_run_id=run_id)
                s.add(row)
                new_rows.append(row)
                stats['new'] += 1
        s.flush()
        for row in new_rows:
            record_revision(s, row, {}, kind='created')
        log.info('Source %s staged %d/%d rows', source_id, offset + len(batch), len(keys))
    return stats
