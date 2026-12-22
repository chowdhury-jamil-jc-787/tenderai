"""V1 tables are isolated from the previous prototype's tables."""

from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Integer,
    String,
    Text,
    Date,
    DateTime,
    Boolean,
    JSON,
    Double,
    ForeignKey,
    CheckConstraint,
    Index,
    UniqueConstraint,
    false,
)

from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


# =========================================================
# DATABASE TYPES
# =========================================================

PK = BigInteger().with_variant(Integer, 'sqlite')
LONG = Text().with_variant(MEDIUMTEXT(), 'mysql')


# =========================================================
# TENDER MATCH CLASSIFICATION
# =========================================================

MATCH_UNCLASSIFIED = 'unclassified'
MATCH_CONFIRMED = 'confirmed'
MATCH_NEEDS_REVIEW = 'needs_review'
MATCH_REJECTED = 'rejected'

MATCH_STATUSES = frozenset({
    MATCH_UNCLASSIFIED,
    MATCH_CONFIRMED,
    MATCH_NEEDS_REVIEW,
    MATCH_REJECTED,
})


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# =========================================================
# SOURCE STATE
# =========================================================

class SourceState(Base):

    __tablename__ = 'ti_v1_sources'

    id: Mapped[str] = mapped_column(
        String(60),
        primary_key=True
    )

    next_fetch_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
        nullable=False
    )

    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    last_success_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    last_success_run_id: Mapped[int | None] = mapped_column(
        PK
    )

    active_run_id: Mapped[int | None] = mapped_column(
        PK
    )

    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    last_error: Mapped[str | None] = mapped_column(
        String(500)
    )

    feed_etag: Mapped[str | None] = mapped_column(String(512))
    feed_last_modified: Mapped[str | None] = mapped_column(String(128))
    feed_url: Mapped[str | None] = mapped_column(Text)
    last_full_fetch_at: Mapped[datetime | None] = mapped_column(DateTime)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default='0', nullable=False)

    last_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False
    )


# =========================================================
# FETCH HISTORY
# =========================================================

class FetchRun(Base):

    __tablename__ = 'ti_v1_fetch_runs'

    id: Mapped[int] = mapped_column(
        PK,
        primary_key=True,
        autoincrement=True
    )

    source_id: Mapped[str] = mapped_column(
        ForeignKey('ti_v1_sources.id'),
        nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False
    )

    started_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
        nullable=False
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    error: Mapped[str | None] = mapped_column(
        String(500)
    )

    result: Mapped[dict | None] = mapped_column(
        JSON
    )

    __table_args__ = (
        Index(
            'ix_v1_runs_source_id',
            'source_id',
            'id',
        ),
    )


# =========================================================
# TENDER RECORD
# =========================================================

# Add these nullable columns to both tender tables during schema upgrades.
# Existing state, location, coordinates and verification fields remain in use.
WORKSITE_ROUTE_COLUMNS = (
    'suburb', 'postcode', 'location_source', 'location_input_hash',
    'cbd_name', 'distance_from_cbd_km', 'driving_duration_minutes',
    'distance_source', 'route_input_hash', 'route_calculated_at',
    'distance_to_cbd_km', 'driving_duration_to_cbd_minutes',
    'route_to_cbd_input_hash', 'route_to_cbd_calculated_at',
)


