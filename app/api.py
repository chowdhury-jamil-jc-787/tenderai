"""Flask REST API, all data GETs query MySQL; POST collect is synchronous."""

from functools import wraps
from hmac import compare_digest

from flask import Blueprint, jsonify, request, current_app
from sqlalchemy import select

from app.models import SourceState, Tender, FetchRun
from app.errors import FetchError, BusyError, NotFound
from app.services import collector, queries


bp = Blueprint('api', __name__, url_prefix='/api')


# =========================================================
# APPLICATION CONTEXT
# =========================================================

def context():
    return (
        current_app.extensions['tender_db'],
        current_app.config['TENDER_SETTINGS'],
    )


def response(message='OK', status=200, **data):
    return jsonify({
        'status_code': status,
        'message': message,
        **data,
    }), status


# =========================================================
# AUTHENTICATION
# =========================================================

def auth(admin=False):

    def decorator(fn):

        @wraps(fn)
        def wrapped(*a, **kw):

            _, cfg = context()

            header = request.headers.get(
                'Authorization', ''
            )

            prefix, _, key = header.partition(' ')

            # Compare bytes to support non-ASCII input safely.

            key = key.encode('utf-8')

            if prefix.lower() != 'bearer' or not key:
                return response(
                    'Bearer API key required', 401
                )

            is_admin = compare_digest(
                key, cfg.admin_key.encode()
            )

            is_read = compare_digest(
                key, cfg.read_key.encode()
            )

            if not (is_admin or is_read):
                return response(
                    'Invalid API key', 401
                )

            if admin and not is_admin:
                return response(
                    'Admin API key required', 403
                )

            return fn(*a, **kw)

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

    with db.transaction() as s:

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
            'schema': (
                'ready'
                if ready
                else 'sources_not_synced'
            ),
            'registered_sources': len(registered),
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
            )
        )


# =========================================================
# SOURCE TESTING
# =========================================================

@bp.post('/sources/<source_id>/test')
@auth(admin=True)
def probe(source_id):

    _, cfg = context()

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
@auth(admin=True)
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