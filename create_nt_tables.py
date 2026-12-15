"""Add only NT tables to the configured database. No legacy data is moved or deleted."""
from sqlalchemy import inspect, select, func
from app.config import settings
from app.db import Database
from app.models import NTTender, NTTenderRevision, Tender


def create_nt_tables(db):
    with db.engine.begin() as connection:
        for model in (NTTender, NTTenderRevision):
            model.__table__.create(connection, checkfirst=True)
            inspector = inspect(connection)
            columns = {c['name'] for c in inspector.get_columns(model.__tablename__)}
            if not set(model.__table__.c.keys()).issubset(columns):
                raise ValueError('Existing NT table has an incompatible schema: '+model.__tablename__)
            if inspector.get_pk_constraint(model.__tablename__).get('constrained_columns') != ['id']:
                raise ValueError('Existing NT table has an incompatible primary key: '+model.__tablename__)
            if model is NTTender:
                unique = inspector.get_unique_constraints(model.__tablename__) + [i for i in inspector.get_indexes(model.__tablename__) if i.get('unique')]
                if not any(i.get('column_names') == ['source_id', 'identity_key'] for i in unique):
                    raise ValueError('NT table lacks the required unique identity key')
        legacy_count = connection.scalar(select(func.count()).select_from(Tender).where(Tender.source_id=='nt_tenders'))
    return legacy_count

if __name__ == '__main__':
    db = Database(settings())
    try:
        count = create_nt_tables(db)
        print('NT tables ready: ti_v1_nt_tenders, ti_v1_nt_tender_history')
        print(f'Legacy NT records in ti_v1_tenders: {count}. No existing records moved or deleted.')
    finally:
        db.engine.dispose()
