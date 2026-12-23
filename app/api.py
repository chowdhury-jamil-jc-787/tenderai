"""Flask REST API, all data GETs query MySQL; POST collect is synchronous."""

from functools import wraps
from hmac import compare_digest

from flask import Blueprint, jsonify, request, current_app, g
from sqlalchemy import select

from app.models import SourceState, Tender, FetchRun
from app.errors import FetchError, BusyError, NotFound
from app.services import collector, queries, accounts, settings_service, post_fetch


bp = Blueprint('api', __name__, url_prefix='/api')


# =========================================================
# APPLICATION CONTEXT
# =========================================================

def context():
    db = current_app.extensions['tender_db']
    if 'effective_cfg' not in g:
        g.effective_cfg = settings_service.effective_config(db, current_app.config['TENDER_SETTINGS'])
    return db, g.effective_cfg


def response(message='OK', status=200, **data):
    return jsonify({
        'status_code': status,
        'message': message,
        **data,
    }), status


# =========================================================
# AUTHENTICATION
# =========================================================

def auth(admin=False, *, permission=None, user_only=False):
    """Existing static integration keys can be disabled; user RBAC is enforced.
    Static keys can never manage user accounts or create authenticated sessions.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            db = current_app.extensions['tender_db']
            cfg = current_app.config['TENDER_SETTINGS']
            prefix, _, token = request.headers.get('Authorization', '').partition(' ')
            if prefix.lower() != 'bearer' or not token or len(token) > 1024:
                return response('Bearer access token or API key required', 401)
            principal = accounts.authenticate(db, token)
            required = permission or ('collection.run' if admin else 'tenders.read')
            if principal:
                if required not in principal['permissions']:
                    return response('Insufficient permissions', 403)
                g.principal = principal
                return fn(*a, **kw)
            if not user_only and cfg.legacy_keys_enabled:
                key = token.encode('utf-8')
                is_admin = compare_digest(key, cfg.admin_key.encode())
                is_read = compare_digest(key, cfg.read_key.encode())
                if is_admin or is_read:
                    if (admin or required != 'tenders.read') and not is_admin:
                        return response('Admin API key required', 403)
                    g.principal = {'id': None, 'role': 'integration', 'permissions': []}
                    return fn(*a, **kw)
            return response('Invalid or expired credentials', 401)
        return wrapped
    return decorator


# =========================================================
# SYSTEM HEALTH
# =========================================================

@bp.get('/live')
def live():

    return response(
        result={'alive': True}
    )


@bp.get('/health')
def health():

    db, cfg = context()
    from app.models import NTTender, NTTenderRevision
    from app.models_v2 import User, UserSession, AppSetting, WorkerState, TenderRevision, LocationCache, Favourite, RefreshGrant, PasswordReset, RateBucket, AuditLog, TenderSupplement, Opportunity

    with db.transaction() as s:

        for model in (NTTender, NTTenderRevision, User, UserSession, AppSetting, WorkerState, TenderRevision, LocationCache, Favourite, RefreshGrant, PasswordReset, RateBucket, AuditLog, TenderSupplement, Opportunity):
            s.execute(select(model.__table__).limit(0))
        registered = set(
            s.scalars(select(SourceState.id))
        )

        # Verify geographical and classification columns,
        # even when the tender table is empty.

        s.execute(
            select(
                Tender.id,
                Tender.latitude,
                Tender.longitude,
                Tender.distance_km,
                Tender.distance_min_km,
                Tender.distance_max_km,
                Tender.location_verified,
                Tender.location_precision,
                Tender.location_details,
                Tender.match_status,
                Tender.match_reason,
                Tender.electrical_relevant,
                Tender.specification_document_count,
            ).limit(1)
        ).first()

        s.execute(
            select(FetchRun.id).limit(1)
        ).first()

    ready = set(cfg.sources).issubset(
        registered
    )

    return response(
        'OK' if ready else 'Run init or sync-sources',

        200 if ready else 503,

        result={
            'database': 'connected',
            'api_version': '2.0.0',
            'schema': (
                'ready'
                if ready
                else 'sources_not_synced'
            ),
            'registered_sources': len(registered.intersection(cfg.sources)),
            'opportunity_workflow': True,
            'configured_sources': len(cfg.sources),
        },
    )


# =========================================================
# TENDER SOURCES
# =========================================================

@bp.get('/sources')
@auth()
def sources():

    db, cfg = context()

    rows = queries.list_sources(db, cfg)

    return response(
        count=len(rows),
        results=rows,
    )


@bp.get('/sources/<source_id>')
@auth()
def source(source_id):

    db, cfg = context()

    spec = cfg.sources.get(source_id)

    if spec is None:
        raise NotFound('Source not found')

    with db.transaction() as s:

        return response(
            result=queries.source_dict(
                spec,
                s.get(SourceState, source_id),
                cfg,
            )
        )


# =========================================================
# SOURCE TESTING
# =========================================================

@bp.post('/sources/<source_id>/test')
@auth(admin=True, permission='sources.manage')
def probe(source_id):

    db, cfg = context()
    accounts.rate_limit(db, 'source-probe', source_id, 1, cfg.sources[source_id].interval_seconds if source_id in cfg.sources else 3600)

    return response(
        result=collector.probe(
            cfg, source_id
        )
    )


# =========================================================
# MANUAL COLLECTION
# =========================================================

@bp.post('/sources/<source_id>/fetch')
@auth(admin=True)
def fetch(source_id):

    db, cfg = context()

    result = collector.collect(
        db, cfg, source_id
    )

    code = (
        200
        if result['status'] == 'succeeded'
        else 502
    )

    return response(
        'Collection completed'
        if code == 200
        else 'Collection failed',

        code,

        result=result,
    )


@bp.post('/fetch/all')
@auth(admin=True)
def fetch_all():

    db, cfg = context()

    results = []

    with post_fetch.stage(db,cfg):
        for spec in cfg.sources.values():

            if spec.enabled:

                try:

                    results.append(
                        collector.collect(
                            db, cfg, spec.id
                        )
                    )

                except BusyError as exc:

                    results.append({
                        'source_id': spec.id,
                        'status': 'busy',
                        'error': str(exc),
                    })

                except FetchError as exc:

                    results.append({
                        'source_id': spec.id,
                        'status': 'failed',
                        'error': str(exc),
                    })

                except Exception as exc:

                    from app.errors import safe_error

                    results.append({
                        'source_id': spec.id,
                        'status': 'failed',
                        'error': safe_error(exc),
                    })

    return response(
        'Collection batch finished; inspect individual results',
        results=results,
        count=len(results),
    )


# =========================================================
# CONFIRMED TENDERS
# =========================================================

@bp.get('/tenders')
@bp.get('/tenders/latest')
@auth()
def tenders():

    db, cfg = context()

    return response(
        **queries.list_tenders(
            db,
            cfg,
            request.args,
        )
    )


# =========================================================
# NEW: TENDERS REQUIRING LOCATION REVIEW
# =========================================================

@bp.get('/tenders/review')
@auth()
def review_tenders():

    db, cfg = context()

    return response(
        **queries.list_review_tenders(
            db,
            cfg,
            request.args,
        )
    )


# =========================================================
# NEW: REJECTED ELECTRICAL TENDERS
# =========================================================

@bp.get('/tenders/rejected')
@auth()
def rejected_tenders():

    db, cfg = context()

    return response(
        **queries.list_rejected_tenders(
            db,
            cfg,
            request.args,
        )
    )


# =========================================================
# TENDER STATISTICS
# =========================================================

@bp.get('/tenders/stats')
@auth()
def stats():

    db, cfg = context()

    return response(
        result=queries.stats(db, cfg)
    )


# =========================================================
# TENDER DETAILS
# =========================================================

@bp.get('/tenders/<int:id>')
@auth()
def tender(id):

    db, _ = context()

    return response(
        result=queries.tender_detail(
            db, id
        )
    )


@bp.get('/tenders/<int:id>/raw')
@auth(admin=True, permission='raw.read')
def raw(id):

    db, _ = context()

    return response(
        result=queries.tender_detail(
            db, id, raw=True
        )
    )


# =========================================================
# COLLECTION HISTORY
# =========================================================

@bp.get('/jobs')
@bp.get('/fetch/logs')
@auth()
def jobs():

    db, cfg = context()

    return response(
        **queries.list_runs(
            db,
            cfg,
            request.args,
        )
    )


@bp.get('/jobs/<int:id>')
@bp.get('/fetch/jobs/<int:id>')
@auth()
def job(id):

    db, _ = context()

    return response(
        result=queries.get_run(
            db, id
        )
    )

# Dedicated NT storage endpoints. Never resolve NT IDs via the legacy tender API.
@bp.get('/nt/tenders')
@auth()
def nt_tenders():
    from app.services.nt_queries import list_nt_tenders
    db, cfg = context()
    return response(**list_nt_tenders(db, cfg, request.args))


@bp.get('/nt/tenders/<int:id>')
@auth()
def nt_tender(id):
    from app.services.nt_queries import nt_tender_detail
    db, _ = context()
    return response(result=nt_tender_detail(db, id))

# TenderMate unified read-only list (NT + shared tender sources).
@bp.get('/tenders/all')
@auth()
def all_stored_tenders():
    from app.services.all_tender_queries import list_all_tenders
    db, cfg = context()
    return response(**list_all_tenders(db, cfg, request.args, user_id=g.principal['id']))

# Mobile-only read pagination. POST carries local favorite keys without long URLs.
@bp.post('/tenders/all')
@auth()
def mobile_all_tender_page():
    from app.services.paged_tender_queries import mobile_page
    db, cfg = context()
    return response(**mobile_page(db, cfg, request.get_json(), user_id=g.principal['id']))

