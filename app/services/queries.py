"""Read-only queries over saved data. No external network calls."""
from datetime import date
from math import isfinite

from sqlalchemy import select, func, or_, and_, case
from sqlalchemy.orm import defer

from app.models import (
    Tender, SourceState, FetchRun, now,
    MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED,
    MATCH_UNCLASSIFIED, MATCH_STATUSES,
)
from app.normalization import iso
from app.errors import NotFound
from app.models_v2 import TenderSupplement

STATUSES = {'open', 'closed', 'cancelled', 'awarded', 'unknown'}
STATES = {'ACT', 'NSW', 'NT', 'QLD', 'SA', 'TAS', 'VIC', 'WA'}
LOCATION_FIELDS = (
    'latitude', 'longitude', 'distance_km', 'distance_min_km',
    'distance_max_km', 'location_verified', 'location_precision',
)


def bounded_int(value, name, low, high):
    try:
        val = int(value)
    except (ValueError, TypeError):
        raise ValueError(f'{name} must be an integer') from None
    if not low <= val <= high:
        raise ValueError(f'{name} must be between {low} and {high}')
    return val


def bounded_float(value, name, low, high):
    try:
        val = float(value)
    except (ValueError, TypeError):
        raise ValueError(f'{name} must be a number') from None
    if not isfinite(val) or not low <= val <= high:
        raise ValueError(f'{name} must be between {low} and {high}')
    return val


def boolean(value, name):
    text = str(value).strip().lower()
    if text not in {'true', 'false', '1', '0'}:
        raise ValueError(f'{name} must be true or false')
    return text in {'true', '1'}


def pagination(args, cfg):
    limit = bounded_int(args.get('limit', min(50, cfg.page_size)),
                        'limit', 1, cfg.page_size)
    cursor = (bounded_int(args['cursor'], 'cursor', 1, 9223372036854775807)
              if args.get('cursor') else None)
    return limit, cursor


def status_expr(at):
    return case((and_(Tender.status == 'open', Tender.expires_at <= at),
                 'closed'), else_=Tender.status)


def current_expr():
    return Tender.last_seen_run_id == SourceState.last_success_run_id


def tender_dict(row, current, detail=False, *, at=None):
    at = now() if at is None else at
    fields = ('id', 'source_id', 'external_id', 'reference_no', 'title',
              'organisation', 'country', 'state', 'location', 'categories',
              'tender_url', 'closing_precision', *LOCATION_FIELDS,
              'match_status', 'match_reason', 'electrical_relevant', 'specification_document_count')
    data = {k: getattr(row, k) for k in fields}
    data.update(
        description=row.description if detail else row.description[:400],
        published_at=iso(row.published_at),
        closing_at=iso(row.closing_at),
        closing_date=iso(row.closing_date),
        expires_at=iso(row.expires_at),
        status=('closed' if row.status == 'open' and row.expires_at
                and row.expires_at <= at else row.status),
        source_status=row.status,
        first_seen_at=iso(row.first_seen_at),
        last_seen_at=iso(row.last_seen_at),
        updated_at=iso(row.updated_at),
        seen_in_latest_collection=bool(current),
        location_verified=bool(row.location_verified),
    )
    if detail:
        data.update(documents=row.documents,
                    normalization=row.raw_payload.get('normalization', {}),
                    location_details=row.location_details,
                    detail_source='authorised_csv' if (row.raw_payload.get('fields') or {}).get('origin') == 'authorised_csv'
                    else 'public_html' if row.source_id in ('nt_tenders','vic_tenders','wa_tenders','tas_tenders') else 'structured_feed',
                    detail_status='feed_only',
                    specification_documents_available=len(row.documents or []),
                    specification_documents_missing=(max(0, row.specification_document_count-len(row.documents or []))
                        if row.specification_document_count is not None else None),
                    missing_fields=[key for key in ('location', 'organisation', 'closing_at', 'tender_url', 'specification_document_count') if getattr(row,key) is None],
                    detail_last_synced_at=iso(row.last_seen_at))
    return data


def run_dict(row):
    return {'id': row.id, 'source_id': row.source_id, 'status': row.status,
            'started_at': iso(row.started_at), 'finished_at': iso(row.finished_at),
            'error': row.error, 'result': row.result}


