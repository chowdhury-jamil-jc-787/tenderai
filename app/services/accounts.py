"""Revocable opaque sessions, Argon2id passwords and server-side permissions.
No password or plaintext token is stored in MySQL. No implicit default user.
"""
from datetime import timedelta
from hashlib import sha256
import re
import secrets
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from sqlalchemy import select, update, delete, func
from sqlalchemy.exc import IntegrityError
from app.models import now
from app.models_v2 import User, UserSession, RefreshGrant, PasswordReset, RateBucket, AuditLog, email_identity
from app.normalization import iso

ROLES = {
    'viewer': frozenset({'tenders.read', 'favourites.manage', 'profile.manage'}),
    'estimator': frozenset({'tenders.read', 'favourites.manage', 'profile.manage', 'tenders.review'}),
    'admin': frozenset({'tenders.read', 'favourites.manage', 'profile.manage', 'tenders.review',
                       'sources.manage', 'collection.run', 'settings.manage', 'users.manage', 'audit.read', 'raw.read'}),
}
ROLES['super_admin'] = ROLES['admin'] | {'roles.manage'}
PERMISSIONS = sorted(set().union(*ROLES.values()))
PH = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
DUMMY_HASH = PH.hash(secrets.token_urlsafe(32))
ACCESS_SECONDS = 900
SESSION_SECONDS = 7 * 86400


class AccountError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def token_hash(token):
    return sha256(token.encode('utf-8')).hexdigest()


def email_value(value):
    if not isinstance(value, str) or len(value) > 254:
        raise ValueError('Invalid email address')
    value = value.strip().casefold()
    if len(value) > 254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
        raise ValueError('Invalid email address')
    return value


def username_value(value):
    """Canonical form for usernames; keep email addresses a separate identity."""
    if not isinstance(value, str) or len(value) > 120:
        raise ValueError('Invalid username')
    value = value.strip()
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', value):
        raise ValueError('Username must contain 1 to 120 letters, numbers, dots, underscores or hyphens')
    return value.lower()


def _username_matches(username):
    # Case-insensitive even on case-sensitive SQLite/MySQL installations.
    return func.lower(User.username) == username


def _same_username(stored, username):
    # A MySQL collation may consider additional characters equivalent.
    # Refuse such matches, even if the SQL predicate returned them.
    return isinstance(stored, str) and stored.isascii() and stored.lower() == username


def _available_username(s, username, exclude_id=None):
    if username is None:
        return
    query = select(User.id).where(_username_matches(username))
    if exclude_id is not None:
        query = query.where(User.id != exclude_id)
    if s.scalar(query.limit(1)) is not None:
        raise AccountError('Username already registered', 409)


def change_username(s, user, username):
    """Admin-managed identity change; None keeps email-only login available."""
    username = username_value(username) if username is not None else None
    if user.username == username:
        return
    _available_username(s, username, exclude_id=user.id)
    user.username = username
    user.updated_at = now()
    try:
        s.flush()
    except IntegrityError:
        raise AccountError('Username unavailable', 409) from None


def password_value(value):
    if not isinstance(value, str) or not 15 <= len(value) <= 128:
        raise ValueError('Password must contain 15 to 128 characters')
    return value


def verify(stored, password):
    try:
        return PH.verify(stored, password)
    except (VerificationError, InvalidHashError, TypeError):
        return False


def user_dict(user):
    return {'id': user.id, 'email': user.email, 'username': user.username, 'name': user.name, 'role': user.role,
            'active': user.active, 'permissions': sorted(ROLES.get(user.role, ())),
            'created_at': iso(user.created_at), 'updated_at': iso(user.updated_at)}


def audit(s, actor, action, **details):
    s.add(AuditLog(actor_id=actor, action=action, details=details))


def rate_limit(db, scope, identity, limit, seconds):
    """Count all attempts, in a committed transaction, across API processes."""
    t = now()
    # Fixed windows with bounded per-key state. Lock before increment.
    key = token_hash(scope + ':' + identity)
    with db.transaction() as s:
        row = s.scalar(select(RateBucket).where(RateBucket.key == key).with_for_update())
        if row is None:
            try:
                with s.begin_nested():
                    s.add(RateBucket(key=key, count=0, expires_at=t+timedelta(seconds=seconds)))
                    s.flush()
            except IntegrityError:
                pass
            row = s.scalar(select(RateBucket).where(RateBucket.key == key).with_for_update())
        if row.expires_at <= t:
            row.count, row.expires_at = 0, t+timedelta(seconds=seconds)
        row.count += 1
        blocked = row.count > limit
    if blocked:
        raise AccountError('Too many requests; try again later', 429)


