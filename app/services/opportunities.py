"""Shared opportunity dashboard. Source records are never overwritten by this layer.
Dates and workflow predicates are evaluated in SQL before cursor pagination.
All other filters use bounded scanning of the effective (manual + source) values.
"""
import base64
import json
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, func, case, or_, and_
from sqlalchemy.orm import defer

from app.models import Tender, SourceState, now
from app.models_v2 import Opportunity, AppSetting, Favourite, User, TenderRevision, TenderSupplement
from app.errors import NotFound, BusyError
from app.normalization import iso, digest, valid_url
from app.services import accounts, queries as q
from app.services.location import haversine_km

# Configurable approximate civic reference points, not authoritative CBD boundaries.
CBD = {
    'NSW': {'name': 'Sydney CBD (Town Hall)', 'latitude': -33.8731, 'longitude': 151.2065},
    'VIC': {'name': 'Melbourne CBD', 'latitude': -37.8136, 'longitude': 144.9631},
    'QLD': {'name': 'Brisbane CBD', 'latitude': -27.4698, 'longitude': 153.0251},
    'WA': {'name': 'Perth CBD', 'latitude': -31.9523, 'longitude': 115.8613},
    'SA': {'name': 'Adelaide CBD', 'latitude': -34.9285, 'longitude': 138.6007},
    'TAS': {'name': 'Hobart CBD', 'latitude': -42.8821, 'longitude': 147.3272},
    'NT': {'name': 'Darwin CBD', 'latitude': -12.4634, 'longitude': 130.8456},
    'ACT': {'name': 'Canberra City Centre', 'latitude': -35.2809, 'longitude': 149.1300},
}
DEFAULT_OPTIONS = {'fit_with': ['Ampec', 'TEC', 'IoT', 'Ampec & TEC', 'Under review', 'Not suitable'],
                   'goes_with': [], 'type_of_work': [], 'source': [], 'organisation': [],
                   'state': sorted(CBD), 'assigned_person': [], 'outcome': ['Pending', 'Won', 'Lost']}
TEXT_LIMITS = {'title': 1024, 'description': 16000, 'reference_no': 255, 'organisation': 512,
               'state': 80, 'country': 80, 'location': 512, 'source': 120,
               'type_of_work': 512, 'fit_with': 120, 'assigned_person': 120,
               'goes_with': 120, 'notes': 4000, 'cbd_name': 160, 'outcome': 120, 'submission_notes': 4000}
FIELDS = set(TEXT_LIMITS) | {'opening_at', 'closing_at', 'status', 'tender_url',
                              'latitude', 'longitude', 'cbd_latitude', 'cbd_longitude',
                              'distance_from_cbd_km', 'assigned_user_id', 'submitted_at', 'specification_document_count'}
WORKFLOWS = {'opening', 'favourite', 'discarded', 'submitted'}
REVIEW_FIELDS = ('opening_at', 'closing_at', 'type_of_work', 'source', 'organisation',
                 'state', 'location', 'distance_from_cbd_km', 'fit_with')
SETTINGS_KEY = 'opportunity_settings'
OPTIONS_KEY = 'opportunity_options'


def initialize(db):
    """Add default settings and import pre-existing personal stars once.
    Old personal-favourite endpoints continue to work independently.
    """
    with db.transaction() as s:
        if s.get(AppSetting, SETTINGS_KEY) is None:
            s.add(AppSetting(key=SETTINGS_KEY, value={'timezone': 'Australia/Sydney', 'cbd': CBD}))
        if s.get(AppSetting, OPTIONS_KEY) is None:
            s.add(AppSetting(key=OPTIONS_KEY, value=DEFAULT_OPTIONS))
        else:
            existing = s.get(AppSetting, OPTIONS_KEY)
            if 'goes_with' not in existing.value:
                choices = dict(existing.value, goes_with=[])
                choices['fit_with'] = list(dict.fromkeys(choices.get('fit_with', []) + ['IoT']))
                existing.value = choices
        # Manual opportunities use the existing Tender identity space but are not a fetch source.
        if s.get(SourceState, 'manual') is None:
            s.add(SourceState(id='manual', last_success_run_id=0))
        if s.get(AppSetting, 'opportunity_import_v1') is None:
            ids = s.scalars(select(Favourite.tender_id).distinct().order_by(Favourite.tender_id))
            for id in ids:
                if s.get(Opportunity, id) is None:
                    s.add(Opportunity(tender_id=id, workflow='favourite', overrides={}, version=1))
            s.add(AppSetting(key='opportunity_import_v1', value={'done': True}))