def source_dict(source, row, cfg=None, last_result=None):
    import os
    from app.services.notice_import import PORTALS
    mode = ('alias' if source.id == 'providers360' else 'authorised_csv' if source.id in PORTALS
            else 'deferred') if source.format == 'deferred' else ('scheduled' if source.enabled else 'disabled')
    if last_result is None and row and row.last_success_run_id:
        from sqlalchemy.orm import object_session
        session = object_session(row)
        if session:
            last_result = session.scalar(select(FetchRun.result).where(FetchRun.id == row.last_success_run_id))
    from app.adapters.web_portals import reader
    from app.services import vendorpanel
    last = last_result or {}
    return {'id': source.id, 'name': source.name, 'format': source.format,
            'enabled': source.enabled, 'website': source.website,
            'collection_mode': mode,
            'scheduled_reader': reader(source.id) if mode=='scheduled' else None,
            'canonical_source_id': 'sl360' if mode == 'alias' else source.id,
            'last_received': last.get('received'),
            **({'vendorpanel_policy': vendorpanel.POLICY,
                'marketplace_lists': list(vendorpanel.LISTS),
                'last_vendorpanel_policy': last.get('vendorpanel_policy'),
                'last_marketplace_counts': last.get('marketplace_counts'),
                'last_outside_marketplace': last.get('outside_marketplace'),
                'last_marketplace_not_open': last.get('marketplace_not_open')}
               if vendorpanel.enabled(cfg, source.id) else {}),
            'last_collection_method': last.get('collection_method'),
            **({'portal_revision': 'vps_daily_1',
                'last_portal_revision': last.get('portal_revision'),
                'last_portal_scheduled': last.get('portal_scheduled'),
                'last_missing_publication_dates': last.get('portal_missing_dates'),
                'last_details_pending': last.get('portal_detail_pending'),
                'last_detail_refusal': any('HTTP 403' in str(w) for w in last.get('warnings') or [])}
               if source.id in ('wa_tenders','tenderlink_tamworth') else {}),
            'supplier_access_configured': (bool(os.getenv('SA_TENDERS_USERNAME') and
                                                os.getenv('SA_TENDERS_PASSWORD'))
                                           if source.format=='sa_html' else None),
            'last_expired_skipped': last.get('expired_skipped', 0) if last else None,
            'last_retained': last.get('retained_candidates'),
            'last_duplicate_count': last.get('duplicates_in_response'),
            'last_non_electrical': last.get('skipped_non_electrical'),
            'last_new': last.get('new'), 'last_updated': last.get('updated'),
            'last_verified_locations': last.get('location_verified'),
            'daily_at': '14:00 Asia/Dhaka' if cfg and cfg.daily_collection and source.enabled else None,
            'endpoint': source.url or None, 'attribution': source.attribution or None,
            'interval_seconds': source.interval_seconds,
            'availability': ('public_html_endpoint_configured' if source.format.endswith('_html') else 'structured_endpoint_identified' if source.format != 'deferred'
                             else mode if mode in ('authorised_csv','alias') else 'deferred_no_verified_api'),
            'last_success_at': iso(row.last_success_at) if row else None,
            'last_attempt_at': iso(row.last_attempt_at) if row else None,
            'last_error': row.last_error if row else None,
            'last_full_fetch_at': iso(row.last_full_fetch_at) if row else None,
            'consecutive_failures': row.consecutive_failures if row else 0,
            'last_count': row.last_count if row else 0,
            'next_fetch_at': iso(row.next_fetch_at) if row else None,
            'active_run_id': row.active_run_id if row else None,
            'lease_until': iso(row.lease_until) if row else None}


def list_sources(db, cfg):
    with db.transaction() as s:
        states = {r.id: r for r in s.scalars(select(SourceState))}
        ids = [r.last_success_run_id for r in states.values() if r.last_success_run_id]
        last = dict(s.execute(select(FetchRun.id, FetchRun.result).where(FetchRun.id.in_(ids))).all()) if ids else {}
        output = []
        for src in cfg.sources.values():
            state = states.get(src.id)
            result = last.get(state.last_success_run_id, {}) if state else None
            output.append(source_dict(src, state, cfg, result))
        return output


