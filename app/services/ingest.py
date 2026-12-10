"""Batch lookups and writes, atomically committed by collector."""
import logging
from sqlalchemy import select, insert, update
from app.models import Tender
log=logging.getLogger(__name__)


def persist(s,cfg,source_id,run_id,records,now):
    keys=list(records)
    stats={'new':0,'updated':0,'unchanged':0}
    for offset in range(0,len(keys),cfg.batch_size):
        batch=keys[offset:offset+cfg.batch_size]
        existing={r.identity_key:r for r in s.execute(select(Tender.id,Tender.identity_key,Tender.content_hash,Tender.raw_payload)
                    .where(Tender.source_id==source_id,Tender.identity_key.in_(batch)))}
        new,changed,raw_changed,unchanged=[],[],[],[]
        for key in batch:
            data=records[key]
            prev=existing.get(key)
            if prev is None:
                new.append(dict(data,source_id=source_id,first_seen_at=now,last_seen_at=now,updated_at=now,last_seen_run_id=run_id))
                stats['new']+=1
            elif prev.content_hash!=data['content_hash']:
                changed.append(dict(data,id=prev.id,last_seen_at=now,updated_at=now,last_seen_run_id=run_id))
                stats['updated']+=1
            else:
                unchanged.append(prev.id)
                if prev.raw_payload!=data['raw_payload']:
                    raw_changed.append({'id':prev.id,'raw_payload':data['raw_payload']})
                stats['unchanged']+=1
        if new:
            s.execute(insert(Tender),new)
        if changed:
            s.execute(update(Tender),changed)
        if raw_changed:
            s.execute(update(Tender),raw_changed)
        if unchanged:
            s.execute(update(Tender).where(Tender.id.in_(unchanged)).values(last_seen_at=now,last_seen_run_id=run_id))
        log.info('Source %s staged %d/%d rows (new=%d updated=%d unchanged=%d)',source_id,offset+len(batch),len(keys),stats['new'],stats['updated'],stats['unchanged'])
    return stats
