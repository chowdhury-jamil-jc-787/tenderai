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
              'match_status', 'match_reason')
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
                    location_details=row.location_details)
    return data


def run_dict(row):
    return {'id': row.id, 'source_id': row.source_id, 'status': row.status,
            'started_at': iso(row.started_at), 'finished_at': iso(row.finished_at),
            'error': row.error, 'result': row.result}


def source_dict(source, row):
    return {'id': source.id, 'name': source.name, 'format': source.format,
            'enabled': source.enabled, 'website': source.website,
            'endpoint': source.url or None, 'attribution': source.attribution or None,
            'interval_seconds': source.interval_seconds,
            'availability': ('structured_endpoint_identified' if source.format != 'deferred'
                             else 'deferred_no_verified_api'),
            'last_success_at': iso(row.last_success_at) if row else None,
            'last_attempt_at': iso(row.last_attempt_at) if row else None,
            'last_error': row.last_error if row else None,
            'last_count': row.last_count if row else 0,
            'next_fetch_at': iso(row.next_fetch_at) if row else None,
            'active_run_id': row.active_run_id if row else None,
            'lease_until': iso(row.lease_until) if row else None}


def list_sources(db, cfg):
    with db.transaction() as s:
        states = {r.id: r for r in s.scalars(select(SourceState))}
        return [source_dict(source, states.get(source.id)) for source in cfg.sources.values()]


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


def tender_query(s, args, cfg=None, *, at=None, match_status=MATCH_CONFIRMED):
    # Classification is selected by the server-side endpoint, never by a
    # caller-supplied query parameter. Historical queries stay in that class.
    if match_status not in MATCH_STATUSES:
        raise ValueError('Invalid match classification')
    at = now() if at is None else at
    q = (select(Tender, current_expr().label('is_current'))
         .join(SourceState, SourceState.id == Tender.source_id)
         .options(defer(Tender.raw_payload), defer(Tender.documents),
                  defer(Tender.location_details))
         .where(Tender.match_status == match_status))

    # Default to current records in the requested classification.
    # Explicit current_only=false opts into older records of that class.
    current = boolean(args.get('current_only', 'true'), 'current_only')
    if current:
        q = _current_scope(q, cfg, match_status=match_status)

    for key, column in [('source_id', Tender.source_id), ('country', Tender.country),
                        ('organisation', Tender.organisation)]:
        if args.get(key):
            q = q.where(column == args[key])
    state = args.get('state')
    if state:
        if state.upper() not in STATES:
            raise ValueError('Invalid state code')
        q = q.where(Tender.state == state.upper())

    status = args.get('status') or ('open' if current else None)
    if status:
        q = _status_filter(q, status, at, require_deadline=(current and _strict_deadline(cfg)))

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
    if args.get('max_distance_km') is not None:
        radius = bounded_float(args['max_distance_km'], 'max_distance_km', 0, 20000)
        # Use the conservative upper distance bound, not the suburb centre.
        q = q.where(Tender.location_verified.is_(True),
                    Tender.distance_max_km >= 0, Tender.distance_max_km <= radius)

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


def list_tenders(db, cfg, args, *, match_status=MATCH_CONFIRMED):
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


def tender_detail(db, tender_id, raw=False):
    # Direct detail access retains access to historical records by ID.
    with db.transaction() as s:
        item = s.execute(select(Tender, current_expr())
                         .join(SourceState, SourceState.id == Tender.source_id)
                         .where(Tender.id == tender_id)).first()
        if item is None:
            raise NotFound('Tender not found')
        return item[0].raw_payload if raw else tender_dict(*item, detail=True)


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

        # Keep the confirmed count consistent with GET /api/tenders.
        q = (select(Tender.source_id, func.count(Tender.id),
                    func.sum(case((Tender.location_verified.is_(True), 1), else_=0)))
             .join(SourceState, SourceState.id == Tender.source_id)
             .where(Tender.match_status == MATCH_CONFIRMED))
        q = _current_scope(q, cfg, match_status=MATCH_CONFIRMED)
        q = _status_filter(q, 'open', at, require_deadline=_strict_deadline(cfg))
        open_rows = s.execute(q.group_by(Tender.source_id)).all()
        current_by_source = {source: count for source, count, _ in open_rows}
        confirmed = sum(current_by_source.values())

        # Review/rejected records intentionally bypass confirmed geography.
        # Unclassified migration records are counted but not exposed as
        # confirmed or as reviewed candidates by the normal list endpoints.
        other_classes = (MATCH_NEEDS_REVIEW, MATCH_REJECTED, MATCH_UNCLASSIFIED)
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
            'current_open_by_source': current_by_source,
            'current_open_location_verified': sum(int(verified or 0) for _, _, verified in open_rows),
            'by_match_status': by_match_status,
            'current_classification_counts': {
                MATCH_CONFIRMED: confirmed,
                MATCH_NEEDS_REVIEW: review,
                MATCH_REJECTED: rejected,
                MATCH_UNCLASSIFIED: unclassified,
            },
            'current_needs_review': review,
            'current_rejected': rejected,
            'current_unclassified': unclassified,
            'current_candidates': confirmed + review + rejected,
        }