def validate_date(value, name):
    try:
        if len(value) != 10:
            raise ValueError()
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError(f'{name} must use YYYY-MM-DD') from None


def _current_scope(q, cfg, *, match_status=MATCH_CONFIRMED):
    """Latest successful collection from enabled sources.

    Only confirmed matches receive the automatic geographical restrictions.
    Review and rejected queues must retain their unresolved/out-of-area sites.
    A fresh successful collection is required after changing business filters,
    base coordinates or the configured geographical scope.
    """
    q = q.where(current_expr())
    if cfg is None:
        return q
    enabled = [x.id for x in cfg.sources.values()
               if x.enabled and x.format != 'deferred']
    q = q.where(Tender.source_id.in_(enabled))
    if match_status != MATCH_CONFIRMED:
        return q
    if cfg.states:
        state_match = Tender.state.in_(cfg.states)
        if cfg.include_unknown and not cfg.radius_km:
            state_match = or_(state_match, Tender.state.is_(None))
        q = q.where(state_match)
    country = getattr(cfg, 'country', '').strip().casefold()
    if country:
        aliases = ('australia', 'au', 'aus') if country in {'au', 'aus', 'australia'} else (country,)
        country_match = func.lower(Tender.country).in_(aliases)
        if cfg.include_unknown and not cfg.radius_km:
            country_match = or_(country_match, Tender.country == '')
        q = q.where(country_match)
    radius = getattr(cfg, 'radius_km', 0)
    if radius > 0:
        q = q.where(Tender.location_verified.is_(True),
                    Tender.distance_km >= 0,
                    Tender.distance_min_km >= 0,
                    Tender.distance_min_km <= Tender.distance_km,
                    Tender.distance_km <= Tender.distance_max_km,
                    Tender.distance_max_km <= radius)
    return q


def _status_filter(q, status, at, *, require_deadline=False):
    if status not in STATUSES:
        raise ValueError('Invalid status')
    if status == 'open':
        expiry = Tender.expires_at > at
        if not require_deadline:
            expiry = or_(Tender.expires_at.is_(None), expiry)
        return q.where(Tender.status == 'open', expiry)
    if status == 'closed':
        return q.where(or_(Tender.status == 'closed',
                           and_(Tender.status == 'open', Tender.expires_at <= at)))
    return q.where(Tender.status == status)


def _strict_deadline(cfg):
    return (cfg is not None and getattr(cfg, 'electrical_only', False)
            and not cfg.include_unknown)


