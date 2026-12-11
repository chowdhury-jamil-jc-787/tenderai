"""Cache project-site resolution across worker runs; never substitute buyer addresses."""
from datetime import timedelta
from sqlalchemy import select
from app.models_v2 import LocationCache
from app.models import now
from app.normalization import digest


def key_for(source, cfg, record):
    # Changing the base or resolver version invalidates old measurements.
    return digest(['nsw-project-site-v2', source.id, record['identity_key'],
        record['title'], record['description'], record.get('location'), record.get('state'),
        cfg.base_address, cfg.base_latitude, cfg.base_longitude])


def load(db, keys):
    if db is None:
        return {}
    result = {}
    with db.transaction() as s:
        keys = list(keys)
        for i in range(0, len(keys), 250):
            result.update({r.key: r.result for r in s.scalars(select(LocationCache).where(
                LocationCache.key.in_(keys[i:i+250]), LocationCache.expires_at > now()))})
    return result


def save(db, values):
    if db is None or not values:
        return
    with db.transaction() as s:
        for key, match in values.items():
            row = s.get(LocationCache, key)
            expires = now()+timedelta(days=30 if match.get('verified') else 1)
            if row is None:
                s.add(LocationCache(key=key, result=match, expires_at=expires))
            else:
                row.result, row.expires_at = match, expires
