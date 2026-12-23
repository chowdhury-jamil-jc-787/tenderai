"""Short DB transactions serialize collection batches with site refresh slices.

A process can exit without releasing its token. The next process can recover
after the lease expires. A nested single-source collect renews the batch lease.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic, sleep, time
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.errors import BusyError
from app.models_v2 import AppSetting

KEY = 'tender_collection_phase_v1'
_owner = ContextVar('collection_owner', default=None)


def _locked(session):
    if session.get_bind().dialect.name == 'sqlite':
        session.connection().exec_driver_sql('BEGIN IMMEDIATE')
    return session.scalar(select(AppSetting).where(AppSetting.key == KEY).with_for_update())


def _try(db, token, phase, ttl, *, renew=False):
    try:
        with db.transaction() as session:
            row = _locked(session)
            stamp = int(time())
            state = row.value if row else {}
            if renew and state.get('token') != token:
                raise BusyError('Collection lease lost. Retry after the current batch.')
            if state.get('until', 0) > stamp and state.get('token') != token:
                return state['phase']
            if row is None:
                row = AppSetting(key=KEY)
                session.add(row)
            row.value = dict(phase=phase, token=token, until=stamp+ttl)
        return None
    except IntegrityError:
        # Another process initialized the lock on the same tick.
        if renew:
            raise
        return 'initializing'


def _release(db, token):
    with db.transaction() as session:
        row = _locked(session)
        if row and row.value.get('token') == token:
            row.value = {}


@contextmanager
def stage(db, cfg, *, refresh=False):
    if not cfg.enrich_after_fetch:
        yield True
        return
    owner = _owner.get()
    if owner and owner[0] is db and not refresh and owner[1] == 'fetching':
        _try(db, owner[2], 'fetching', cfg.lease_seconds, renew=True)
        yield True
        return
    phase = 'enriching' if refresh else 'fetching'
    ttl = max(120, cfg.fetch_budget+60) if refresh else cfg.lease_seconds
    token = uuid4().hex
    deadline = monotonic()+45
    while True:
        busy = _try(db, token, phase, ttl)
        if busy is None:
            break
        if refresh:
            yield False
            return
        if busy == 'fetching' or monotonic() >= deadline:
            raise BusyError('Tender processing is busy. Retry when the current batch finishes.')
        sleep(0.5)
    handle = _owner.set((db,phase,token))
    try:
        yield True
    finally:
        _owner.reset(handle)
        _release(db, token)


def current(session):
    row = session.get(AppSetting, KEY)
    if row and row.value.get('until',0) > time():
        return row.value.get('phase','idle')
    return 'idle'