def tender_query(s, args, cfg=None, *, at=None, match_status=None):
    if match_status is not None and match_status not in MATCH_STATUSES:
        raise ValueError('Invalid match classification')
    at = now() if at is None else at
    q = (select(Tender, current_expr().label('is_current'))
         .join(SourceState, SourceState.id == Tender.source_id)
         .options(defer(Tender.raw_payload), defer(Tender.documents), defer(Tender.location_details)))
    requested_class = args.get('match_status')
    if requested_class and requested_class != 'all' and requested_class not in MATCH_STATUSES:
        raise ValueError('Invalid match_status')
    if match_status and requested_class not in (None, '', 'all', match_status):
        raise ValueError('This endpoint has a fixed match classification')
    if match_status or (requested_class and requested_class != 'all'):
        q = q.where(Tender.match_status == (match_status or requested_class))
    scope = args.get('scope', 'default')
    if scope not in ('default', 'all'):
        raise ValueError('scope must be default or all')
    defaults = scope == 'default' and match_status is None and cfg is not None
    from app.services import vendorpanel
    marketplace = defaults and vendorpanel.enabled(cfg)
    current = boolean(args.get('current_only', 'true'), 'current_only')
    if current:
        q = _current_scope(q, cfg, match_status=MATCH_NEEDS_REVIEW)  # membership only
    for key, column in [('source_id', Tender.source_id), ('organisation', Tender.organisation)]:
        if args.get(key):
            q = q.where(column == args[key])
    include_unknown = boolean(args.get('include_unknown_location', str(cfg.include_unknown if defaults else False)), 'include_unknown_location')
    state = args.get('state')
    states = [] if state == 'all' else [state.upper()] if state else list(cfg.states) if defaults else []
    if any(x not in STATES for x in states):
        raise ValueError('Invalid state code')
    if states:
        cond = Tender.state.in_(states)
        # The nationwide marketplace feed has no state field until enrichment.
        if marketplace and not state and set(states) == STATES and 'include_unknown_location' not in args:
            cond = or_(cond, and_(Tender.source_id == 'vendorpanel', Tender.state.is_(None)))
        q = q.where(or_(cond, Tender.state.is_(None)) if include_unknown else cond)
    country = args.get('country')
    if country is None and defaults:
        country = cfg.country
    if country and country.lower() != 'all':
        country = country.strip().casefold()
        aliases = ['australia','au','aus'] if country in {'australia','au','aus'} else [country]
        q = q.where(func.lower(Tender.country).in_(aliases))
    electrical = boolean(args.get('electrical_only', str(cfg.electrical_only if defaults else False)), 'electrical_only')
    if marketplace:
        q = q.where(vendorpanel.catalogue(s, Tender))
    if electrical:
        eligible = Tender.electrical_relevant.is_(True)
        if marketplace and 'electrical_only' not in args:
            eligible = or_(eligible, Tender.source_id == 'vendorpanel')
        q = q.where(eligible)
    status = args.get('status')
    if status and status != 'all':
        q = _status_filter(q, status, at)
    elif status != 'all' and current:
        statuses = list(cfg.statuses) if defaults and cfg.statuses else ['open']
        q = q.where(status_expr(at).in_(statuses))
        if defaults and electrical and not include_unknown and statuses == ['open']:
            q = q.where(Tender.expires_at.is_not(None))
    radius_enabled = boolean(args.get('radius_enabled', 'true' if args.get('max_distance_km') is not None or (defaults and cfg.radius_km > 0) else 'false'), 'radius_enabled')
    if radius_enabled:
        radius = bounded_float(args.get('max_distance_km', cfg.radius_km if cfg and cfg.radius_km > 0 else 25), 'max_distance_km', 0, 20000)
        inside = and_(Tender.location_verified.is_(True), Tender.distance_min_km >= 0,
            Tender.distance_min_km <= Tender.distance_km, Tender.distance_km <= Tender.distance_max_km,
            Tender.distance_max_km <= radius)
        if include_unknown:
            # Unknown/unverified/boundary-spanning locations, not definitely outside.
            inside = or_(inside, and_(or_(Tender.location_verified.is_(False), Tender.distance_max_km.is_(None), Tender.distance_max_km > radius),
                                       or_(Tender.distance_min_km.is_(None), Tender.distance_min_km <= radius)))
        q = q.where(inside)
    elif args.get('max_distance_km') is not None:
        # Validate even when a caller explicitly disables the radius.
        bounded_float(args['max_distance_km'], 'max_distance_km', 0, 20000)

    lower = validate_date(args['closing_from'], 'closing_from') if args.get('closing_from') else None
    upper = validate_date(args['closing_to'], 'closing_to') if args.get('closing_to') else None
    if lower and upper and lower > upper:
        raise ValueError('closing_from must not be after closing_to')
    if lower:
        q = q.where(Tender.closing_date >= lower)
    if upper:
        q = q.where(Tender.closing_date <= upper)

    if args.get('location_verified') is not None:
        verified = boolean(args['location_verified'], 'location_verified')
        q = q.where(Tender.location_verified.is_(verified))

    reason = args.get('match_reason')
    if reason:
        reason = reason.strip()
        if len(reason) > 128:
            raise ValueError('match_reason must not exceed 128 characters')
        if reason:
            q = q.where(Tender.match_reason == reason)

    category = args.get('category')
    if category:
        if s.get_bind().dialect.name in {'mysql', 'mariadb'}:
            q = q.where(func.json_contains(Tender.categories, func.json_quote(category)) == 1)
        else:
            cat = func.json_each(Tender.categories).table_valued('key', 'value').alias('cat')
            q = q.where(select(1).select_from(cat).where(cat.c.value == category).exists())
    term = args.get('q', '').strip()
    if len(term) > 200:
        raise ValueError('q must not exceed 200 characters')
    if term:
        q = q.where(or_(*(c.icontains(term, autoescape=True) for c in (
            Tender.title, Tender.description, Tender.organisation,
            Tender.reference_no, Tender.external_id))))
    return q


