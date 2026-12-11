"""Regression coverage for legacy MySQL key limits and interrupted V2 init."""
import pytest
from sqlalchemy import inspect, select, String, UniqueConstraint, PrimaryKeyConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable
from app.db import Base, Database
from app.models_v2 import User, email_identity
from app.services import accounts


def test_mysql_utf8mb4_index_budget():
    # A COMPACT/REDUNDANT InnoDB index has a 767-byte key limit. Check every
    # declared index and key, not only the account index which caused 1071.
    def size(columns, prefixes=None):
        prefixes = prefixes or {}
        return sum((prefixes.get(c.name, c.type.length) * 4)
                   if isinstance(c.type, String) else 8 for c in columns)
    for table in Base.metadata.sorted_tables:
        for constraint in table.constraints:
            if isinstance(constraint, (UniqueConstraint, PrimaryKeyConstraint)):
                assert size(constraint.columns) <= 767, (table.name, constraint.name)
        for index in table.indexes:
            prefix = index.dialect_options['mysql'].get('length')
            if isinstance(prefix, int):
                prefix = {col.name: prefix for col in index.columns}
            assert size(index.columns, prefix) <= 767, (table.name, index.name)
    ddl = str(CreateTable(User.__table__).compile(dialect=mysql.dialect()))
    assert 'email VARCHAR(254) NOT NULL' in ddl
    assert 'email_hash VARCHAR(64) NOT NULL' in ddl
    assert 'UNIQUE (email)' not in ddl
    index = next(i for i in User.__table__.indexes if i.name == 'uq_v2_user_email_hash')
    assert 'CREATE UNIQUE INDEX' in str(CreateIndex(index).compile(dialect=mysql.dialect()))


def test_full_email_identity_not_a_prefix(db):
    # Different long addresses with a shared prefix must remain distinct.
    # Use multi-byte characters as well as mixed case.
    prefix = 'a' * 64 + '@' + 'b' * 63 + '.' + 'c' * 63 + '.' + 'd' * 18
    first, second = prefix + 'one.example', prefix + 'two.example'
    assert len(first) <= 254 and first[:191] == second[:191]
    for email in (first, second, 'jos\u00e9@example.com'):
        with db.transaction() as s:
            accounts.new_user(s, email, 'Schema Test', 'secure-test-passphrase', 'viewer')
    with pytest.raises(accounts.AccountError) as error:
        with db.transaction() as s:
            accounts.new_user(s, first.upper(), 'Duplicate', 'secure-test-passphrase', 'viewer')
    assert error.value.status == 409
    for email in (first.upper(), second, 'JOS\u00c9@example.com'):
        result = accounts.login(db, email, 'secure-test-passphrase')
        assert result['user']['email'] == email.casefold()
    assert db.schema_status()['schema'] == 'ready'


def test_resume_partial_v2_schema_preserves_user(cfg):
    db = Database(cfg)
    try:
        assert db.schema_status()['schema'] == 'incomplete'
        # Reproduce an older V2 users table without the new identity column.
        with db.engine.begin() as c:
            c.exec_driver_sql('''CREATE TABLE ti_v1_users (
                id INTEGER PRIMARY KEY, email VARCHAR(254) NOT NULL UNIQUE,
                name VARCHAR(120) NOT NULL, password_hash VARCHAR(512) NOT NULL,
                role VARCHAR(32) NOT NULL, active BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)''')
            c.exec_driver_sql('''INSERT INTO ti_v1_users
                (id,email,name,password_hash,role,active,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?)''', (41, 'Legacy@Example.com', 'Legacy User',
                accounts.PH.hash('secure-test-passphrase'), 'super_admin', True,
                '2026-01-01 00:00:00', '2026-01-01 00:00:00'))
        assert 'email_hash' in db.schema_status()['missing_columns']['ti_v1_users']
        db.initialize()
        db.initialize()
        assert db.schema_status()['schema'] == 'ready'
        with db.transaction() as s:
            user = s.get(User, 41)
            assert user.email == 'Legacy@Example.com'
            assert user.email_hash == email_identity(user.email)
            assert user.updated_at.year == 2026 and user.updated_at.month == 1
        assert accounts.login(db, 'legacy@example.com', 'secure-test-passphrase')['user']['id'] == 41
        with pytest.raises(accounts.AccountError):
            with db.transaction() as s:
                accounts.new_user(s, 'legacy@example.com', 'Duplicate', 'secure-test-passphrase', 'viewer')
    finally:
        db.engine.dispose()
