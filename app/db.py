"""Database connections, transactions and additive V1 schema migrations."""

import logging
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect, select, update, func, String
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.exc import DBAPIError
from app.errors import safe_error
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateColumn


log = logging.getLogger(__name__)


# =========================================================
# LOCATION SCHEMA MIGRATION
# =========================================================

LOCATION_COLUMNS = (
    'latitude',
    'longitude',
    'distance_km',
    'distance_min_km',
    'distance_max_km',
    'location_verified',
    'location_precision',
    'location_details',
)


# =========================================================
# CLASSIFICATION SCHEMA MIGRATION
# =========================================================

MATCH_COLUMNS = (
    'match_status',
    'match_reason',
)

MATCH_INDEX = 'ix_v1_tender_match_id'
USERNAME_INDEX = 'uq_v2_user_username'


# =========================================================
# SQLALCHEMY BASE
# =========================================================

class Base(DeclarativeBase):
    pass


# =========================================================
# DATABASE CONNECTION MANAGER
# =========================================================

class Database:

    def __init__(self, cfg):

        options = {
            'pool_pre_ping': True,
            'hide_parameters': True,
        }

        # -------------------------------------------------
        # MySQL connection configuration
        # -------------------------------------------------

        if cfg.database_url.get_backend_name() == 'mysql':

            options.update(
                pool_size=cfg.pool_size,
                max_overflow=cfg.max_overflow,
                pool_recycle=cfg.pool_recycle,
                pool_timeout=cfg.pool_timeout,
                pool_use_lifo=True,
                isolation_level='READ COMMITTED',

                connect_args={
                    'connect_timeout': cfg.db_connect_timeout,
                    'read_timeout': cfg.db_read_timeout,
                    'write_timeout': cfg.db_read_timeout,

                    'init_command': (
                        'SET SESSION innodb_lock_wait_timeout = '
                        f'{cfg.db_lock_timeout}'
                    ),
                },
            )

        # -------------------------------------------------
        # SQLite test database configuration
        # -------------------------------------------------

        elif cfg.database_url.database in (
            None,
            '',
            ':memory:',
        ):

            options.update(
                poolclass=StaticPool,
                connect_args={
                    'check_same_thread': False
                },
            )

        self.engine = create_engine(
            cfg.database_url,
            **options
        )

        self.factory = sessionmaker(
            self.engine,
            expire_on_commit=False
        )

    # =====================================================
    # DATABASE TRANSACTIONS
    # =====================================================

    @contextmanager
    def transaction(self):

        with self.factory.begin() as session:
            yield session

    # =====================================================
    # REUSABLE ADDITIVE SCHEMA MIGRATION
    # =====================================================

    @staticmethod
    def _add_missing_columns(
        connection,
        table,
        columns,
        label
    ):
        """
        Add only explicitly declared migration columns.

        Existing records, columns, constraints and indexes
        are preserved.
        """

        existing = {
            column['name']
            for column in inspect(connection).get_columns(
                table.name
            )
        }

        missing = [
            name
            for name in columns
            if name not in existing
        ]

        # No migration required.

        if not missing:

            log.info(
                '%s schema already up to date',
                label
            )

            return

        # Generate SQL from SQLAlchemy model definitions.

        dialect = connection.dialect

        table_sql = (
            dialect.identifier_preparer.format_table(table)
        )

        definitions = [
            str(
                CreateColumn(
                    table.c[name]
                ).compile(
                    dialect=dialect
                )
            )
            for name in missing
        ]

        log.info(
            'Adding missing %s columns: %s',
            label.lower(),
            ', '.join(missing)
        )

        # -------------------------------------------------
        # MySQL / MariaDB migration
        # -------------------------------------------------

        if dialect.name in {'mysql', 'mariadb'}:

            clauses = ', '.join(
                f'ADD COLUMN {ddl}'
                for ddl in definitions
            )

            connection.exec_driver_sql(
                f'ALTER TABLE {table_sql} {clauses}'
            )

        # -------------------------------------------------
        # SQLite migration
        # -------------------------------------------------

        elif dialect.name == 'sqlite':

            for ddl in definitions:

                connection.exec_driver_sql(
                    f'ALTER TABLE {table_sql} ADD COLUMN {ddl}'
                )

        else:

            raise ValueError(
                'Unsupported database for schema migration'
            )

        # -------------------------------------------------
        # Verify migration result
        # -------------------------------------------------

        actual = {
            column['name']
            for column in inspect(connection).get_columns(
                table.name
            )
        }

        remaining = set(columns) - actual

        if remaining:

            raise ValueError(
                f'{label} migration incomplete: '
                + ', '.join(sorted(remaining))
            )

        log.info(
            '%s migration completed; %d columns added',
            label,
            len(missing)
        )

    # =====================================================
    # LOCATION SCHEMA MIGRATION
    # =====================================================

    @staticmethod
    def _migrate_location_columns(connection, table):

        Database._add_missing_columns(
            connection,
            table,
            LOCATION_COLUMNS,
            'Location'
        )

    # =====================================================
    # CLASSIFICATION SCHEMA MIGRATION
    # =====================================================

    @staticmethod
    def _migrate_match_columns(connection, table):

        Database._add_missing_columns(
            connection,
            table,
            MATCH_COLUMNS,
            'Classification'
        )

    # =====================================================
    # CLASSIFICATION INDEX MIGRATION
    # =====================================================

    @staticmethod
    def _ensure_match_index(connection, table, index):

        # create_all does not automatically add new
        # indexes to an existing table.

        existing = {
            item['name']: item
            for item in inspect(connection).get_indexes(
                table.name
            )
        }

        if index.name not in existing:

            index.create(
                connection,
                checkfirst=True
            )

            log.info(
                'Created classification index: %s',
                index.name
            )

        else:

            log.info(
                'Classification index already exists: %s',
                index.name
            )

        # Verify index exists and uses the correct columns.

        actual = {
            item['name']: item
            for item in inspect(connection).get_indexes(
                table.name
            )
        }.get(index.name)

        if (
            actual is None
            or actual.get('column_names') != [
                'match_status',
                'id'
            ]
            or actual.get('unique')
        ):

            raise ValueError(
                'Classification index missing '
                'or has an unexpected definition'
            )

    @staticmethod
    def _migrate_user_email_hash(connection, table):
        """Resume a partially completed upgrade without deleting user accounts.

        On a fresh install the full email is not indexed. On an existing V2
        install preserve old rows, IDs and foreign keys, and add the new key.
        """
        from app.models_v2 import email_identity

        columns = {c['name']: c for c in inspect(connection).get_columns(table.name)}
        table_sql = connection.dialect.identifier_preparer.format_table(table)
        if 'email_hash' not in columns:
            # Add nullable first, so existing accounts survive the migration.
            connection.exec_driver_sql(
                f'ALTER TABLE {table_sql} ADD COLUMN email_hash VARCHAR(64) NULL'
            )
        while True:
            rows = connection.execute(
                select(table.c.id, table.c.email).where(table.c.email_hash.is_(None))
                .order_by(table.c.id).limit(250)
            ).all()
            if not rows:
                break
            for uid, email in rows:
                connection.execute(update(table).where(table.c.id == uid).values(
                    email_hash=email_identity(email), updated_at=table.c.updated_at))

        # Do not merge accounts if a manually modified database contains
        # duplicate normalized addresses. An operator must resolve them.
        duplicate = connection.execute(select(table.c.email_hash).group_by(
            table.c.email_hash).having(func.count() > 1).limit(1)).first()
        if duplicate is not None:
            raise ValueError('Duplicate normalized user emails; resolve duplicates before init')

        index = next(idx for idx in table.indexes if idx.name == 'uq_v2_user_email_hash')
        existing = {i['name']: i for i in inspect(connection).get_indexes(table.name)}
        if index.name not in existing:
            index.create(connection, checkfirst=True)
        actual = {i['name']: i for i in inspect(connection).get_indexes(table.name)}.get(index.name)
        if not actual or actual.get('column_names') != ['email_hash'] or not actual.get('unique'):
            raise ValueError('Unexpected user email hash index; check database schema')

        column = next(c for c in inspect(connection).get_columns(table.name) if c['name'] == 'email_hash')
        if column.get('nullable') and connection.dialect.name in ('mysql', 'mariadb'):
            connection.exec_driver_sql(
                f'ALTER TABLE {table_sql} MODIFY COLUMN email_hash VARCHAR(64) NOT NULL'
            )
        elif column.get('nullable') and connection.dialect.name == 'sqlite':
            # SQLite cannot add NOT NULL to an existing column in place.
            # Keep legacy test/dev data and enforce the same rule with triggers.
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS ti_v2_email_hash_insert
                BEFORE INSERT ON {table_sql} WHEN NEW.email_hash IS NULL
                BEGIN SELECT RAISE(ABORT, 'email_hash required'); END""")
            connection.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS ti_v2_email_hash_update
                BEFORE UPDATE OF email_hash ON {table_sql} WHEN NEW.email_hash IS NULL
                BEGIN SELECT RAISE(ABORT, 'email_hash required'); END""")
        log.info('User identity schema ready')

    @staticmethod
    def _username_key_present(inspector, table_name):
        """Recognize the existing unique key regardless of its name.

        A partial index could leave some usernames unconstrained. A unique
        key over several columns is insufficient for username identity.
        """
        indexes = inspector.get_indexes(table_name)
        partial = set()
        for item in indexes:
            options = item.get('dialect_options') or {}
            is_partial = any(
                key.endswith('_where') and value is not None
                for key, value in options.items()
            )
            if is_partial:
                partial.add(item.get('name'))
            elif item.get('unique') and item.get('column_names') == ['username']:
                return True

        # SQLite and some other dialects report inline UNIQUE constraints
        # separately. Reuse them without creating another index.
        return any(
            item.get('column_names') == ['username']
            and item.get('name') not in partial
            and item.get('duplicates_index') not in partial
            for item in inspector.get_unique_constraints(table_name)
        )

    @staticmethod
    def _migrate_user_username(connection, table):
        """Reuse existing usernames and ensure unambiguous account identity.

        Older project copies can lack the column even when production has it.
        Only add a column when absent. Never rewrite the existing column
        definition, passwords, user IDs, names, emails or username values.
        """
        Database._add_missing_columns(connection, table, ('username',), 'User username')
        inspector = inspect(connection)
        column = next(c for c in inspector.get_columns(table.name)
                      if c['name'] == 'username')
        if not isinstance(column['type'], String):
            raise ValueError('Existing username column must be a text type; review the user schema')

        # Check identity using the same case-insensitive comparison as login.
        # Do not select or log the conflicting names or account details.
        duplicate = connection.execute(
            select(func.count()).select_from(table)
            .where(table.c.username.is_not(None))
            .group_by(func.lower(table.c.username))
            .having(func.count() > 1).limit(1)
        ).first()
        if duplicate is not None:
            raise ValueError('Duplicate case-insensitive usernames; resolve conflicts before init')

        if not Database._username_key_present(inspector, table.name):
            used_names = {item.get('name') for item in inspector.get_indexes(table.name)}
            used_names.update(item.get('name') for item in inspector.get_unique_constraints(table.name))
            if USERNAME_INDEX in used_names:
                raise ValueError('Existing username index has an unexpected definition; review the user schema')
            preparer = connection.dialect.identifier_preparer
            table_sql = preparer.format_table(table)
            index_sql = preparer.quote(USERNAME_INDEX)
            column_sql = preparer.quote('username')
            try:
                connection.exec_driver_sql(
                    f'CREATE UNIQUE INDEX {index_sql} ON {table_sql} ({column_sql})'
                )
            except DBAPIError as exc:
                raise ValueError(f'Unable to create username unique index: {safe_error(exc)}') from None

        if not Database._username_key_present(inspect(connection), table.name):
            raise ValueError('Username unique key missing after init')

        # Existing column definitions are operator-owned. Report potential
        # limits without narrowing, rebuilding or overwriting them.
        length = getattr(column['type'], 'length', None)
        if length is not None and length < table.c.username.type.length:
            log.warning('Existing username column length is %d; user management must respect it', length)
        if not column.get('nullable', True):
            log.info('Existing username column requires a value for new accounts')
        log.info('User username schema ready')

    def schema_status(self):
        """Read-only report; safe even after a partial initialization."""
        from app import models, models_v2  # register all required tables

        with self.engine.connect() as connection:
            inspector = inspect(connection)
            missing_tables, missing_columns, missing_indexes = [], {}, {}
            present = []
            username_column = {'present': False, 'max_length': None,
                               'nullable': None, 'unique': False}
            for table in Base.metadata.sorted_tables:
                if not inspector.has_table(table.name):
                    missing_tables.append(table.name)
                    continue
                present.append(table.name)
                actual_columns = {column['name']: column for column in inspector.get_columns(table.name)}
                actual = set(actual_columns)
                missing = sorted(set(table.c.keys()) - actual)
                if missing:
                    missing_columns[table.name] = missing
                indexes = {index['name']: index for index in inspector.get_indexes(table.name)}
                invalid = []
                for index in table.indexes:
                    found = indexes.get(index.name)
                    if not found or found.get('column_names') != list(index.columns.keys()) or bool(found.get('unique')) != bool(index.unique):
                        invalid.append(index.name)
                if table is models_v2.User.__table__ and 'username' in actual_columns:
                    column = actual_columns['username']
                    username_column = {
                        'present': True,
                        'max_length': getattr(column['type'], 'length', None),
                        'nullable': column.get('nullable'),
                        'unique': self._username_key_present(inspector, table.name),
                    }
                    if not username_column['unique']:
                        invalid.append(USERNAME_INDEX)
                if invalid:
                    missing_indexes[table.name] = sorted(invalid)
            ready = not (missing_tables or missing_columns or missing_indexes)
            return {
                'schema': 'ready' if ready else 'incomplete',
                'expected_tables': len(Base.metadata.tables),
                'present_tables': len(present),
                'tables': sorted(present),
                'missing_tables': sorted(missing_tables),
                'missing_columns': missing_columns,
                'missing_or_invalid_indexes': missing_indexes,
                'username_column': username_column,
            }

    # =====================================================
    # DATABASE INITIALIZATION
    # =====================================================

    def initialize(self):

        from app import models, models_v2  # register all tables before migration
        from app.models import Tender, SourceState, tender_model_for_source

        table = Tender.__table__
        route_columns = getattr(models, 'WORKSITE_ROUTE_COLUMNS', ())
        if not route_columns or not hasattr(models, 'NTTender'):
            raise ValueError('Update app/models.py before running init')

        # Both models use TenderColumns. Check the migration contract before
        # issuing any DDL, including when one table is already up to date.
        tender_tables = (table, models.NTTender.__table__)
        required = LOCATION_COLUMNS + MATCH_COLUMNS + route_columns
        for target in tender_tables:
            missing = set(required).difference(target.c.keys())
            if missing:
                raise ValueError(
                    f'Update app/models.py before running init. '
                    f'{target.name} lacks {", ".join(sorted(missing))}'
                )
            if any(not target.c[name].nullable for name in route_columns):
                raise ValueError('Worksite and route migration columns must be nullable')

        # Find the new classification index.

        index = next(
            (
                idx
                for idx in table.indexes
                if idx.name == MATCH_INDEX
            ),
            None
        )

        if (
            index is None
            or list(index.columns.keys()) != [
                'match_status',
                'id'
            ]
            or index.unique
        ):

            raise ValueError(
                'Update the classification index in '
                'app/models.py before running init'
            )

        # Run from one maintenance process with the API
        # and collection workers stopped.
        #
        # MySQL DDL may commit implicitly.
        # Re-running initialization resumes missing steps.

        with self.engine.begin() as connection:

            # Create missing tables.

            # Create tables individually, in foreign-key dependency order, so
            # a failed DDL statement identifies the table without exposing SQL
            # parameters or database credentials.
            for model_table in Base.metadata.sorted_tables:
                if not inspect(connection).has_table(model_table.name):
                    log.info('Creating table %s', model_table.name)
                    try:
                        model_table.create(connection, checkfirst=True)
                    except DBAPIError as exc:
                        raise ValueError(f'Unable to create {model_table.name}: {safe_error(exc)}') from None
            self._migrate_user_email_hash(connection, models_v2.User.__table__)
            self._migrate_user_username(connection, models_v2.User.__table__)
            self._add_missing_columns(connection, models_v2.TenderRevision.__table__, ('actor_id',), 'Opportunity revision')

            # Preserve existing geographical migration.

            self._migrate_location_columns(
                connection,
                table
            )

            # Older installations can have independent shared and NT tables.
            # Leave unmeasured routes NULL. Neither the office distance nor a
            # straight-line CBD estimate is a substitute for a driving route.
            # Inspect each table independently to resume a partial upgrade.
            for target in tender_tables:
                self._add_missing_columns(
                    connection,
                    target,
                    route_columns,
                    f'Worksite and CBD driving route ({target.name})',
                )

            # Add classification columns.

            self._migrate_match_columns(
                connection,
                table
            )

            self._add_missing_columns(connection, table,
                ('electrical_relevant', 'specification_document_count'), 'V2 tender')
            self._add_missing_columns(connection, SourceState.__table__,
                ('feed_etag', 'feed_last_modified', 'feed_url', 'last_full_fetch_at',
                 'consecutive_failures'), 'V2 source')

            for idx in table.indexes:
                if idx.name == 'ix_v2_tender_electrical_id':
                    idx.create(connection, checkfirst=True)

            # Create and verify classification index.

            self._ensure_match_index(
                connection,
                table,
                index
            )
        # Existing V1 records retain identity, dates and classification. Backfill
        # only missing relevance; document counts can be absent in old payloads.
        from app.services.filters import electrical_match
        from app.adapters.providers import specification_count
        from types import SimpleNamespace
        from sqlalchemy import select
        while True:
            with self.transaction() as session:
                rows = list(session.scalars(select(Tender).where(
                    Tender.electrical_relevant.is_(None)).order_by(Tender.id).limit(250)))
                if not rows:
                    break
                for row in rows:
                    row.electrical_relevant = electrical_match({
                        'title': row.title, 'description': row.description,
                        'categories': row.categories}, SimpleNamespace(categories=()))
                    if row.specification_document_count is None:
                        fields = (row.raw_payload or {}).get('fields', {})
                        for key in ('description', 'encoded', 'summary', 'content'):
                            entries = fields.get(key, []) if isinstance(fields, dict) else []
                            for entry in entries if isinstance(entries, list) else []:
                                count = specification_count(entry.get('text', '')) if isinstance(entry, dict) else None
                                if count is not None:
                                    row.specification_document_count = count
                                    break
                            if row.specification_document_count is not None:
                                break

        from app.services.settings_service import initialize
        initialize(self)
        from app.services.opportunities import initialize as initialize_opportunities
        initialize_opportunities(self)
        # Repair the old confirmed-only source count without changing feed membership.
        with self.transaction() as session:
            for source in session.scalars(select(SourceState)):
                if source.id != 'manual' and source.last_success_run_id is not None:
                    model = tender_model_for_source(source.id)
                    source.last_count = session.scalar(select(func.count()).select_from(model).where(
                        model.source_id == source.id, model.last_seen_run_id == source.last_success_run_id)) or 0
