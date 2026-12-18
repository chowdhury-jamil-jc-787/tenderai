"""Persist all records, record source changes, and preserve manual site evidence."""
import logging
from sqlalchemy import select, update
from app.models import NTTender, NTTenderRevision, tender_model_for_source, MATCH_UNCLASSIFIED
from app.models_v2 import TenderRevision
from app.normalization import digest, iso
from app.services.filters import business_rejection_reason, location_rejection_reason
log = logging.getLogger(__name__)

HISTORY_FIELDS = ('title','description','organisation','country','state','location','categories',
    'published_at','closing_at','closing_date','expires_at','status','tender_url','documents',
    'specification_document_count','electrical_relevant','latitude','longitude','distance_km',
    'distance_min_km','distance_max_km','location_verified','location_precision','match_status','match_reason')
GEO_FIELDS = ('country','state','location','latitude','longitude','distance_km','distance_min_km',
              'distance_max_km','location_verified','location_precision','location_details')


def snapshot(row):
    return {key: iso(getattr(row, key)) if key in ('published_at','closing_at','closing_date','expires_at')
            else getattr(row,key) for key in HISTORY_FIELDS}


def record_revision(s, row, before, kind='source_update', actor_id=None):
    after = snapshot(row)
    changed = {key: {'before': before.get(key), 'after': val} for key,val in after.items() if before.get(key) != val}
    if changed:
        revision_model = NTTenderRevision if isinstance(row, NTTender) else TenderRevision
        s.add(revision_model(tender_id=row.id, kind=kind, changes=changed, actor_id=actor_id))


def persist(s,cfg,source_id,run_id,records,now, *, target=None):
    # Local import avoids module cycle (collector imports persist).
    from app.services.collector import _geographic_reason, _classification
    from app.services.lifecycle import release_cutoff
    model = target or tender_model_for_source(source_id)
    cutoff = release_cutoff(cfg, source_id, now)
    keys=list(records)
    stats={'new':0,'updated':0,'unchanged':0}
    for offset in range(0,len(keys),cfg.batch_size):
        batch=keys[offset:offset+cfg.batch_size]
        existing={r.identity_key:r for r in s.scalars(select(model).where(
            model.source_id==source_id,model.identity_key.in_(batch)).with_for_update())}
        new_rows=[]
        for key in batch:
            data=dict(records[key])
            prev=existing.get(key)
            # A rolling feed must not recreate yesterday's expired rows.
            # Existing favourites and saved overrides continue receiving updates.
            if prev is None and cutoff and data.get('published_at') and data['published_at'] < cutoff:
                stats['expired_skipped'] = stats.get('expired_skipped', 0) + 1
                continue
            if prev is not None:
                evidence = prev.location_details or {}
                incoming = data.get('location_details') or {}
                # Preserve explicit manual verification. For a transient cache miss,
                # keep previous measured evidence only for identical source inputs.
                keep = evidence.get('manual') or (prev.location_verified and
                    incoming.get('reason')=='location_enrichment_pending' and
                    evidence.get('input_key') and evidence.get('input_key')==incoming.get('input_key'))
                if keep:
                    for field in GEO_FIELDS:
                        data[field]=getattr(prev,field)
                    if evidence.get('manual') and cfg.base_latitude is not None and cfg.base_longitude is not None:
                        from app.services.location import haversine_km
                        if (evidence.get('base_latitude'), evidence.get('base_longitude')) != (cfg.base_latitude,cfg.base_longitude):
                            d=haversine_km(cfg.base_latitude,cfg.base_longitude,data['latitude'],data['longitude'])
                            data.update(distance_km=d,distance_min_km=d,distance_max_km=d)
                            evidence=dict(evidence,base_latitude=cfg.base_latitude,base_longitude=cfg.base_longitude,
                                          distance_km=d,distance_min_km=d,distance_max_km=d)
                            data['location_details']=evidence
                    reason=business_rejection_reason(data,cfg,now) or _geographic_reason(data,cfg,evidence)
                    data['match_reason']=reason
                    data['match_status']=_classification(reason) if not business_rejection_reason(data,cfg,now) else MATCH_UNCLASSIFIED
                data['content_hash']=digest({k:v for k,v in data.items() if k not in {'content_hash','raw_payload'}})
                # Compare normalized values; migration/manual edits may change the hash.
                before=snapshot(prev)
                if (prev.content_hash != data['content_hash']
                        or prev.specification_document_count != data['specification_document_count']
                        or prev.electrical_relevant != data['electrical_relevant']):
                    for field,value in data.items():
                        setattr(prev,field,value)
                    prev.updated_at=now
                    record_revision(s,prev,before)
                    stats['updated']+=1
                else:
                    if prev.raw_payload != data['raw_payload']:
                        prev.raw_payload=data['raw_payload']
                    stats['unchanged']+=1
                prev.last_seen_at=now
                prev.last_seen_run_id=run_id
            else:
                row=model(**data,source_id=source_id,first_seen_at=now,last_seen_at=now,updated_at=now,last_seen_run_id=run_id)
                s.add(row)
                new_rows.append(row)
                stats['new']+=1
        s.flush()
        for row in new_rows:
            record_revision(s,row,{},kind='created')
        log.info('Source %s staged %d/%d rows',source_id,offset+len(batch),len(keys))
    return stats