def list_tenders(db, cfg, args, *, match_status=None):
    limit, cursor = pagination(args, cfg)
    at = now()
    with db.transaction() as s:
        q = tender_query(s, args, cfg, at=at, match_status=match_status)
        if cursor is not None:
            q = q.where(Tender.id < cursor)
        rows = list(s.execute(q.order_by(Tender.id.desc()).limit(limit + 1)))
        more = len(rows) > limit
        rows = rows[:limit]
        return {'count': len(rows), 'has_more': more,
                'next_cursor': rows[-1][0].id if more else None,
                'results': [tender_dict(r, c, at=at) for r, c in rows]}


def list_review_tenders(db, cfg, args):
    return list_tenders(db, cfg, args, match_status=MATCH_NEEDS_REVIEW)


def list_rejected_tenders(db, cfg, args):
    return list_tenders(db, cfg, args, match_status=MATCH_REJECTED)


def detail_availability(item):
    """Explain what is known and what requires an authorised detail source."""
    supplement = item.get('supplement') or {}
    site = item.get('location_details') or {}
    fields = {}
    for key in ('title', 'reference_no', 'description', 'organisation', 'closing_at',
                'tender_url', 'specification_document_count'):
        value = item.get(key)
        fields[key] = {'available': value is not None and value != '',
                       'origin': 'structured_feed' if value is not None and value != '' else 'unavailable'}
    has_site = bool(item.get('location'))
    fields['location'] = {'available': has_site, 'origin': (
        'authorised_manual' if site.get('manual') else 'location_resolution' if site.get('sites')
        else 'structured_feed') if has_site else 'unavailable',
        'verified': bool(item.get('location_verified'))}
    for key in ('project_scope', 'contact', 'submission_requirements', 'notes'):
        value = supplement.get(key)
        # The description may be a useful scope summary, but it is not proof
        # that a complete specification has been retrieved.
        fields[key] = {'available': bool(value), 'origin': 'authorised_manual' if value else 'unavailable'}
    missing = item.get('specification_documents_missing')
    declared = item.get('specification_document_count')
    available = item.get('specification_documents_available', 0)
    state = 'unknown' if declared is None else 'missing' if missing and not available else 'partial' if missing else 'declared_links_available'
    return {'fields': fields,
            'additional_fields_missing': [k for k, v in fields.items() if not v['available']],
            'documents': {'declared_count': declared, 'available_links': available,
                          'missing_count': missing, 'status': state,
                          'files_downloaded': False},
            'original_tender_url': item.get('tender_url'),
            'provider_detail_access': 'public_html_listing_and_detail' if item.get('source_id') == 'nt_tenders' else 'structured_feed_only'}


def tender_detail(db, tender_id, raw=False):
    # Direct detail access retains access to historical records by ID.
    with db.transaction() as s:
        item = s.execute(select(Tender, current_expr())
                         .join(SourceState, SourceState.id == Tender.source_id)
                         .where(Tender.id == tender_id)).first()
        if item is None:
            raise NotFound('Tender not found')
        if raw:
            return item[0].raw_payload
        result = tender_dict(*item, detail=True)
        extra = s.get(TenderSupplement, tender_id)
        if extra:
            result['supplement'] = extra.data
            result['supplement_updated_at'] = iso(extra.updated_at)
            result['detail_status'] = 'supplemented'
            documents = {doc['url']:doc for doc in result['documents'] or [] if isinstance(doc,dict) and doc.get('url')}
            for doc in extra.data.get('documents', []):
                documents[doc['url']] = doc
            result['documents'] = list(documents.values())
            result['specification_documents_available'] = len(documents)
            declared = result['specification_document_count']
            result['specification_documents_missing'] = max(0, declared-len(documents)) if declared is not None else None
        else:
            result['supplement'] = None
            result['supplement_updated_at'] = None
        result['detail_availability'] = detail_availability(result)
        return result