class TenderColumns:

    # -----------------------------------------------------
    # Internal identity
    # -----------------------------------------------------

    id: Mapped[int] = mapped_column(
        PK,
        primary_key=True,
        autoincrement=True
    )

    source_id: Mapped[str] = mapped_column(
        ForeignKey('ti_v1_sources.id'),
        nullable=False
    )

    identity_key: Mapped[str] = mapped_column(
        String(64),
        nullable=False
    )

    content_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False
    )

    external_id: Mapped[str | None] = mapped_column(
        String(512)
    )

    reference_no: Mapped[str | None] = mapped_column(
        String(255)
    )

    # -----------------------------------------------------
    # Tender information
    # -----------------------------------------------------

    title: Mapped[str] = mapped_column(
        String(1024),
        nullable=False
    )

    description: Mapped[str] = mapped_column(
        LONG,
        nullable=False
    )

    organisation: Mapped[str | None] = mapped_column(
        String(512)
    )

    # -----------------------------------------------------
    # Project location
    # -----------------------------------------------------

    country: Mapped[str] = mapped_column(
        String(80),
        nullable=False
    )

    state: Mapped[str | None] = mapped_column(
        String(12)
    )

    location: Mapped[str | None] = mapped_column(
        String(512)
    )

    # -----------------------------------------------------
    # Geographical information
    # -----------------------------------------------------

    latitude: Mapped[float | None] = mapped_column(
        Double,
        nullable=True
    )

    longitude: Mapped[float | None] = mapped_column(
        Double,
        nullable=True
    )

    distance_km: Mapped[float | None] = mapped_column(
        Double,
        nullable=True
    )

    distance_min_km: Mapped[float | None] = mapped_column(
        Double,
        nullable=True
    )

    distance_max_km: Mapped[float | None] = mapped_column(
        Double,
        nullable=True
    )

    location_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False
    )

    location_precision: Mapped[str | None] = mapped_column(
        String(24),
        nullable=True
    )

    location_details: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True),
        nullable=True
    )

    # -----------------------------------------------------
    # Worksite details and CBD-to-worksite road travel
    # -----------------------------------------------------

    # Store Australian postcodes as text to retain leading zeroes (e.g. 0800).
    # The origin of a location is independent of its verification status.
    suburb: Mapped[str | None] = mapped_column(String(128), nullable=True)
    postcode: Mapped[str | None] = mapped_column(String(4), nullable=True)
    location_source: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Fingerprint of the source fields used to identify the worksite.
    # Kept separate from the feed hash so unrelated edits can reuse a result.
    location_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Only store road routes here. Office distances remain in distance_km
    # and its bounds. Manual opportunity corrections remain in the overrides.
    # NULL means unavailable. A measured zero is a valid result.
    cbd_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    distance_from_cbd_km: Mapped[float | None] = mapped_column(Double, nullable=True)
    driving_duration_minutes: Mapped[float | None] = mapped_column(Double, nullable=True)
    distance_source: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Route identity includes the CBD origin, worksite and routing options.
    # Calculated time uses the same naive UTC convention as other timestamps.
    route_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    route_calculated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Independent measurements in worksite-to-capital travel order.
    distance_to_cbd_km: Mapped[float | None] = mapped_column(Double, nullable=True)
    driving_duration_to_cbd_minutes: Mapped[float | None] = mapped_column(Double, nullable=True)
    route_to_cbd_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    route_to_cbd_calculated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def distance_type(self) -> str | None:
        """Describe the stored road distance without duplicating its type in SQL."""
        return 'driving' if self.distance_from_cbd_km is not None else None

    # -----------------------------------------------------
    # NEW: Tender match classification
    # -----------------------------------------------------

    # Classification is independent of tender lifecycle
    # status (open, closed, cancelled, awarded).
    #
    # Available values:
    #
    # confirmed:
    #     Passed business and geographical filters.
    #
    # needs_review:
    #     Electrical candidate with an unresolved or
    #     ambiguous project location.
    #
    # rejected:
    #     Electrical candidate that failed geographical
    #     eligibility requirements.
    #
    # unclassified:
    #     Existing record awaiting reclassification by
    #     the updated collection pipeline.

    match_status: Mapped[str] = mapped_column(
        String(24),
        default=MATCH_UNCLASSIFIED,
        server_default=MATCH_UNCLASSIFIED,
        nullable=False
    )

    # Machine-readable classification reason.
    #
    # Examples:
    # project_location_not_found
    # named_place_not_matched
    # multiple_or_conflicting_sites
    # radius_boundary_unverified
    # outside_radius
    # state_not_allowed
    #
    # Confirmed matches normally have no rejection reason.

    match_reason: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True
    )

    # -----------------------------------------------------
    # Categories
    # -----------------------------------------------------

    categories: Mapped[list] = mapped_column(
        JSON,
        nullable=False
    )

    # V2 independent relevance and source-declared document metadata.
    electrical_relevant: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    specification_document_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # -----------------------------------------------------
    # Tender dates
    # -----------------------------------------------------

    published_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    closing_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    closing_date: Mapped[date | None] = mapped_column(
        Date
    )

    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime
    )

    closing_precision: Mapped[str | None] = mapped_column(
        String(24)
    )

    # -----------------------------------------------------
    # Tender lifecycle status
    # -----------------------------------------------------

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False
    )

    # -----------------------------------------------------
    # Source information
    # -----------------------------------------------------

    tender_url: Mapped[str | None] = mapped_column(
        Text
    )

    documents: Mapped[list] = mapped_column(
        JSON,
        nullable=False
    )

    raw_payload: Mapped[dict] = mapped_column(
        JSON,
        nullable=False
    )

    # -----------------------------------------------------
    # Collection history
    # -----------------------------------------------------

    last_seen_run_id: Mapped[int] = mapped_column(
        PK,
        nullable=False
    )

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False
    )

    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False
    )

