"""Read NT records only, with no NSW/CBD restriction or upstream requests."""
from sqlalchemy import select, or_
from app.errors import NotFound
from app.models import NTTender, SourceState, now
from app.services.queries import pagination, boolean, tender_dict


def list_nt_tenders(db, cfg, args):
    limit, cursor = pagination(args, cfg)
    current_only = boolean(args.get('current_only', 'false'), 'current_only')
    term = (args.get('q') or '').strip()
    if len(term) > 200:
        raise ValueError('q must not exceed 200 characters')
    at = now()
    with db.transaction() as s:
        state = s.get(SourceState, 'nt_tenders')
        latest = state.last_success_run_id if state else None
        stmt = select(NTTender)
        if current_only:
            stmt = stmt.where(NTTender.last_seen_run_id == latest, NTTender.status == 'open',
                              or_(NTTender.expires_at.is_(None), NTTender.expires_at > at))
        if term:
            stmt = stmt.where(or_(*(col.icontains(term, autoescape=True) for col in (
                NTTender.title, NTTender.description, NTTender.organisation, NTTender.reference_no, NTTender.external_id))))
        if cursor:
            stmt = stmt.where(NTTender.id < cursor)
        rows = list(s.scalars(stmt.order_by(NTTender.id.desc()).limit(limit+1)))
        more = len(rows) > limit
        rows = rows[:limit]
        return dict(count=len(rows), has_more=more, next_cursor=rows[-1].id if more else None,
                    results=[tender_dict(row, row.last_seen_run_id == latest, at=at) for row in rows])


def nt_tender_detail(db, tender_id):
    with db.transaction() as s:
        row = s.get(NTTender, tender_id)
        if row is None:
            raise NotFound('NT tender not found')
        source = s.get(SourceState, 'nt_tenders')
        return tender_dict(row, bool(source and row.last_seen_run_id == source.last_success_run_id), detail=True)
