"""Daily scheduling, NT identity migration and release-date retention.

All stored timestamps are naive UTC. Day boundaries use the source's local
calendar. A collection lock and a second due check prevent worker races.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, delete, or_, and_, exists
from app.models import Tender, NTTender, NTTenderRevision, now
from app.models_v2 import (Favourite, Opportunity, TenderRevision, TenderSupplement,
                           AppSetting, AuditLog)

DHAKA = ZoneInfo('Asia/Dhaka')


def daily_start(at):
    local = at.replace(tzinfo=timezone.utc).astimezone(DHAKA)
    return local.replace(hour=14, minute=0, second=0, microsecond=0).astimezone(
        timezone.utc).replace(tzinfo=None)


def release_cutoff(cfg, source_id, at):
    if not cfg.retention_days or source_id in (
        'manual',
        'qld_tenders'
    ):
        return None
    source = cfg.sources.get(source_id)
    if not source:
        return None
    zone = ZoneInfo(source.timezone)
    today = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
    return datetime.combine(today - timedelta(days=cfg.retention_days), time.min,
                            zone).astimezone(timezone.utc).replace(tzinfo=None)


def link_nt(db, cfg):
    """Create missing workflow identities, preserving all existing shared IDs."""
    if not cfg.nt_workflow or 'nt_tenders' not in cfg.sources:
        return 0
    from app.services.ingest import record_revision
    last = count = 0
    while True:
        with db.transaction() as s:
            rows = list(s.scalars(select(NTTender).where(
                NTTender.source_id == 'nt_tenders', NTTender.id > last,
                ~exists(select(Tender.id).where(Tender.source_id == NTTender.source_id,
                                                Tender.identity_key == NTTender.identity_key))
            ).order_by(NTTender.id).limit(cfg.batch_size)))
            if not rows:
                return count
            copies = [Tender(**{c.name: getattr(t, c.name) for c in Tender.__table__.columns
                                if c.name != 'id'}) for t in rows]
            s.add_all(copies)
            s.flush()
            for row in copies:
                record_revision(s, row, {}, kind='nt_link')
            last = rows[-1].id
            count += len(rows)


def clean(db, cfg, *, apply=False, at=None):
    """Preview or expire unfavourited fetched records. Never guess release dates."""
    at = at or now()
    totals = {}
    if not cfg.retention_days:
        return dict(enabled=False, count=0, by_source={}, applied=False)
    from app.services.opportunities import settings
    with db.transaction() as s:
        zone = ZoneInfo(settings(s).value['timezone'])
    local_day = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
    override_cutoff = datetime.combine(local_day - timedelta(days=cfg.retention_days),
                                       time.min, zone).astimezone(timezone.utc).replace(tzinfo=None)
    for source in cfg.sources:
        cutoff = release_cutoff(cfg, source, at)
        if not cutoff or (source == 'nt_tenders' and not cfg.nt_workflow):
            continue
        last = 0
        totals[source] = 0
        while True:
            with db.transaction() as s:
                # Lock parents first, just like edit/favourite operations. Recheck
                # protections after locking. No unbounded loads of raw payloads.
                stmt = select(Tender.id, Tender.identity_key).where(
                    Tender.id > last, Tender.source_id == source,
                    or_(Tender.published_at < cutoff,
                        exists(select(Opportunity.tender_id).where(
                            Opportunity.tender_id == Tender.id,
                            Opportunity.opening_override < override_cutoff)))
                ).order_by(Tender.id).limit(min(cfg.batch_size, 250))
                rows = s.execute(stmt.with_for_update() if apply else stmt).all()
                if not rows:
                    break
                last = rows[-1].id
                ids = [r.id for r in rows]
                expired = select(Tender.id).outerjoin(
                    Opportunity, Opportunity.tender_id == Tender.id).where(
                    Tender.id.in_(ids),
                    or_(Opportunity.opening_override < override_cutoff,
                        and_(Opportunity.opening_override.is_(None), Tender.published_at < cutoff)),
                    or_(Opportunity.workflow.is_(None), Opportunity.workflow != 'favourite'),
                    ~exists(select(Favourite.tender_id).where(Favourite.tender_id == Tender.id)))
                eligible = set(s.scalars(expired))
                totals[source] += len(eligible)
                if not apply or not eligible:
                    continue
                if source == 'nt_tenders':
                    keys = [r.identity_key for r in rows if r.id in eligible]
                    nt_ids = list(s.scalars(select(NTTender.id).where(
                        NTTender.source_id == source, NTTender.identity_key.in_(keys)).with_for_update()))
                    if nt_ids:
                        s.execute(delete(NTTenderRevision).where(NTTenderRevision.tender_id.in_(nt_ids)))
                        s.execute(delete(NTTender).where(NTTender.id.in_(nt_ids)))
                for model in (TenderSupplement, TenderRevision, Opportunity):
                    s.execute(delete(model).where(model.tender_id.in_(eligible)))
                s.execute(delete(Tender).where(Tender.id.in_(eligible)))
                s.add(AuditLog(action='tender.retention', details={
                    'source_id': source, 'cutoff_utc': cutoff.isoformat(), 'ids': sorted(eligible)}))
    return dict(enabled=True, days=cfg.retention_days, applied=apply,
                count=sum(totals.values()), by_source=totals)


def daily_cleanup(db, cfg, *, at=None):
    at = at or now()
    start = daily_start(at)
    if at < start or not cfg.retention_days:
        return None
    marker = 'retention_last_completed'
    with db.transaction() as s:
        previous = s.get(AppSetting, marker)
        if previous and previous.value.get('day') == start.isoformat():
            return None
    result = clean(db, cfg, apply=True, at=at)
    with db.transaction() as s:
        s.merge(AppSetting(key=marker, value={'day': start.isoformat(), 'count': result['count']}))
    return result