class Tender(TenderColumns, Base):
    __tablename__ = 'ti_v1_tenders'

    # =====================================================
    # DATABASE CONSTRAINTS AND INDEXES
    # =====================================================

    __table_args__ = (

        # Prevent duplicate tenders from the same source.

        UniqueConstraint(
            'source_id',
            'identity_key',
            name='uq_v1_tender_identity',
        ),

        Index(
            'ix_v1_tender_source_id',
            'source_id',
            'id',
        ),

        Index(
            'ix_v1_tender_state_id',
            'state',
            'id',
        ),

        Index(
            'ix_v1_tender_status_expiry',
            'status',
            'expires_at',
        ),

        Index(
            'ix_v1_tender_closing',
            'closing_date',
        ),

        # Compatible with older MySQL/MariaDB
        # index length limits.
        #
        # Full reference numbers remain VARCHAR(255).

        Index(
            'ix_v1_tender_reference',
            'reference_no',
            mysql_length=191,
            mariadb_length=191,
        ),

        Index(
            'ix_v1_tender_seen',
            'source_id',
            'last_seen_run_id',
        ),

        # NEW: Efficient classification filtering
        # and cursor-based pagination.

        Index('ix_v2_tender_electrical_id', 'electrical_relevant', 'id'),

        Index(
            'ix_v1_tender_match_id',
            'match_status',
            'id',
        ),

    )

class NTTender(TenderColumns, Base):
    """Separate NT storage; IDs are local to this source table."""
    __tablename__ = 'ti_v1_nt_tenders'

    # Existing production sources are MyISAM. Do not add an InnoDB FK to them.
    source_id: Mapped[str] = mapped_column(String(60), nullable=False)
    __table_args__ = (
        CheckConstraint("source_id = 'nt_tenders'", name='ck_nt_source'),
        UniqueConstraint('source_id', 'identity_key', name='uq_nt_tender_identity'),
        Index('ix_nt_seen', 'source_id', 'last_seen_run_id'),
        Index('ix_nt_status_expiry', 'status', 'expires_at'),
        Index('ix_nt_published', 'published_at'),
        Index('ix_nt_closing', 'closing_date'),
        {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4'},
    )


class NTTenderRevision(Base):
    __tablename__ = 'ti_v1_nt_tender_history'
    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_nt_tenders.id'), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    changes: Mapped[dict] = mapped_column(JSON, nullable=False)
    actor_id: Mapped[int | None] = mapped_column(PK)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    __table_args__ = (Index('ix_nt_revision_tender_id', 'tender_id', 'id'),
                      {'mysql_engine': 'InnoDB', 'mysql_charset': 'utf8mb4'})


def tender_model_for_source(source_id):
    return NTTender if source_id == 'nt_tenders' else Tender
