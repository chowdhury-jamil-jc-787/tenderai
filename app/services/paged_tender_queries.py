"""GET and POST tender pages with live CBD-to-worksite driving details.

Select and merge both storage tables before routing. Summary requests perform
only aggregate queries. Provider results are never attached to database rows.
"""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import String, and_, case, cast, false, func, or_, select
from sqlalchemy.orm import defer
from app.models import NTTender, Tender, SourceState, now
from app.models_v2 import Favourite, Opportunity
from app.services import opportunities
from app.services.ors_routes import ORSRoutesService
from app.services.queries import bounded_int, tender_dict, boolean


def _keys(args, name):
    values = args.get(name, [])
    if not isinstance(values, list) or len(values) > 5000 or any(
            not isinstance(x, str) or len(x) > 600 for x in values):
        raise ValueError(f'{name} must be a list of up to 5000 tender keys')
    return set(values)


def _matches(model, nt, keys):
    groups = {}
    for key in keys:
        if nt:
            if key.startswith('nt:'):
                source, kind, val = 'nt_tenders', 'external', key[3:]
            elif key.startswith('id:'):
                source, kind, val = 'nt_tenders', 'id', key[3:]
            else:
                continue
        else:
            parts = key.split(':', 2)
            if len(parts) != 3:
                continue
            source, kind, val = parts
        if not val or kind not in ('id', 'external'):
            continue
        if kind == 'id':
            if not val.isascii() or not val.isdigit() or not 0 < int(val) < 2**63:
                continue
            val = int(val)
        groups.setdefault((source, kind), []).append(val)
    clauses = []
    for (source, kind), values in groups.items():
        col = model.id if kind == 'id' else model.external_id
        clauses.append(and_(model.source_id == source, col.in_(values)))
    return or_(*clauses) if clauses else false()


def _published_filter(model, cfg, args, at, published, manual_zone):

    published_date = args.get('published_date')
    published_from = args.get('published_from')
    published_to = args.get('published_to')

    if published_date is not None:

        if published_from is not None or published_to is not None:
            raise ValueError(
                'Use published_date or published_from/published_to'
            )

        if published_date == 'today':
            published_date = (
                at.replace(tzinfo=timezone.utc)
                .astimezone(ZoneInfo('Asia/Dhaka'))
                .date()
                .isoformat()
            )

        try:
            date.fromisoformat(published_date)
        except (ValueError, TypeError):
            raise ValueError(
                'published_date must be today or YYYY-MM-DD'
            ) from None

        published_from = published_date
        published_to = published_date

    if published_from is None and published_to is None:
        return None

    def parse_value(value, field):

        if value is None:
            return None

        if not isinstance(value, str):
            raise ValueError(f'Invalid {field}')

        try:
            if len(value) == 10:
                return date.fromisoformat(value)

            dt = datetime.fromisoformat(
                value.replace('Z', '+00:00')
            )

            if dt.tzinfo is None:
                raise ValueError()

            return dt.astimezone(
                timezone.utc
            ).replace(tzinfo=None)

        except (ValueError, OverflowError):
            raise ValueError(
                f'{field} must be YYYY-MM-DD '
                'or ISO timestamp with timezone'
            ) from None

    start_value = parse_value(
        published_from, 'published_from'
    )

    end_value = parse_value(
        published_to, 'published_to'
    )

    def boundary(value, zone, is_end=False):

        if value is None or isinstance(value, datetime):
            return value

        if is_end:
            value += timedelta(days=1)

        return datetime.combine(
            value,
            time.min,
            ZoneInfo(zone)
        ).astimezone(
            timezone.utc
        ).replace(tzinfo=None)

    def conditions(source_condition, zone):

        start = boundary(start_value, zone)
        end = boundary(end_value, zone, is_end=True)

        if start is not None and end is not None and start >= end:
            raise ValueError('Invalid published date range')

        predicates = [
            source_condition,
            published.is_not(None)
        ]

        if start is not None:
            predicates.append(published >= start)

        if end is not None:
            predicates.append(published < end)

        return and_(*predicates)

    clauses = []
    for source_id, spec in cfg.sources.items():

        clauses.append(
            conditions(
                model.source_id == source_id,
                spec.timezone
            )
        )

    # Include historical sources no longer in configuration.
    clauses.append(
        conditions(
            model.source_id.not_in(list(cfg.sources)),
            'UTC'
        )
    )

    # Date-only edits were parsed in the opportunity settings timezone.
    return or_(and_(Opportunity.opening_override.is_(None), or_(*clauses)),
               conditions(Opportunity.opening_override.is_not(None), manual_zone))