def list_runs(db, cfg, args):
    limit, cursor = pagination(args, cfg)
    with db.transaction() as s:
        q = select(FetchRun)
        if cursor is not None:
            q = q.where(FetchRun.id < cursor)
        if args.get('source_id'):
            q = q.where(FetchRun.source_id == args['source_id'])
        if args.get('status'):
            if args['status'] not in {'running', 'succeeded', 'failed'}:
                raise ValueError('Invalid run status')
            q = q.where(FetchRun.status == args['status'])
        rows = list(s.scalars(q.order_by(FetchRun.id.desc()).limit(limit + 1)))
        more = len(rows) > limit
        rows = rows[:limit]
        return {'count': len(rows), 'has_more': more,
                'next_cursor': rows[-1].id if more else None,
                'results': [run_dict(r) for r in rows]}


def get_run(db, id):
    with db.transaction() as s:
        row = s.get(FetchRun, id)
        if row is None:
            raise NotFound('Collection run not found')
        return run_dict(row)


def stats(db, cfg=None):
    """Historical totals and current open counts, separated by classification.

    current_open remains the confirmed-only dashboard count. The review and
    rejected queues use the same current-source and lifecycle rules, without
    the automatic confirmed-geography constraints.
    """
    at = now()
    status = status_expr(at)
    with db.transaction() as s:
        by_status = dict(s.execute(select(status, func.count(Tender.id))
                                   .group_by(status)).all())
        by_source = dict(s.execute(select(Tender.source_id, func.count(Tender.id))
                                   .group_by(Tender.source_id)).all())
        stored_counts = dict(s.execute(
            select(Tender.match_status, func.count(Tender.id))
            .group_by(Tender.match_status)
        ).all())
        by_match_status = {key: 0 for key in (
            MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED,
            MATCH_UNCLASSIFIED,
        )}
        by_match_status.update(stored_counts)
        current = s.scalar(select(func.count(Tender.id))
                           .join(SourceState, SourceState.id == Tender.source_id)
                           .where(current_expr()))

        # Dynamic default match count uses the same predicates as the list.
        default_scope = tender_query(s, {}, cfg, at=at).with_only_columns(
            Tender.source_id, Tender.id, Tender.location_verified).subquery()
        open_rows = s.execute(select(default_scope.c.source_id, func.count(default_scope.c.id),
            func.sum(case((default_scope.c.location_verified.is_(True),1),else_=0)))
            .group_by(default_scope.c.source_id)).all()
        current_by_source = {source: count for source,count,_ in open_rows}
        confirmed = sum(current_by_source.values())
        all_open = tender_query(s, {'scope':'all','status':'open'}, cfg, at=at).with_only_columns(Tender.id).subquery()
        current_all_open = s.scalar(select(func.count()).select_from(all_open))

        # Review/rejected records intentionally bypass confirmed geography.
        # Unclassified migration records are counted but not exposed as
        # confirmed or as reviewed candidates by the normal list endpoints.
        other_classes = (MATCH_CONFIRMED, MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED)
        q = (select(Tender.match_status, func.count(Tender.id))
             .join(SourceState, SourceState.id == Tender.source_id)
             .where(Tender.match_status.in_(other_classes)))
        q = _current_scope(q, cfg, match_status=MATCH_NEEDS_REVIEW)
        q = _status_filter(q, 'open', at, require_deadline=_strict_deadline(cfg))
        others = dict(s.execute(q.group_by(Tender.match_status)).all())
        review = others.get(MATCH_NEEDS_REVIEW, 0)
        rejected = others.get(MATCH_REJECTED, 0)
        unclassified = others.get(MATCH_UNCLASSIFIED, 0)

        return {
            'total': sum(by_status.values()),
            'by_status': by_status,
            'by_source': by_source,
            'seen_in_latest_collection': current,
            'current_open': confirmed,
            'current_all_open': current_all_open,
            'electrical_total': s.scalar(select(func.count(Tender.id)).where(Tender.electrical_relevant.is_(True))),
            'current_open_by_source': current_by_source,
            'current_open_location_verified': sum(int(verified or 0) for _, _, verified in open_rows),
            'by_match_status': by_match_status,
            'current_classification_counts': {
                MATCH_CONFIRMED: others.get(MATCH_CONFIRMED, 0),
                MATCH_NEEDS_REVIEW: review,
                MATCH_REJECTED: rejected,
                MATCH_UNCLASSIFIED: unclassified,
            },
            'current_needs_review': review,
            'current_rejected': rejected,
            'current_unclassified': unclassified,
            'current_candidates': others.get(MATCH_CONFIRMED, 0) + review + rejected,
        }
