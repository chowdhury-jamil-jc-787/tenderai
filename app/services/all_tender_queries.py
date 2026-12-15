"""Read all saved tender sources, independently of collection eligibility."""
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import defer

from app.models import NTTender, Tender, SourceState, now
from app.services.queries import bounded_int, tender_dict

# Keep the existing Flutter synthetic IDs: NT even, shared table odd.
# A combined ID is also a unique, stable descending pagination cursor.
MAX_CURSOR = 9007199254740991


def list_all_tenders(db, cfg, args):
    limit = bounded_int(args.get('limit', min(100, cfg.page_size)),
                        'limit', 1, cfg.page_size)
    cursor = (bounded_int(args['cursor'], 'cursor', 1, MAX_CURSOR)
              if args.get('cursor') else None)
    source = (args.get('source_id') or 'all').strip().lower()
    term = (args.get('q') or '').strip()
    if len(source) > 60 or len(term) > 200:
        raise ValueError('source_id must be <= 60 and q <= 200 characters')
    at = now()
    candidates = []
    source_counts = {}
    open_source_counts = {}
    with db.transaction() as s:
        for model, tag in ((NTTender, 0), (Tender, 1)):
            # Dedicated NT table is authoritative; ignore stale NT duplicates
            # in the legacy shared table. Other shared sources are included.
            conditions = [model.source_id == 'nt_tenders' if tag == 0
                          else model.source_id != 'nt_tenders']
            if source != 'all':
                conditions.append(model.source_id == source)
            if term:
                conditions.append(or_(*(col.icontains(term, autoescape=True)
                    for col in (model.title, model.description, model.organisation,
                                model.reference_no, model.external_id, model.location))))
            expiry = func.coalesce(model.expires_at, model.closing_at)
            open_condition = (model.status == 'open') & or_(expiry.is_(None), expiry > at)
            # Only the first page needs whole-result counts. Counts do not depend on cursor.
            if cursor is None:
                count_query = select(model.source_id, func.count(),
                    func.sum(case((open_condition, 1), else_=0))).where(*conditions).group_by(model.source_id)
                for source_id, count, open_count in s.execute(count_query):
                    source_counts[source_id] = int(count)
                    open_source_counts[source_id] = int(open_count or 0)
            stmt = (select(model, SourceState.last_success_run_id)
                    .outerjoin(SourceState, SourceState.id == model.source_id)
                    .options(defer(model.raw_payload), defer(model.documents), defer(model.location_details))
                    .where(*conditions))
            if cursor is not None:
                # 2 * id + tag < cursor, without arithmetic on indexed column.
                stmt = stmt.where(model.id <= (cursor - tag - 1) // 2)
            for row, last_success in s.execute(stmt.order_by(model.id.desc()).limit(limit + 1)):
                key = row.id * 2 + tag
                if not 0 < key <= MAX_CURSOR:
                    raise ValueError('Tender ID exceeds supported combined ID range')
                data = tender_dict(row, last_success is not None and
                                   row.last_seen_run_id == last_success, at=at)
                effective_expiry = row.expires_at or row.closing_at
                if data['status'] == 'open' and effective_expiry is not None and effective_expiry <= at:
                    data['status'] = 'closed'
                data['combined_id'] = key
                data['storage'] = 'nt' if tag == 0 else 'shared'
                candidates.append((key, data))
    candidates.sort(key=lambda item: item[0], reverse=True)
    more = len(candidates) > limit
    page = candidates[:limit]
    result = dict(count=len(page), has_more=more,
                  next_cursor=page[-1][0] if more else None,
                  results=[item[1] for item in page])
    if cursor is None:
        result.update(source_counts=source_counts, open_source_counts=open_source_counts,
                      total=sum(source_counts.values()))
    return result