def new_user(s, email, name, password, role, actor=None, *, username=None):
    email = email_value(email)
    username = username_value(username) if username is not None else None
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise ValueError('Name must contain 1 to 120 characters')
    if not isinstance(role, str) or role not in ROLES:
        raise ValueError('Invalid role')
    identity = email_identity(email)
    if s.scalar(select(User.id).where(User.email_hash == identity)) is not None:
        raise AccountError('Email already registered', 409)
    _available_username(s, username)
    user = User(email=email, email_hash=identity, username=username, name=name.strip(),
                password_hash=PH.hash(password_value(password)), role=role, active=True)
    s.add(user)
    try:
        s.flush()
    except IntegrityError:
        raise AccountError('Email or username already registered', 409) from None
    audit(s, actor, 'user.created', user_id=user.id, role=role)
    return user_dict(user)


def _pair(s, session):
    access, refresh = 'ta_' + secrets.token_urlsafe(32), 'tr_' + secrets.token_urlsafe(48)
    t = now()
    session.access_hash = token_hash(access)
    session.access_expires_at = min(session.expires_at, t+timedelta(seconds=ACCESS_SECONDS))
    s.flush()
    s.add(RefreshGrant(token_hash=token_hash(refresh), session_id=session.id))
    return {'access_token': access, 'refresh_token': refresh, 'token_type': 'Bearer',
            'expires_in': max(0, int((session.access_expires_at-t).total_seconds())),
            'session_expires_at': iso(session.expires_at)}


def login(db, email=None, password=None, *, username=None):
    """Accept the historical email argument or an explicit username.

    The historical argument also accepts a username for older clients with a
    single login field. Never resolve a username containing '@' as an email.
    """
    denied = 'Invalid username, email or password'
    if (email is None) == (username is None):
        raise ValueError('Supply one username or email')
    if not isinstance(password, str) or len(password) > 128:
        raise AccountError(denied, 401)
    try:
        if username is not None:
            kind, identity = 'username', username_value(username)
        elif isinstance(email, str) and '@' in email:
            kind, identity = 'email', email_value(email)
        else:
            kind, identity = 'username', username_value(email)
    except ValueError:
        raise AccountError(denied, 401) from None

    rate_limit(db, 'login-global', 'all', 120, 60)
    resolved = None
    if kind == 'email':
        rate_limit(db, 'login-email', identity, 8, 300)
    else:
        rate_limit(db, 'login-username', identity, 8, 300)
        # Discover the canonical account before acquiring a write lock.
        # Both login methods share the existing per-email quota. Do not
        # open a second rate-limit transaction while holding a user lock.
        with db.transaction() as s:
            matches = s.execute(select(User.id, User.email, User.email_hash, User.username)
                                .where(_username_matches(identity)).limit(2)).all()
            if len(matches) == 1 and _same_username(matches[0].username, identity):
                match = matches[0]
                try:
                    resolved = (match.id, email_value(match.email), match.email_hash)
                except ValueError:
                    pass
        if resolved is not None:
            rate_limit(db, 'login-email', resolved[1], 8, 300)

    with db.transaction() as s:
        if kind == 'email':
            user = s.scalar(select(User).where(User.email_hash == email_identity(identity)).with_for_update())
        else:
            user = None
            if resolved is not None:
                # Revalidate after taking the lock so a renamed/reassigned
                # username cannot authenticate a different account.
                matches = list(s.scalars(select(User).where(_username_matches(identity))
                                        .order_by(User.id).limit(2).with_for_update()))
                if len(matches) == 1:
                    match = matches[0]
                    if (match.id == resolved[0] and match.email_hash == resolved[2]
                            and _same_username(match.username, identity)):
                        user = match
        valid = verify(user.password_hash if user else DUMMY_HASH, password)
        if not (user and user.active and valid):
            raise AccountError(denied, 401)
        if PH.check_needs_rehash(user.password_hash):
            user.password_hash = PH.hash(password)
        t = now()
        session = UserSession(user_id=user.id, access_hash=token_hash(secrets.token_urlsafe(32)),
            access_expires_at=t, expires_at=t+timedelta(seconds=SESSION_SECONDS))
        s.add(session)
        data = _pair(s, session)
        audit(s, user.id, 'auth.login', session_id=session.id)
        return dict(data, user=user_dict(user))


