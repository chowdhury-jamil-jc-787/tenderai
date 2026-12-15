"""Read-only, tab-aware keyset pagination for the mobile app."""
from datetime import datetime, timedelta
from sqlalchemy import String, and_, case, cast, false, func, or_, select
from sqlalchemy.orm import defer
from app.models import NTTender, Tender, SourceState, now
from app.services.queries import bounded_int, tender_dict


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


def mobile_page(db, cfg, args):
    if not isinstance(args, dict):
        raise ValueError('JSON object required')
    limit = bounded_int(args.get('limit', 50), 'limit', 1, min(50, cfg.page_size))
    tab = args.get('tab', 'opening')
    if tab not in ('opening', 'favorite', 'closing_soon', 'all'):
        raise ValueError('Invalid tab')
    source = args.get('source_id', 'all')
    term = args.get('q', '')
    if not isinstance(source, str) or len(source) > 60 or not isinstance(term, str) or len(term) > 200:
        raise ValueError('Invalid source_id or q')
    term = term.strip()
    keys = _keys(args, 'favorite_keys')
    fit_keys = _keys(args, 'fit_keys') if 'fit_keys' in args else None
    summary_only = args.get('summary_only', False)
    if not isinstance(summary_only, bool):
        raise ValueError('summary_only must be boolean')
    cursor = args.get('cursor')
    boundary = None
    if cursor is not None:
        try:
            stamp, key = cursor.split('|', 1)
            stamp = datetime.fromisoformat(stamp)
            if stamp.tzinfo is not None:
                raise ValueError()
            boundary = (stamp, bounded_int(key, 'cursor ID', 1, 9007199254740991))
        except (ValueError, AttributeError, TypeError):
            raise ValueError('Invalid mobile cursor') from None
    at = now()
    soon = at + timedelta(days=3)
    ascending = tab == 'closing_soon'
    candidates = []
    total = 0
    counts = {'opening': 0, 'favorite': 0, 'closing_soon': 0}
    source_counts = {}
    with db.transaction() as s:
        for model, tag in ((NTTender, 0), (Tender, 1)):
            base = model.source_id == 'nt_tenders' if tag == 0 else model.source_id != 'nt_tenders'
            selected = [base]
            if source != 'all':
                selected.append(model.source_id == source)
            expiry = func.coalesce(model.expires_at, model.closing_at)
            opened = and_(model.status == 'open', or_(expiry.is_(None), expiry > at))
            closing = and_(opened, model.closing_at > at, model.closing_at <= soon)
            favorite = _matches(model, tag == 0, keys)
            if summary_only:
                for name, count in s.execute(select(model.source_id, func.count()).where(base).group_by(model.source_id)):
                    source_counts[name] = int(count)
                result = s.execute(select(*(func.sum(case((pred, 1), else_=0))
                    for pred in (opened, favorite, closing))).where(*selected)).one()
                for name, value in zip(counts, result):
                    counts[name] += int(value or 0)
                continue
            if tab != 'all':
                selected.append({'opening': opened, 'favorite': favorite, 'closing_soon': closing}[tab])
            if fit_keys is not None:
                selected.append(_matches(model, tag == 0, fit_keys))
            if term:
                selected.append(or_(*(col.icontains(term, autoescape=True) for col in
                    (model.title, model.description, model.organisation, model.reference_no,
                     model.external_id, model.location, model.source_id, model.state, cast(model.categories, String)))))
            if boundary is None:
                total += s.scalar(select(func.count()).select_from(model).where(*selected)) or 0
            sort = model.closing_at if ascending else func.coalesce(model.published_at, model.first_seen_at)
            stmt = (select(model, SourceState.last_success_run_id, sort.label('sort_stamp'))
                    .outerjoin(SourceState, SourceState.id == model.source_id)
                    .options(defer(model.raw_payload), defer(model.documents), defer(model.location_details))
                    .where(*selected))
            if boundary is not None:
                stamp, key = boundary
                if ascending:
                    stmt = stmt.where(or_(sort > stamp, and_(sort == stamp, model.id > (key-tag)//2)))
                else:
                    stmt = stmt.where(or_(sort < stamp, and_(sort == stamp, model.id <= (key-tag-1)//2)))
            stmt = stmt.order_by(sort.asc() if ascending else sort.desc(), model.id.asc() if ascending else model.id.desc()).limit(limit+1)
            for row, last_success, stamp in s.execute(stmt):
                key = row.id * 2 + tag
                if not 0 < key <= 9007199254740991:
                    raise ValueError('Tender ID exceeds supported range')
                data = tender_dict(row, last_success is not None and row.last_seen_run_id == last_success, at=at)
                expires = row.expires_at or row.closing_at
                if data['status'] == 'open' and expires is not None and expires <= at:
                    data['status'] = 'closed'
                data.update(combined_id=key, storage='nt' if tag == 0 else 'shared')
                candidates.append((stamp, key, data))
    if summary_only:
        return dict(tab_counts=counts, source_counts=source_counts)
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=not ascending)
    page = candidates[:limit]
    more = len(candidates) > limit
    result = dict(results=[x[2] for x in page], count=len(page), has_more=more,
                  next_cursor=f'{page[-1][0].isoformat()}|{page[-1][1]}' if more else None)
    if boundary is None:
        result['total'] = total
    return result
