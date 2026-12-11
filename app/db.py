"""Database connections, transactions and additive V1 schema migrations."""

import logging
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, sessionmaker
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

    # =====================================================
    # DATABASE INITIALIZATION
    # =====================================================

    def initialize(self):

        from app.models import Tender, SourceState
        from app import models_v2  # register additive tables

        table = Tender.__table__

        required = LOCATION_COLUMNS + MATCH_COLUMNS

        # Ensure the latest models.py is installed.

        if any(
            name not in table.c
            for name in required
        ):

            raise ValueError(
                'Update app/models.py before running init'
            )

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

            Base.metadata.create_all(connection)

            # Preserve existing geographical migration.

            self._migrate_location_columns(
                connection,
                table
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
