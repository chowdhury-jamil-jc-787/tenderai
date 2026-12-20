"""Additive tables; existing ti_v1 tender IDs and foreign keys remain intact."""
from datetime import datetime
from hashlib import sha256
from sqlalchemy import String, DateTime, Integer, Boolean, JSON, ForeignKey, Index, UniqueConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base
from app.models import PK, now


def email_identity(email: str) -> str:
    """Index the complete normalized address, not a truncated prefix."""
    return sha256(email.strip().casefold().encode("utf-8")).hexdigest()


class User(Base):
    __tablename__ = 'ti_v1_users'
    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    # 64 characters (at most 256 bytes under utf8mb4) fit old InnoDB limits.
    email_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Map the existing username column. Legacy email-only accounts may have NULL.
    username: Mapped[str | None] = mapped_column(String(120), nullable=True)
    __table_args__ = (
        Index('uq_v2_user_email_hash', 'email_hash', unique=True),
        UniqueConstraint('username', name='uq_v2_user_username'),
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, nullable=False)


class UserSession(Base):
    __tablename__ = 'ti_v1_user_sessions'
    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_users.id'), index=True)
    access_hash: Mapped[str] = mapped_column(String(64), unique=True)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class RefreshGrant(Base):
    __tablename__ = 'ti_v1_refresh_grants'
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_user_sessions.id', ondelete='CASCADE'), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)


class PasswordReset(Base):
    __tablename__ = 'ti_v1_password_resets'
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_users.id'), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)


class RateBucket(Base):
    __tablename__ = 'ti_v1_rate_buckets'
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class AuditLog(Base):
    __tablename__ = 'ti_v1_audit_logs'
    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    actor_id: Mapped[int | None] = mapped_column(PK, index=True)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)


class AppSetting(Base):
    __tablename__ = 'ti_v1_settings'
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class LocationCache(Base):
    __tablename__ = 'ti_v1_location_cache'
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class TenderRevision(Base):
    __tablename__ = 'ti_v1_tender_history'
    id: Mapped[int] = mapped_column(PK, primary_key=True, autoincrement=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_tenders.id'), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[int | None] = mapped_column(PK)
    changes: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    __table_args__ = (Index('ix_v2_revision_tender_id', 'tender_id', 'id'),)


class Favourite(Base):
    __tablename__ = 'ti_v1_favourites'
    user_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_users.id'), primary_key=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_tenders.id'), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class WorkerState(Base):
    __tablename__ = 'ti_v1_worker_state'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str | None] = mapped_column(String(60))
    error: Mapped[str | None] = mapped_column(String(500))


class TenderSupplement(Base):
    __tablename__ = 'ti_v1_tender_supplements'
    tender_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_tenders.id'), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_by: Mapped[int] = mapped_column(ForeignKey('ti_v1_users.id'), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Opportunity(Base):
    """Shared workflow and manual overrides; the feed record stays authoritative
    for fields without an override. No duplication of source identities.
    """
    __tablename__ = 'ti_v1_opportunities'
    tender_id: Mapped[int] = mapped_column(ForeignKey('ti_v1_tenders.id'), primary_key=True)
    workflow: Mapped[str] = mapped_column(String(24), default='opening', nullable=False)
    previous_workflow: Mapped[str | None] = mapped_column(String(24))
    overrides: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    opening_override: Mapped[datetime | None] = mapped_column(DateTime)
    expiry_override: Mapped[datetime | None] = mapped_column(DateTime)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    submission_snapshot: Mapped[dict | None] = mapped_column(JSON)
    submitted_by: Mapped[int | None] = mapped_column(ForeignKey('ti_v1_users.id'))
    updated_by: Mapped[int | None] = mapped_column(ForeignKey('ti_v1_users.id'))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    __table_args__ = (Index('ix_opp_workflow_id', 'workflow', 'tender_id'),)