def _cursor(value, legacy):
    if value is None or (legacy and value == ''):
        return None
    if legacy:
        return None, bounded_int(value, 'cursor', 1, 9007199254740991)
    try:
        stamp, key = value.split('|', 1)
        stamp = datetime.fromisoformat(stamp)
        if stamp.tzinfo is not None:
            raise ValueError()
        return stamp, bounded_int(key, 'cursor ID', 1, 9007199254740991)
    except (ValueError, AttributeError, TypeError):
        raise ValueError('Invalid mobile cursor') from None


def _sources(cfg, counts):
    names = {key: spec.name for key, spec in cfg.sources.items()}
    names['manual'] = 'Manual'
    return [{'source_id': key, 'name': names.get(key, key), 'count': count}
            for key, count in counts.items()]


def _output(row, op, canonical_id, last_success, starred, team, personal, cfg, config, at, tag):
    current = last_success is not None and last_success == row.last_seen_run_id
    data = tender_dict(row, current, at=at)
    view = opportunities.effective(row, op, cfg, config, at=at, current=current)
    # Keep raw ids and historic mobile cursors. Writes always target the
    # canonical shared ID or the explicit /combined/.../favorite endpoint.
    combined_id = row.id * 2 + tag
    if not 0 < combined_id <= 9007199254740991:
        raise ValueError('Tender ID exceeds supported range')
    if not team:
        for key in ('notes', 'submission_notes', 'assigned_user_id', 'submitted_by', 'updated_by'):
            view.pop(key, None)
    data.update(view)
    data.update(combined_id=combined_id, storage='nt' if tag == 0 else 'shared',
                opportunity_id=canonical_id, published_at=view['opening_at'],
                source_name=opportunities.source_name(row, cfg),
                expires_at=view['deadline_at'], is_favorite=bool(starred), favorite=bool(starred),
                favourite=bool(starred), personal_favorite=bool(personal),
                team_favorite=view['workflow'] == 'favourite',
                favorite_url=f'/api/tenders/combined/{combined_id}/favorite' if canonical_id else None,
                share_url=f'/api/opportunities/{canonical_id}/share.png' if canonical_id else None)
    if op and op.expiry_override is not None:
        data['closing_date'] = view['closing_at'][:10]
    # effective() has already applied manual worksite and distance overrides.
    # Do not leave the old office-radius measurements beside a replacement site.
    if op and opportunities._SITE_FIELDS.intersection(op.overrides or {}):
        data.update(distance_km=None, distance_min_km=None, distance_max_km=None,
                    office_distance_km=None)
    issue = (row.location_details or {}).get('reason') if isinstance(row.location_details,dict) else None
    data['location_issue'] = None
    if not data.get('location_verified'):
        if op and opportunities._SITE_FIELDS.intersection(op.overrides or {}):
            data['location_issue'] = 'manual_location_pending'
        elif issue in ('site_unconfirmed','project_location_not_found','multiple_or_conflicting_sites',
                      'location_not_matched_exactly','named_place_not_matched','named_place_state_unverified',
                      'location_enrichment_pending','manual_location_pending','locality_ambiguous','outside_australia'):
            data['location_issue'] = issue
        else:
            data['location_issue'] = 'site_unconfirmed'
    if not data['description']:
        data['description'] = None
    return data


def _route_page(candidates, limit, cfg, config):
    """Keep deferred journeys reachable via the existing GET or POST cursor."""
    page = candidates[:limit]
    if cfg.enrich_after_fetch or not cfg.ors_ready or 2 * len(page) <= cfg.ors_max_calls_per_run:
        return page

    # route_key is local. Only distinct eligible journeys use the call budget.
    # Stop before the first over-budget row, without reordering either feed.
    seen = set()
    with ORSRoutesService(cfg, cbd_refs=config['cbd']) as routes:
        for index, (_, _, item) in enumerate(page):
            keys = set()
            if item.get('distance_from_cbd_km') is None:
                keys.add(routes.route_key(item))
            if item.get('route_to_cbd_status') == 'unavailable':
                keys.add(routes.route_key(item, to_cbd=True))
            keys.discard(None)
            # Always allow one eligible journey pair, even under a one-call cap.
            if seen and keys - seen and len(seen | keys) > cfg.ors_max_calls_per_run:
                return page[:index]
            seen.update(keys)
    return page


def _route_status(item, cfg):
    """Explain null travel fields without exposing provider responses."""
    if item['distance_source'] == 'manual':
        return 'manual'
    if item['distance_from_cbd_km'] is not None:
        return 'available'
    if (not item['location_verified'] or item['location_precision'] == 'multiple'
            or item['latitude'] is None or item['longitude'] is None):
        return 'unverified_site'
    if item['cbd_latitude'] is None or item['cbd_longitude'] is None:
        return 'missing_cbd'
    if not cfg.ors_ready:
        return 'disabled'
    return 'limited' if item.get('route_status') == 'limited' else 'unavailable'