def settings(s, lock=False):
    row = s.scalar(select(AppSetting).where(AppSetting.key == SETTINGS_KEY).with_for_update() if lock
                   else select(AppSetting).where(AppSetting.key == SETTINGS_KEY))
    if row is None:
        raise ValueError('Opportunity settings not initialized; run init')
    return row


def text_value(value, name, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or '\x00' in value:
        raise ValueError(f'{name} must contain 1 to {maximum} characters; reset to remove an override')
    return value.strip()


def number_value(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not low <= value <= high:
        raise ValueError(f'{name} must be a number between {low} and {high}')
    return float(value)


def date_value(value, name, zone):
    """Explicit ISO date or offset-aware time. Date-only closing is exclusive next midnight."""
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError(f'Invalid {name}; use ISO date or timestamp with offset')
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            start = datetime.combine(day, time.min, zone).astimezone(timezone.utc).replace(tzinfo=None)
            end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc).replace(tzinfo=None)
            return day.isoformat(), start, end
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError()
        utc = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        return iso(utc), utc, utc
    except (ValueError, OverflowError):
        raise ValueError(f'Invalid {name}; use ISO date or timestamp with offset') from None


def get_pair(s, id, lock=False):
    stmt = select(Tender).where(Tender.id == id)
    tender = s.scalar(stmt.with_for_update() if lock else stmt)
    if tender is None:
        raise NotFound('Opportunity not found')
    return tender, s.get(Opportunity, id)


def source_name(t, cfg):
    return 'Manual' if t.source_id == 'manual' else (cfg.sources[t.source_id].name if t.source_id in cfg.sources else t.source_id)


def effective(t, op, cfg, config, *, at=None, detail=False, current=None):
    at = at or now()
    ov = op.overrides if op else {}
    opening = ov.get('opening_at', iso(t.published_at))
    closing = ov.get('closing_at', iso(t.closing_at) or iso(t.closing_date))
    deadline = op.expiry_override if op and op.expiry_override is not None else (t.expires_at or t.closing_at)
    source_status = ov.get('status', t.status)
    effective_status = 'closed' if source_status in ('open', 'unknown') and deadline and deadline <= at else source_status
    values = {key: ov.get(key, getattr(t, key, None)) for key in
              ('title', 'description', 'reference_no', 'organisation', 'state', 'country', 'location', 'tender_url')}
    values['source'] = ov.get('source', source_name(t, cfg))
    values['type_of_work'] = ov.get('type_of_work', '; '.join(t.categories or []) or None)
    values['fit_with'] = ov.get('fit_with')
    values['goes_with'] = ov.get('goes_with')
    values['assigned_person'] = ov.get('assigned_person')
    values['assigned_user_id'] = ov.get('assigned_user_id')
    values['notes'] = ov.get('notes')
    values['submission_notes'] = ov.get('submission_notes')
    values['outcome'] = ov.get('outcome', 'Pending' if op and op.workflow == 'submitted' else None)
    # Changing a site address or state invalidates the old automatic point.
    manual_site = 'location' in ov or 'state' in ov or 'country' in ov
    point = (ov.get('latitude'), ov.get('longitude')) if ('latitude' in ov or manual_site) else (
        (t.latitude, t.longitude) if t.location_verified else (None, None))
    ref = (config['cbd'].get(values['state'] or '') or {}) if values['country'] in ('Australia', 'AU', 'AUS') else {}
    if 'cbd_latitude' in ov:
        ref = {'name': ov.get('cbd_name', 'Custom CBD reference'), 'latitude': ov['cbd_latitude'], 'longitude': ov['cbd_longitude']}
    elif 'cbd_name' in ov:
        # A different named reference without coordinates cannot reuse the old point.
        ref = {'name': ov['cbd_name']}
    dist = ov.get('distance_from_cbd_km')
    dist_origin = 'manual' if dist is not None else 'unknown'
    if dist is None and all(x is not None for x in (*point, ref.get('latitude'), ref.get('longitude'))):
        dist = round(haversine_km(ref['latitude'], ref['longitude'], point[0], point[1]), 2)
        dist_origin = 'calculated_straight_line'
    workflow = op.workflow if op else 'opening'
    seconds = int((deadline - at).total_seconds()) if deadline else None
    values.update(id=t.id, source_id=t.source_id, external_id=t.external_id,
        opening_at=opening, closing_at=closing, deadline_at=iso(deadline), status=effective_status,
        source_status=t.status, workflow=workflow, favourite=workflow == 'favourite',
        time_left_seconds=max(0, seconds) if seconds is not None else None,
        is_overdue=seconds is not None and seconds <= 0,
        closing_precision=('date' if len(ov['closing_at']) == 10 else 'datetime') if 'closing_at' in ov else t.closing_precision,
        latitude=point[0], longitude=point[1], cbd_name=ref.get('name'), cbd_latitude=ref.get('latitude'),
        cbd_longitude=ref.get('longitude'), distance_from_cbd_km=dist, cbd_distance_origin=dist_origin,
        office_distance_km=t.distance_km, suggested_fit='TEC' if t.electrical_relevant else None,
        categories=t.categories or [], specification_document_count=ov.get('specification_document_count', t.specification_document_count),
        seen_in_latest_collection=bool(current), first_seen_at=iso(t.first_seen_at), last_seen_at=iso(t.last_seen_at),
        opening_date_basis='published_or_manual' if opening else 'first_seen_fallback',
        submitted_at=ov.get('submitted_at', iso(op.submitted_at) if op else None),
        submitted_by=op.submitted_by if op else None, version=op.version if op else 0,
        updated_by=op.updated_by if op else None, workflow_updated_at=iso(op.updated_at) if op else None,
        previous_workflow=op.previous_workflow if op else None,
        manual_fields=sorted(ov), missing_fields=[k for k in REVIEW_FIELDS if values.get(k) is None])
    # Dates and distance were added above; never treat zero as missing.
    values['missing_fields'] = [k for k in REVIEW_FIELDS if values.get(k) is None or values.get(k) == '']
    values.update(authority_council=values['organisation'], province=values['state'],
                  is_submitted=workflow == 'submitted', is_discarded=workflow == 'discarded',
                  is_favorite=workflow == 'favourite', favorite=workflow == 'favourite')
    if detail:
        values['submission_snapshot'] = op.submission_snapshot if op else None
        values['fetched_values'] = {'title': t.title, 'description': t.description, 'reference_no': t.reference_no,
            'organisation': t.organisation, 'state': t.state, 'country': t.country, 'location': t.location,
            'source': source_name(t, cfg), 'type_of_work': '; '.join(t.categories or []) or None,
            'opening_at': iso(t.published_at), 'closing_at': iso(t.closing_at) or iso(t.closing_date),
            'status': t.status, 'tender_url': t.tender_url,
            'distance_from_cbd_km': effective(t, None, cfg, config, at=at)['distance_from_cbd_km'],
            'latitude': t.latitude, 'longitude': t.longitude, 'specification_document_count': t.specification_document_count}
        values['source_location_verified'] = t.location_verified
        values['documents_endpoint'] = f'/api/tenders/{t.id}/documents'
        values['history_endpoint'] = f'/api/tenders/{t.id}/history'
    else:
        values['description'] = (values['description'] or '')[:400]
        values['notes'] = (values['notes'] or '')[:400] or None
        values['submission_notes'] = (values['submission_notes'] or '')[:400] or None
    return values


def details(db, cfg, id):
    with db.transaction() as s:
        t, op = get_pair(s, id)
        src = s.get(SourceState, t.source_id)
        result = effective(t, op, cfg, settings(s).value, detail=True,
                           current=bool(src and t.last_seen_run_id == src.last_success_run_id))
        supplement = s.get(TenderSupplement, t.id)
        result['supplement'] = supplement.data if supplement else None
        docs = {doc['url']: doc for doc in t.documents or [] if isinstance(doc,dict) and doc.get('url')}
        if supplement:
            docs.update({doc['url']:doc for doc in supplement.data.get('documents',[]) if doc.get('url')})
        result['documents'] = list(docs.values())
        result['specification_documents_available'] = len(docs)
        declared = result['specification_document_count']
        result['specification_documents_missing'] = max(0, declared-len(docs)) if declared is not None else None
        result['detail_status'] = 'manual' if t.source_id == 'manual' else 'supplemented' if supplement else 'feed_only'
        return result


def option_row(s, lock=False):
    stmt = select(AppSetting).where(AppSetting.key == OPTIONS_KEY)
    row = s.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise ValueError('Opportunity options not initialized; run init')
    return row


def options(db, cfg):
    with db.transaction() as s:
        choices = {k: list(v) for k, v in option_row(s).value.items()}
        # Use fetched distinct choices; do not expose emails of users.
        for key, col in [('organisation', Tender.organisation), ('state', Tender.state)]:
            vals = s.scalars(select(col).where(col.is_not(None)).distinct().order_by(col).limit(500))
            choices[key] = list(dict.fromkeys(choices[key] + list(vals)))
        choices['source'] = list(dict.fromkeys(choices['source'] + [x.name for x in cfg.sources.values()] + ['Manual']))
        # Category values are lists; avoid scanning large source payloads. The dropdown
        # can still accept any custom value, including categories visible in the list.
        for categories in s.scalars(select(Tender.categories).order_by(Tender.id.desc()).limit(500)):
            for item in categories or []:
                if item not in choices['type_of_work'] and len(choices['type_of_work']) < 500:
                    choices['type_of_work'].append(item)
        users = [{'id': u.id, 'name': u.name} for u in s.scalars(select(User).where(User.active.is_(True)).order_by(User.name, User.id).limit(500))]
        return {'choices': choices, 'assigned_users': users, 'settings': settings(s).value}


def remember_options(s, values):
    row = option_row(s, True)
    choices = {k: list(v) for k, v in row.value.items()}
    for key in choices:
        val = values.get(key)
        if val and not any(x.casefold() == val.casefold() for x in choices[key]):
            if len(choices[key]) >= 500:
                raise ValueError(f'{key} choice limit reached; remove unused choices first')
            choices[key].append(val)
    row.value = choices


def update_options(db, actor, field, values):
    if field not in DEFAULT_OPTIONS or not isinstance(values, list) or len(values) > 500:
        raise ValueError('Invalid option field or list (maximum 500)')
    validated = [text_value(x, field, TEXT_LIMITS[field]) for x in values]
    if len({x.casefold() for x in validated}) != len(validated):
        raise ValueError('Duplicate options')
    with db.transaction() as s:
        row = option_row(s, True); choices = dict(row.value)
        choices[field] = validated; row.value = choices
        accounts.audit(s, actor, 'opportunity.options_updated', field=field)
    return validated


def update_settings(db, actor, changes):
    if not changes or set(changes) - {'timezone', 'cbd'}:
        raise ValueError('Provide timezone or CBD references')
    with db.transaction() as s:
        row = settings(s, True); values = dict(row.value)
        if 'timezone' in changes:
            name = text_value(changes['timezone'], 'timezone', 64)
            try:
                ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError('Unknown IANA timezone') from None
            values['timezone'] = name
        if 'cbd' in changes:
            data = changes['cbd']
            if not isinstance(data, dict) or len(data) > 100:
                raise ValueError('CBD references must be a state-to-reference object')
            refs = dict(values['cbd'])
            for state, ref in data.items():
                state = text_value(state, 'state', 80)
                if ref is None:
                    refs.pop(state, None); continue
                if not isinstance(ref, dict) or set(ref) != {'name', 'latitude', 'longitude'}:
                    raise ValueError('CBD reference needs name, latitude and longitude')
                refs[state] = {'name': text_value(ref['name'], 'CBD name', 160),
                    'latitude': number_value(ref['latitude'], 'latitude', -90, 90),
                    'longitude': number_value(ref['longitude'], 'longitude', -180, 180)}
            if len(refs) > 100:
                raise ValueError('Maximum 100 CBD reference locations')
            values['cbd'] = refs
        row.value = values
        accounts.audit(s, actor, 'opportunity.settings_updated', fields=sorted(changes))
        return values


def lock_op(s, t, op, version):
    if type(version) is not int or version < 0:
        raise ValueError('version must be a nonnegative integer')
    if version != (op.version if op else 0):
        raise BusyError('Opportunity changed; reload and retry with current version')
    if op is None:
        op = Opportunity(tender_id=t.id, workflow='opening', overrides={}, version=0)
        s.add(op); s.flush()
    return op


def revise(s, t, op, actor, kind, before, after):
    changes = {k: {'before': before.get(k), 'after': after.get(k)} for k in set(before) | set(after)
               if before.get(k) != after.get(k)}
    if changes:
        op.version += 1; op.updated_by = actor; op.updated_at = now()
        s.add(TenderRevision(tender_id=t.id, kind=kind, changes=changes, actor_id=actor))
        accounts.audit(s, actor, f'opportunity.{kind}', tender_id=t.id, fields=sorted(changes))


def apply_edit(s, t, op, actor, fields, reset, config):
    if not isinstance(fields, dict) or not isinstance(reset, list) or any(not isinstance(k, str) for k in reset):
        raise ValueError('fields must be an object and reset must be a list')
    if set(fields) - FIELDS or set(reset) - FIELDS or set(fields) & set(reset):
        raise ValueError('Unknown, conflicting or system-controlled opportunity fields')
    if not fields and not reset:
        raise ValueError('Provide fields or reset')
    before = dict(op.overrides); values = dict(before)
    for key in reset:
        values.pop(key, None)
    # Coordinates, assignee and CBD distances must not accidentally survive a changed reference.
    for group, trigger in [(('latitude', 'longitude'), {'location','state','country'}),
                           (('cbd_latitude','cbd_longitude'), {'cbd_name'}),
                           (('assigned_user_id',), {'assigned_person'})]:
        if trigger.intersection(set(fields) | set(reset)):
            for key in group:
                if key not in fields:
                    values.pop(key, None)
    if {'latitude','longitude','location','state','country','cbd_name','cbd_latitude','cbd_longitude'}.intersection(set(fields)|set(reset)) and 'distance_from_cbd_km' not in fields:
        values.pop('distance_from_cbd_km', None)
    zone = ZoneInfo(config['timezone'])
    for key, value in fields.items():
        if key in TEXT_LIMITS:
            values[key] = text_value(value, key, TEXT_LIMITS[key])
        elif key in ('opening_at', 'closing_at', 'submitted_at'):
            values[key] = date_value(value, key, zone)[0]
        elif key in ('latitude', 'cbd_latitude'):
            values[key] = number_value(value, key, -90, 90)
        elif key in ('longitude', 'cbd_longitude'):
            values[key] = number_value(value, key, -180, 180)
        elif key == 'distance_from_cbd_km':
            values[key] = number_value(value, key, 0, 20100)
        elif key == 'status':
            if not isinstance(value, str) or value not in q.STATUSES:
                raise ValueError('Invalid tender status')
            values[key] = value
        elif key == 'tender_url':
            if not isinstance(value, str) or len(value) > 4096 or not valid_url(value) or any(c.isspace() for c in value):
                raise ValueError('Invalid tender URL')
            values[key] = value
        elif key == 'specification_document_count':
            if type(value) is not int or not 0 <= value <= 1000000:
                raise ValueError('Invalid specification document count')
            values[key] = value
        elif key == 'assigned_user_id':
            if type(value) is not int or value <= 0:
                raise ValueError('Invalid assigned user')
            user = s.get(User, value)
            if not user or not user.active:
                raise ValueError('Assigned user must be active')
            values[key] = value
    if 'assigned_user_id' in fields and 'assigned_person' in fields:
        raise ValueError('Select an existing user or enter a manual assignee, not both')
    if 'assigned_user_id' in fields:
        values['assigned_person'] = s.get(User, values['assigned_user_id']).name
    if 'assigned_user_id' in reset:
        values.pop('assigned_person', None)
    for a,b in [('latitude','longitude'),('cbd_latitude','cbd_longitude')]:
        if (a in values) != (b in values):
            raise ValueError(f'{a} and {b} must be supplied or reset together')
    if 'opening_at' in fields or 'opening_at' in reset:
        op.opening_override = date_value(values['opening_at'], 'opening_at', zone)[1] if 'opening_at' in values else None
    if 'closing_at' in fields or 'closing_at' in reset:
        op.expiry_override = date_value(values['closing_at'], 'closing_at', zone)[2] if 'closing_at' in values else None
    opening = op.opening_override or t.published_at
    expiry = op.expiry_override or t.expires_at
    if opening and expiry and opening >= expiry and {'opening_at','closing_at'}.intersection(set(fields)|set(reset)):
        raise ValueError('Closing must be after opening')
    remember_options(s, {k: values[k] for k in fields if k in values})
    op.overrides = values
    revise(s, t, op, actor, 'manual_edit', before, values)


def edit(db, cfg, id, actor, version, fields, reset):
    with db.transaction() as s:
        t, op = get_pair(s, id, True)
        op = lock_op(s, t, op, version)
        apply_edit(s, t, op, actor, fields, reset, settings(s).value)
    return details(db, cfg, id)


def create(db, cfg, actor, fields):
    if not isinstance(fields, dict) or 'title' not in fields:
        raise ValueError('Provide an opportunity title')
    title = text_value(fields['title'], 'title', 1024)
    with db.transaction() as s:
        at = now(); uid = str(uuid4())
        t = Tender(source_id='manual', identity_key=digest(['manual',uid]), content_hash=digest(uid),
            external_id=uid, title=title, description='', country='Australia', status='open', categories=[],
            documents=[], raw_payload={'origin':'manual'}, last_seen_run_id=0, first_seen_at=at, last_seen_at=at, updated_at=at)
        s.add(t); s.flush(); id = t.id
        op = lock_op(s, t, None, 0)
        apply_edit(s, t, op, actor, fields, [], settings(s).value)
        accounts.audit(s, actor, 'opportunity.created', tender_id=id)
    return details(db, cfg, id)


def transition(db, cfg, id, actor, version, workflow):
    if not isinstance(workflow, str) or workflow not in WORKFLOWS | {'restore'}:
        raise ValueError('Invalid workflow')
    with db.transaction() as s:
        t, op = get_pair(s, id, True); op = lock_op(s, t, op, version)
        old = op.workflow
        if workflow == 'restore':
            if old != 'discarded':
                raise ValueError('Only discarded opportunities can be restored')
            workflow = op.previous_workflow or 'opening'
        if old != workflow:
            before = {'workflow': old, 'submitted_at': iso(op.submitted_at)}
            restoring = old == 'discarded' and op.previous_workflow == 'submitted' and workflow == 'submitted'
            op.previous_workflow = old if workflow == 'discarded' else None
            op.workflow = workflow
            after = {'workflow': workflow}
            if workflow == 'submitted' and not restoring:
                op.submitted_at, op.submitted_by = now(), actor
                submitted = effective(t, op, cfg, settings(s).value, detail=False)
                # Immutable snapshot of business data at the submission event.
                # Subsequent manual corrections are visible on the effective record.
                snapshot = {key: submitted.get(key) for key in ('title','reference_no','organisation',
                    'opening_at','closing_at','source','type_of_work','state','location','cbd_name',
                    'distance_from_cbd_km','fit_with','goes_with','assigned_person','assigned_user_id','tender_url',
                    'submitted_at','submitted_by','outcome','specification_document_count')}
                snapshot['recorded_at'] = iso(op.submitted_at)
                op.submission_snapshot = snapshot
                after['submission_snapshot'] = snapshot
            after['submitted_at'] = iso(op.submitted_at)
            # Retain past submission metadata and audit history after restoring/reopening.
            revise(s, t, op, actor, 'workflow', before, after)
    return details(db, cfg, id)


def dashboard(db, cfg, args, *, at=None):
    at = at or now()
    allowed = {'tab','period','days','limit','cursor','q','state','source','type_of_work','fit_with','goes_with','assigned_person',
               'status','max_distance_km','include_unknown_distance','current_only','opening_from','opening_to','shortlisted_only',
               'sort','radius_enabled','electrical_only'}
    if set(args) - allowed:
        raise ValueError('Unknown opportunity filter')
    tab = args.get('tab','opening'); period = args.get('period', 'daily' if tab == 'opening' else 'next' if tab == 'closing_soon' else 'all')
    if tab not in WORKFLOWS | {'closing_soon','all'}:
        raise ValueError('Invalid dashboard tab')
    valid_periods = {'opening': {'daily','weekly','all'}, 'closing_soon': {'next','above','unknown','all'}}
    if period not in valid_periods.get(tab, {'all'}):
        raise ValueError('Invalid period for tab')
    days = q.bounded_int(args.get('days',7),'days',1,365)
    sort = args.get('sort','closing' if tab=='closing_soon' else 'newest')
    if sort not in ('newest','closing'):
        raise ValueError('Invalid sort; use newest or closing')
    limit = q.bounded_int(args.get('limit', min(50,cfg.page_size)), 'limit',1,cfg.page_size)
    cursor = None
    if args.get('cursor'):
        if sort=='newest':
            cursor=q.bounded_int(args['cursor'],'cursor',1,9223372036854775807)
        else:
            try:
                raw=args['cursor']
                if len(raw)>160: raise ValueError()
                value=json.loads(base64.urlsafe_b64decode(raw+'='*(-len(raw)%4)))
                if not isinstance(value,list) or len(value)!=2: raise ValueError()
                stamp=datetime.fromisoformat(value[0])
                if stamp.tzinfo is not None: raise ValueError()
                cursor=(stamp,q.bounded_int(value[1],'cursor',1,9223372036854775807))
            except (ValueError, TypeError, UnicodeError, OverflowError, IndexError):
                raise ValueError('Invalid closing-sort cursor') from None
    max_distance = q.bounded_float(args['max_distance_km'],'max_distance_km',0,20100) if 'max_distance_km' in args else None
    if not q.boolean(args.get('radius_enabled','true'),'radius_enabled'): max_distance=None
    include_unknown = q.boolean(args.get('include_unknown_distance','false'),'include_unknown_distance')
    electrical_only=q.boolean(args.get('electrical_only','false'),'electrical_only')
    current_only = q.boolean(args.get('current_only','true' if tab == 'opening' else 'false'),'current_only')
    shortlisted_only = q.boolean(args.get('shortlisted_only','true'),'shortlisted_only')
    status = args.get('status','all')
    if status not in q.STATUSES | {'all'}:
        raise ValueError('Invalid status filter')
    text_filters = {k:text_value(args[k],k,512).casefold() for k in ('q','state','source','type_of_work','fit_with','goes_with','assigned_person') if args.get(k)}
    with db.transaction() as s:
        config = settings(s).value; zone = ZoneInfo(config['timezone'])
        today = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
        def midnight(d): return datetime.combine(d,time.min,zone).astimezone(timezone.utc).replace(tzinfo=None)
        workflow = func.coalesce(Opportunity.workflow,'opening')
        opening = func.coalesce(Opportunity.opening_override,Tender.published_at,Tender.first_seen_at)
        expiry = func.coalesce(Opportunity.expiry_override,Tender.expires_at)
        source_status = func.coalesce(Opportunity.overrides['status'].as_string(),Tender.status)
        actual_status = case((and_(source_status.in_(['open','unknown']),expiry<=at),'closed'),else_=source_status)
        stmt = select(Tender,Opportunity,q.current_expr()).join(SourceState,SourceState.id==Tender.source_id).outerjoin(Opportunity,Opportunity.tender_id==Tender.id).options(defer(Tender.raw_payload),defer(Tender.documents))
        if tab == 'closing_soon':
            stmt = stmt.where(workflow=='favourite' if shortlisted_only else workflow.in_(['opening','favourite']),actual_status.in_(['open','unknown']))
            boundary = at + timedelta(days=days)
            if period == 'next': stmt = stmt.where(expiry>at,expiry<=boundary)
            elif period == 'above': stmt = stmt.where(expiry>boundary)
            elif period == 'unknown': stmt = stmt.where(expiry.is_(None))
        elif tab != 'all':
            stmt = stmt.where(workflow==tab)
        if tab == 'opening':
            stmt = stmt.where(actual_status.in_(['open','unknown']) if status=='all' else actual_status==status)
            if period != 'all':
                stmt = stmt.where(opening>=midnight(today-timedelta(days=6 if period=='weekly' else 0)),opening<midnight(today+timedelta(days=1)))
        elif status != 'all':
            stmt = stmt.where(actual_status==status)
        if current_only: stmt=stmt.where(q.current_expr())
        if electrical_only: stmt=stmt.where(Tender.electrical_relevant.is_(True))
        if 'opening_from' in args: stmt=stmt.where(opening>=midnight(q.validate_date(args['opening_from'],'opening_from')))
        if 'opening_to' in args: stmt=stmt.where(opening<midnight(q.validate_date(args['opening_to'],'opening_to')+timedelta(days=1)))
        if 'opening_from' in args and 'opening_to' in args and args['opening_from']>args['opening_to']:
            raise ValueError('opening_to must not precede opening_from')
        # Scan bounded chunks only for filters requiring effective values. A sparse page
        # can contain zero results with has_more=true; continue using the supplied cursor.
        def matches(item):
            for key,val in text_filters.items():
                if key=='q':
                    hay=' '.join(str(item.get(k) or '') for k in ('title','description','reference_no','organisation','location','type_of_work','goes_with','fit_with','assigned_person')).casefold()
                    if val not in hay: return False
                elif key=='type_of_work':
                    if val not in str(item.get(key) or '').casefold(): return False
                elif val != str(item.get(key) or '').casefold(): return False
            distance=item['distance_from_cbd_km']
            return max_distance is None or (include_unknown if distance is None else distance<=max_distance)
        results=[]; scanned=0; position=cursor; more=False
        sort_key=func.coalesce(expiry,datetime(9999,12,31,23,59,59))
        if sort=='closing': stmt=stmt.add_columns(sort_key.label('sort_key'))
        cap=max(500,limit+1)
        while scanned < cap and len(results)<limit:
            batch_size=min(100,cap-scanned)
            query=stmt
            if sort=='closing':
                if position:
                    stamp,last_id=position
                    query=query.where(or_(sort_key>stamp,and_(sort_key==stamp,Tender.id<last_id)))
                query=query.order_by(sort_key,Tender.id.desc())
            else:
                if position: query=query.where(Tender.id<position)
                query=query.order_by(Tender.id.desc())
            rows=list(s.execute(query.limit(batch_size+1)))
            if not rows: break
            more=len(rows)>batch_size
            for row in rows[:batch_size]:
                t,op,current=row[:3]
                position=(row[3],t.id) if sort=='closing' else t.id
                scanned+=1
                item=effective(t,op,cfg,config,at=at,current=current,detail=False)
                if 'q' in text_filters:
                    full=(op.overrides if op else {}).get('description',t.description)
                    item['description']=full
                if matches(item):
                    item['description']=(item['description'] or '')[:400]
                    results.append(item)
                if len(results)==limit:
                    more = more or t.id != rows[-1][0].id
                    break
            if not more: break
        next_cursor=None
        if more and position:
            if sort=='closing':
                next_cursor=base64.urlsafe_b64encode(json.dumps([position[0].isoformat(),position[1]],separators=(',',':')).encode()).decode().rstrip('=')
            else: next_cursor=str(position)
        return {'count':len(results),'results':results,'has_more':more,'next_cursor':next_cursor,
                'tab':tab,'period':period,'sort':sort,'timezone':config['timezone'],'scanned':scanned}
