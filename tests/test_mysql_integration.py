"""Run against a disposable MySQL database in CI only, never production."""
import os
from dataclasses import replace
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy import inspect, select
from app.db import Database, Base
from app.models import Tender
from app.models_v2 import User
from app.services import collector, accounts, queries
from test_v2 import raw, Feed


def test_mysql_additive_upgrade_and_auth(cfg):
    value=os.getenv('TEST_MYSQL_URL')
    if not value: pytest.skip('Disposable MySQL CI service is not configured')
    url=make_url(value)
    if url.get_backend_name()!='mysql' or url.database!='tender_test' or url.host not in ('127.0.0.1','localhost'):
        pytest.fail('Integration DB must be a local disposable tender_test database')
    cfg=replace(cfg,database_url=url)
    db=Database(cfg)
    try:
        # The production failure was a legacy index-byte limit. Reproduce the
        # stricter format for the users table instead of testing only DYNAMIC.
        opts = User.__table__.dialect_options['mysql']
        previous = {key: opts.get(key) for key in ('row_format', 'charset')}
        try:
            opts['row_format'] = 'COMPACT'
            opts['charset'] = 'utf8mb4'
            with db.engine.begin() as connection:
                User.__table__.create(connection, checkfirst=True)
        finally:
            for key, value in previous.items():
                if value is None:
                    opts.pop(key, None)
                else:
                    opts[key] = value
        db.initialize(); collector.sync_sources(db,cfg)
        assert db.schema_status()['schema'] == 'ready'
        assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(specification_document_count=2)]))['status']=='succeeded'
        saved=queries.list_tenders(db,cfg,{})['results'][0]['id']
        with db.engine.begin() as connection:
            connection.exec_driver_sql('ALTER TABLE ti_v1_tenders DROP COLUMN specification_document_count')
            connection.exec_driver_sql('ALTER TABLE ti_v1_sources DROP COLUMN feed_etag')
            for table in ('ti_v1_tenders','ti_v1_nt_tenders'):
                for col in ('distance_to_cbd_km','driving_duration_to_cbd_minutes',
                            'route_to_cbd_input_hash','route_to_cbd_calculated_at'):
                    connection.exec_driver_sql(f'ALTER TABLE {table} DROP COLUMN {col}')
        db.initialize(); db.initialize()
        assert db.schema_status()['schema'] == 'ready'
        assert queries.tender_detail(db,saved)['id']==saved
        assert 'specification_document_count' in {c['name'] for c in inspect(db.engine).get_columns('ti_v1_tenders')}
        assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(specification_document_count=2)]))['status']=='succeeded'
        assert queries.list_tenders(db,cfg,{'category':'Electrical'})['count']==1
        with db.transaction() as s: accounts.new_user(s,'mysql-fixture@example.com','Fixture','secure-test-passphrase','viewer')
        pair=accounts.login(db,'mysql-fixture@example.com','secure-test-passphrase')
        assert accounts.authenticate(db,pair['access_token'])['role']=='viewer'
        rotated=accounts.refresh(db,pair['refresh_token']); assert accounts.authenticate(db,rotated['access_token'])
        from app.services import opportunities as o
        with db.transaction() as s:
            editor=accounts.new_user(s,'mysql-estimator@example.com','Estimator','secure-test-passphrase','estimator')['id']
        edited=o.edit(db,cfg,saved,editor,0,{'title':'Verified manual project','fit_with':'TEC','status':'open'},[])
        item=o.transition(db,cfg,saved,editor,edited['version'],'favourite')
        assert item['workflow']=='favourite'
        assert o.dashboard(db,cfg,{'tab':'favourite','q':'Verified manual project'})['count']==1
        assert o.dashboard(db,cfg,{'tab':'closing_soon','period':'above','limit':'1'})['count']==1
        assert collector.collect(db,cfg,'vendorpanel',adapter=Feed([raw(title='Electrical amendment')]))['status']=='succeeded'
        from app.services.paged_tender_queries import mobile_page
        filtered = {'tab':'favorite','q':'Verified manual','fit_with':'TEC'}
        assert mobile_page(db,cfg,filtered,user_id=editor)['results'][0]['opportunity_id']==saved
        summary = mobile_page(db,cfg,dict(filtered,summary_only=True),user_id=editor)
        assert summary['tab_counts']['favorite']==summary['source_counts']['vendorpanel']==1
        assert o.details(db,cfg,saved)['title']=='Verified manual project'
        assert o.details(db,cfg,saved)['fetched_values']['title']=='Electrical amendment'
        assert db.schema_status()['expected_tables']==18
    finally:
        # This URL is guarded above; it is the isolated CI test database only.
        Base.metadata.drop_all(db.engine); db.engine.dispose()