def authenticate(db, token):
    if not isinstance(token, str) or not token.startswith('ta_') or len(token) > 128:
        return None
    t = now()
    with db.transaction() as s:
        result = s.execute(select(UserSession, User).join(User, User.id == UserSession.user_id)
            .where(UserSession.access_hash == token_hash(token), UserSession.revoked_at.is_(None),
                   UserSession.access_expires_at > t, UserSession.expires_at > t, User.active.is_(True))).first()
        if result:
            session, user = result
            return dict(user_dict(user), session_id=session.id)
    return None


def refresh(db, token):
    if not isinstance(token, str) or not token.startswith('tr_') or len(token) > 128:
        raise AccountError('Invalid refresh token', 401)
    rate_limit(db, 'refresh-global', 'all', 600, 60)
    h = token_hash(token)
    result = None
    with db.transaction() as s:
        grant = s.get(RefreshGrant, h)
        if grant:
            # Lock user before session; same lock order as password changes.
            uid = s.scalar(select(UserSession.user_id).where(UserSession.id == grant.session_id))
            user = s.scalar(select(User).where(User.id == uid).with_for_update())
            session = s.scalar(select(UserSession).where(UserSession.id == grant.session_id).with_for_update())
            grant = s.scalar(select(RefreshGrant).where(RefreshGrant.token_hash == h).with_for_update().execution_options(populate_existing=True))
            t = now()
            if session and user and user.active and session.revoked_at is None and session.expires_at > t:
                if grant.consumed_at is not None:
                    session.revoked_at = t
                    audit(s, user.id, 'auth.refresh_replay', session_id=session.id)
                else:
                    grant.consumed_at = t
                    result = dict(_pair(s, session), user=user_dict(user))
    if result is None:
        raise AccountError('Invalid or expired refresh token; sign in again', 401)
    return result


def revoke_all(s, user_id):
    s.execute(update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None)).values(revoked_at=now()))
    s.execute(update(PasswordReset).where(PasswordReset.user_id == user_id, PasswordReset.consumed_at.is_(None)).values(consumed_at=now()))


def logout(db, principal):
    with db.transaction() as s:
        session = s.get(UserSession, principal['session_id'])
        if session and session.user_id == principal['id']:
            session.revoked_at = now()
            audit(s, principal['id'], 'auth.logout', session_id=session.id)


def change_password(db, user_id, current, password):
    password = password_value(password)
    with db.transaction() as s:
        user = s.scalar(select(User).where(User.id == user_id).with_for_update())
        if not user or not user.active or not isinstance(current, str) or len(current)>128 or not verify(user.password_hash, current):
            raise AccountError('Current password is incorrect', 401)
        user.password_hash = PH.hash(password)
        revoke_all(s, user.id)
        audit(s, user.id, 'auth.password_changed')


def issue_reset(s, user, actor):
    if not user.active:
        raise AccountError('Account inactive', 409)
    s.execute(update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.consumed_at.is_(None)).values(consumed_at=now()))
    token = 'tp_' + secrets.token_urlsafe(48)
    s.add(PasswordReset(token_hash=token_hash(token), user_id=user.id, expires_at=now()+timedelta(minutes=20)))
    audit(s, actor, 'auth.reset_issued', user_id=user.id)
    return token


def reset_password(db, token, password):
    password = password_value(password)
    if not isinstance(token, str) or not token.startswith('tp_') or len(token)>128:
        raise AccountError('Invalid or expired reset token', 400)
    rate_limit(db, 'reset-global', 'all', 60, 60)
    with db.transaction() as s:
        key = token_hash(token)
        uid = s.scalar(select(PasswordReset.user_id).where(PasswordReset.token_hash == key))
        user = s.scalar(select(User).where(User.id == uid).with_for_update())
        item = s.scalar(select(PasswordReset).where(PasswordReset.token_hash == key).with_for_update())
        if not user or not user.active or not item or item.consumed_at is not None or item.expires_at <= now():
            raise AccountError('Invalid or expired reset token', 400)
        user.password_hash = PH.hash(password)
        revoke_all(s, user.id)
        audit(s, user.id, 'auth.password_reset')


def cleanup(db):
    with db.transaction() as s:
        t = now()
        ids = list(s.scalars(select(UserSession.id).where(UserSession.expires_at < t).limit(1000)))
        if ids:
            s.execute(delete(RefreshGrant).where(RefreshGrant.session_id.in_(ids)))
            s.execute(delete(UserSession).where(UserSession.id.in_(ids)))
        s.execute(delete(PasswordReset).where(PasswordReset.expires_at < t))
        s.execute(delete(RateBucket).where(RateBucket.expires_at < t-timedelta(days=1)))