def mobile_page(db, cfg, args, *, user_id=None, legacy=False):
    """Shared SQL predicates for GET, POST, badge totals and cursor pages."""
    if not isinstance(args, dict):
        raise ValueError('JSON object required')
    maximum = cfg.page_size if legacy else min(cfg.page_size, 50)
    limit = bounded_int(args.get('limit', min(100, maximum)), 'limit', 1, maximum)
    tab = args.get('tab', 'all' if legacy else 'opening')
    if tab == 'favourite':
        tab = 'favorite'
    if tab not in ('opening', 'favorite', 'closing_soon', 'all'):
        raise ValueError('Invalid tab')
    source, term = args.get('source_id', 'all'), args.get('q', '')
    if not isinstance(source, str) or len(source) > 60 or not isinstance(term, str) or len(term) > 200:
        raise ValueError('Invalid source_id or q')
    source = source.strip().lower() or 'all'
    term = term.strip()
    keys = _keys(args, 'favorite_keys')
    fit_keys = _keys(args, 'fit_keys') if 'fit_keys' in args else None
    summary = args.get('summary_only', False)
    if legacy:
        summary = boolean(summary, 'summary_only')
    if not isinstance(summary, bool):
        raise ValueError('summary_only must be boolean')
    boundary = _cursor(args.get('cursor'), legacy)
    at = now()
    soon = at + timedelta(days=bounded_int(args.get('closing_days', 3), 'closing_days', 1, 365))
    ascending = not legacy and tab == 'closing_soon'
    counts = dict(opening=0, favorite=0, closing_soon=0)
    source_counts = {k: 0 for k in cfg.sources}
    open_counts = dict(source_counts)
    total, candidates = 0, []
    team = user_id is not None
    with db.transaction() as s:
        config = opportunities.settings(s).value
        from app.services import vendorpanel
        for model, tag in ((NTTender, 0), (Tender, 1)):
            is_nt = tag == 0
            if source != 'all' and (source == 'nt_tenders') != is_nt and not summary:
                continue
            canonical = Tender.id
            def joined(stmt):
                stmt = stmt.select_from(model)
                if is_nt:
                    stmt = stmt.outerjoin(Tender, and_(Tender.source_id == model.source_id,
                                                      Tender.identity_key == model.identity_key))
                # Integration keys keep the source-only view. Private edits,
                # notes and per-user stars require an authenticated session.
                return stmt.outerjoin(Opportunity, Opportunity.tender_id == canonical if team else false())

            def effective_text(key):
                if not team:
                    return getattr(model, key)
                override = Opportunity.overrides[key].as_string()
                if key in ('suburb', 'postcode'):
                    # Match the same locality shown in the effective response.
                    # An address edit can invalidate both original locality fields.
                    changed = or_(*(Opportunity.overrides[k].as_string().is_not(None)
                                    for k in sorted(opportunities._SITE_FIELDS)))
                    return case((changed, override), else_=getattr(model, key))
                return func.coalesce(override, getattr(model, key))

            published = func.coalesce(Opportunity.opening_override, model.published_at)
            expiry = func.coalesce(Opportunity.expiry_override, model.expires_at, model.closing_at)
            workflow = func.coalesce(Opportunity.workflow, 'opening')
            active = workflow.in_(('opening', 'favourite'))
            opened = and_(active, effective_text('status') == 'open', or_(expiry.is_(None), expiry > at))
            marketplace = not is_nt and vendorpanel.enabled(cfg)
            if marketplace:
                eligible_source = vendorpanel.catalogue(s, model)
                opened = and_(opened, eligible_source)
            closing = and_(opened, expiry > at, expiry <= soon)
            personal = (select(Favourite.tender_id).where(
                Favourite.tender_id == canonical, Favourite.user_id == user_id
            ).correlate(Tender).exists() if team else false())
            starred = or_(personal, workflow == 'favourite', _matches(model, is_nt, keys))
            favorite = and_(active, starred)
            filters = [model.source_id == 'nt_tenders' if is_nt else model.source_id != 'nt_tenders']
            if not team:
                filters.append(model.source_id != 'manual')
            if marketplace:
                # Existing saved favourites stay accessible on the favourite tab.
                filters.append(or_(eligible_source, starred))
            if cfg.electrical_ingest:
                # Do not delete older unrelated rows just to migrate the catalogue.
                filters.append(or_(
                    model.electrical_relevant.is_(True),
                    model.source_id.in_(['manual', 'qld_tenders'] + (['vendorpanel'] if marketplace else [])),
                    starred
                ))
            time_filter = _published_filter(model, cfg, args, at, published, config['timezone'])
            if time_filter is not None:
                filters.append(time_filter)
            if fit_keys is not None:
                filters.append(_matches(model, is_nt, fit_keys))
            if term:
                columns = [effective_text(k) for k in
                           ('title', 'description', 'organisation', 'reference_no', 'location', 'state',
                            'suburb', 'postcode')]
                columns.extend((model.external_id, model.source_id, cast(model.categories, String)))
                columns.extend(Opportunity.overrides[k].as_string() for k in
                               ('type_of_work', 'source', 'assigned_person', 'fit_with', 'goes_with'))
                names = [k for k, spec in cfg.sources.items() if term.casefold() in spec.name.casefold()]
                filters.append(or_(model.source_id.in_(names), *(
                    col.icontains(term, autoescape=True) for col in columns)))
            for field in ('state', 'fit_with', 'goes_with', 'assigned_person', 'type_of_work'):
                if field not in args:
                    continue
                value = args[field]
                if not isinstance(value, str) or len(value) > 512:
                    raise ValueError('Invalid ' + field)
                if not value.strip():
                    continue
                col = effective_text('state') if field == 'state' else Opportunity.overrides[field].as_string()
                if field == 'type_of_work':
                    filters.append(func.coalesce(col, cast(model.categories, String)).icontains(
                        value.strip(), autoescape=True))
                else:
                    filters.append(func.lower(col) == value.strip().lower())
            selected = list(filters)
            if source != 'all':
                selected.append(model.source_id == source)
            predicates = {'opening': opened, 'favorite': favorite, 'closing_soon': closing}
            if tab != 'all':
                selected.append(predicates[tab])
            if summary or boundary is None:
                # One aggregate query per storage table. Filters and tab counts
                # use the exact same predicates as the row query.
                aggregate = joined(select(model.source_id, func.count(), *(
                    func.sum(case((condition, 1), else_=0)) for condition in predicates.values()
                ))).where(*(filters if summary else selected)).group_by(model.source_id)
                for key, n, *values in s.execute(aggregate):
                    source_counts[key] = int(n)
                    open_counts[key] = int(values[0] or 0)
                    if source in ('all', key):
                        total += n
                        for name, value in zip(counts, values):
                            counts[name] += int(value or 0)
            if summary:
                continue
            sort = model.id if legacy else expiry if ascending else func.coalesce(published, model.first_seen_at)
            stmt = (joined(select(model, Opportunity, canonical, SourceState.last_success_run_id,
                                  starred.label('starred'), personal.label('personal'), sort.label('stamp')))
                    .outerjoin(SourceState, SourceState.id == model.source_id)
                    # Read evidence in this query so effective() can reject conflicting
                    # or multiple sites. It never returns the private evidence JSON.
                    .options(defer(model.raw_payload), defer(model.documents),
                             defer(Opportunity.submission_snapshot))
                    .where(*selected))
            if boundary:
                stamp, key = boundary
                lower = (key - tag - 1) // 2
                if legacy:
                    stmt = stmt.where(model.id <= lower)
                elif ascending:
                    stmt = stmt.where(or_(sort > stamp, and_(sort == stamp, model.id > (key - tag) // 2)))
                else:
                    stmt = stmt.where(or_(sort < stamp, and_(sort == stamp, model.id <= lower)))
            stmt = stmt.order_by(sort.asc() if ascending else sort.desc(),
                                 model.id.asc() if ascending else model.id.desc()).limit(limit + 1)
            for row, op, shared_id, latest, marked, own, stamp in s.execute(stmt):
                data = _output(row, op, shared_id, latest, marked, team, own, cfg, config, at, tag)
                key = data['combined_id']
                candidates.append((key if legacy else stamp, key, data))
    if summary:
        return dict(tab_counts=counts, source_counts=source_counts, sources=_sources(cfg, source_counts),
                    open_source_counts=open_counts)
    candidates.sort(key=lambda item: item[:2], reverse=not ascending)
    # The DB transaction has ended. Neither the lookahead row nor discarded
    # candidates from the other table should produce a billable request.
    page = _route_page(candidates, limit, cfg, config)
    more = len(candidates) > len(page)
    items = [entry[2] for entry in page]
    if items and cfg.ors_ready:
        opportunities.add_driving_routes(items, cfg, config, db=db)
    for item in items:
        item['route_status'] = _route_status(item, cfg)
        item['route_is_locality_estimate'] = bool(
            item['route_status'] == 'available' and item.get('location_precision') in
            ('suburb', 'locality', 'gazetteer_locality', 'named_place'))
    cursor = None
    if more:
        cursor = page[-1][1] if legacy else f'{page[-1][0].isoformat()}|{page[-1][1]}'
    result = dict(results=items, count=len(items), has_more=more, next_cursor=cursor)
    if boundary is None:
        result.update(total=total, source_counts=source_counts, open_source_counts=open_counts,
                      sources=_sources(cfg, source_counts))
    return result
