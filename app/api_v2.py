"""Version 2 REST extensions. Read endpoints never fetch upstream content."""
from datetime import timedelta
import os
import smtplib
from email.message import EmailMessage
from urllib.parse import urlsplit
from flask import request, g, current_app
from sqlalchemy import select, func, delete, or_
from app.api import bp, auth, context, response
from app.errors import NotFound, BusyError
from app.models import Tender, SourceState, now, MATCH_UNCLASSIFIED
from app.models_v2 import User, UserSession, AuditLog, TenderRevision, Favourite, AppSetting, TenderSupplement, email_identity
from app.services import accounts as a, queries as q, settings_service as settings
from app.services.location import haversine_km
from app.services.ingest import record_revision, snapshot
from app.services.filters import business_rejection_reason
from app.services.collector import _geographic_reason, _classification
from app.normalization import iso, digest


def body(*allowed, required=()):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) - set(allowed) or any(key not in data for key in required):
        raise ValueError('Invalid JSON object or missing required fields')
    return data


def actor():
    return g.principal['id']


def target_user(s, id):
    row = s.scalar(select(User).where(User.id == id).with_for_update())
    if row is None:
        raise NotFound('User not found')
    if g.principal['role'] != 'super_admin' and row.role in ('admin','super_admin'):
        raise a.AccountError('Cannot manage an administrator',403)
    return row


def get_tender(s, id, lock=False):
    query = select(Tender).where(Tender.id == id)
    row = s.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise NotFound('Tender not found')
    return row


@bp.post('/auth/login')
def login():
    data = body('email','username','password',required=('password',))
    if ('email' in data) == ('username' in data):
        raise ValueError('Supply one username or email')
    db = current_app.extensions['tender_db']
    return response(result=a.login(db, email=data.get('email'),
                                   username=data.get('username'), password=data['password']))


@bp.post('/auth/refresh')
def refresh():
    data = body('refresh_token', required=('refresh_token',))
    return response(result=a.refresh(current_app.extensions['tender_db'], data['refresh_token']))


@bp.get('/auth/me')
@auth(permission='profile.manage', user_only=True)
def me():
    return response(result={k:v for k,v in g.principal.items() if k!='session_id'})


@bp.post('/auth/logout')
@auth(permission='profile.manage', user_only=True)
def logout():
    a.logout(current_app.extensions['tender_db'], g.principal)
    return response('Logged out')


@bp.post('/auth/change-password')
@auth(permission='profile.manage', user_only=True)
def change_password():
    data = body('current_password','new_password',required=('current_password','new_password'))
    db = current_app.extensions['tender_db']
    a.rate_limit(db, 'password-change', str(actor()), 5, 300)
    a.change_password(db, actor(), data['current_password'], data['new_password'])
    return response('Password changed. Sign in again.')


@bp.post('/auth/forgot-password')
def forgot_password():
    # Optional operator-configured SMTP; no token is ever returned to anonymous callers.
    data = body('email',required=('email',))
    email = a.email_value(data['email'])
    db = current_app.extensions['tender_db']
    a.rate_limit(db,'forgot-global','all',30,3600)
    a.rate_limit(db,'forgot-email',email,3,3600)
    smtp = os.getenv('RESET_SMTP_HOST','').strip()
    sender = os.getenv('RESET_FROM_EMAIL','').strip()
    # Without mail infrastructure, record an internal request; an admin can issue a reset token.
    token = None
    with db.transaction() as s:
        user = s.scalar(select(User).where(User.email_hash==email_identity(email)).with_for_update())
        if user and user.active:
            if smtp and sender:
                token = a.issue_reset(s,user,None)
            else:
                a.audit(s,None,'auth.reset_requested',user_id=user.id)
    if token:
        try:
            msg=EmailMessage()
            msg['Subject']='TEC Tender API password reset'
            msg['From']=sender
            msg['To']=email
            msg.set_content('Use this one-time reset token in the TEC Tender application within 20 minutes:\n'+token+'\nIf you did not request this, ignore this email.')
            with smtplib.SMTP(smtp,int(os.getenv('RESET_SMTP_PORT','587')),timeout=10) as client:
                import ssl
                client.starttls(context=ssl.create_default_context())
                username=os.getenv('RESET_SMTP_USERNAME','')
                if username:
                    client.login(username,os.getenv('RESET_SMTP_PASSWORD',''))
                client.send_message(msg)
        except Exception:
            # Do not echo SMTP errors/credentials or disclose account existence.
            current_app.logger.warning('Password reset email delivery failed; check SMTP configuration')
    return response('If the account exists, recovery instructions or an administrator request will be available.',202)


@bp.post('/auth/reset-password')
def reset_password():
    data=body('token','new_password',required=('token','new_password'))
    a.reset_password(current_app.extensions['tender_db'],data['token'],data['new_password'])
    return response('Password reset. Sign in again.')


@bp.get('/users')
@auth(permission='users.manage', user_only=True)
def users():
    db,cfg=context(); limit,cursor=q.pagination(request.args,cfg)
    with db.transaction() as s:
        stmt=select(User)
        if cursor: stmt=stmt.where(User.id<cursor)
        term=request.args.get('q','').strip()
        if len(term)>200: raise ValueError('q too long')
        if term:
            stmt=stmt.where(or_(User.name.icontains(term,autoescape=True),
                                User.email.icontains(term,autoescape=True),
                                User.username.icontains(term,autoescape=True)))
        rows=list(s.scalars(stmt.order_by(User.id.desc()).limit(limit+1)))
        more=len(rows)>limit; rows=rows[:limit]
        return response(count=len(rows),has_more=more,next_cursor=rows[-1].id if more else None,results=[a.user_dict(x) for x in rows])


@bp.post('/users')
@auth(permission='users.manage', user_only=True)
def create_user():
    data=body('email','username','name','password','role',required=('email','name','password'))
    role=data.get('role','viewer')
    if g.principal['role']!='super_admin' and role not in ('viewer','estimator'):
        return response('Only a super administrator may create administrators',403)
    db,_=context()
    with db.transaction() as s:
        return response('User created',201,result=a.new_user(
            s,data['email'],data['name'],data['password'],role,actor(),
            username=data.get('username')))


@bp.get('/users/<int:id>')
@auth(permission='users.manage', user_only=True)
def user_details(id):
    db,_=context()
    with db.transaction() as s:
        user=s.get(User,id)
        if not user: raise NotFound('User not found')
        return response(result=a.user_dict(user))


@bp.patch('/users/<int:id>')
@auth(permission='users.manage', user_only=True)
def update_user(id):
    data=body('name','username','role','active')
    if not data: raise ValueError('No changes provided')
    db,_=context()
    with db.transaction() as s:
        user=target_user(s,id)
        role=data.get('role',user.role)
        active=q.boolean(data.get('active',user.active),'active')
        if not isinstance(role,str) or role not in a.ROLES: raise ValueError('Invalid role')
        if g.principal['role']!='super_admin' and role not in ('viewer','estimator'):
            return response('Only a super administrator may assign administrator roles',403)
        # No administrator may demote/deactivate their own account; avoid last-admin lockout.
        if id==actor() and (role!=user.role or not active):
            return response('Cannot change your own role or deactivate your own account',409)
        if user.role=='super_admin' and (role!='super_admin' or not active):
            return response('Super administrator demotion/deactivation requires offline administrator review',409)
        if 'name' in data:
            name=data['name']
            if not isinstance(name,str) or not 1<=len(name.strip())<=120: raise ValueError('Invalid name')
            user.name=name.strip()
        username_changed = False
        if 'username' in data:
            previous_username = user.username
            a.change_username(s,user,data['username'])
            username_changed = user.username != previous_username
        if user.role!=role or user.active!=active:
            a.revoke_all(s,id)
        user.role,user.active=role,active
        user.updated_at=now()
        a.audit(s,actor(),'user.updated',user_id=id,role=role,active=active,
                username_changed=username_changed)
        return response(result=a.user_dict(user))


@bp.post('/users/<int:id>/reset-password')
@auth(permission='users.manage', user_only=True)
def admin_reset(id):
    db,_=context()
    a.rate_limit(db,'admin-reset',str(actor()),20,3600)
    with db.transaction() as s:
        user=target_user(s,id)
        # A reset token is a credential. Return once to a verified administrator only.
        return response(result={'token':a.issue_reset(s,user,actor()),'expires_in':1200})


@bp.get('/roles')
@auth(permission='users.manage', user_only=True)
def roles():
    return response(count=len(a.ROLES),results=[{'name':name,'permissions':sorted(perms)} for name,perms in a.ROLES.items()])


@bp.get('/permissions')
@auth(permission='users.manage', user_only=True)
def permissions():
    return response(count=len(a.PERMISSIONS),results=a.PERMISSIONS)


@bp.get('/audit-logs')
@auth(permission='audit.read', user_only=True)
def audit_logs():
    db,cfg=context(); limit,cursor=q.pagination(request.args,cfg)
    with db.transaction() as s:
        stmt=select(AuditLog)
        if cursor: stmt=stmt.where(AuditLog.id<cursor)
        rows=list(s.scalars(stmt.order_by(AuditLog.id.desc()).limit(limit+1))); more=len(rows)>limit; rows=rows[:limit]
        return response(count=len(rows),has_more=more,next_cursor=rows[-1].id if more else None,
            results=[{'id':r.id,'actor_id':r.actor_id,'action':r.action,'details':r.details,'created_at':iso(r.created_at)} for r in rows])


@bp.get('/tenders/filters')
@auth()
def tender_filters():
    db,cfg=context()
    with db.transaction() as s:
        # JSON category values, not raw user-supplied SQL or feed HTML.
        if s.bind.dialect.name in ('mysql','mariadb'):
            # DISTINCT cast is compatible with MySQL/MariaDB JSON implementations.
            from sqlalchemy import cast, Text
            values=s.scalars(select(cast(Tender.categories,Text)).distinct())
            import json
            categories=sorted({c for row in values for c in json.loads(row or '[]') if isinstance(c,str)})
        else:
            cat=func.json_each(Tender.categories).table_valued('key','value').alias('cat')
            from sqlalchemy import true
            categories=sorted(s.scalars(select(cat.c.value).select_from(Tender).join(cat,true()).distinct()))
        return response(result={'defaults':settings.filter_defaults(cfg),'states':sorted(q.STATES),'statuses':sorted(q.STATUSES),
            'categories':categories,'sources':[{'id':x.id,'name':x.name,'enabled':x.enabled} for x in cfg.sources.values()]})


@bp.get('/tenders/<int:id>/documents')
@auth()
def documents(id):
    db,_=context(); item=q.tender_detail(db,id)
    return response(result={'tender_id':id,'declared_count':item['specification_document_count'],'available_count':len(item['documents'] or []),
        'missing_count':item['specification_documents_missing'],'documents':item['documents'],
        'original_tender_url':item['tender_url'],'access_status':'feed_and_authorised_supplement_links' if item.get('supplement') else 'feed_links_only','note':'Additional documents may require authorised supplier access. No files are downloaded by this API.'})


@bp.get('/tenders/<int:id>/history')
@auth()
def history(id):
    db,cfg=context(); limit,cursor=q.pagination(request.args,cfg)
    with db.transaction() as s:
        get_tender(s,id)
        stmt=select(TenderRevision).where(TenderRevision.tender_id==id)
        if cursor: stmt=stmt.where(TenderRevision.id<cursor)
        rows=list(s.scalars(stmt.order_by(TenderRevision.id.desc()).limit(limit+1))); more=len(rows)>limit; rows=rows[:limit]
        return response(count=len(rows),has_more=more,next_cursor=rows[-1].id if more else None,
            results=[{'id':r.id,'kind':r.kind,'changes':r.changes,'created_at':iso(r.created_at)} for r in rows])


@bp.post('/tenders/<int:id>/refresh')
@auth(permission='collection.run', user_only=True)
def refresh_tender(id):
    # No unsupported detail scraping. Queue the next eligible source collection.
    db,cfg=context()
    with db.transaction() as s:
        item=get_tender(s,id)
        spec=cfg.sources.get(item.source_id)
        if not spec or not spec.enabled: raise BusyError('Source is disabled')
        state=s.scalar(select(SourceState).where(SourceState.id==item.source_id).with_for_update())
        if not state: raise NotFound('Source not initialized')
        if not state.active_run_id and not state.last_error:
            earliest=(state.last_attempt_at+timedelta(seconds=spec.interval_seconds)) if state.last_attempt_at else now()
            state.next_fetch_at=max(now(),earliest)
            # Request a full feed at next scheduled run; never bypass backoff.
            state.feed_etag=state.feed_last_modified=state.feed_url=None
        a.audit(s,actor(),'tender.refresh_requested',tender_id=id,source_id=item.source_id)
        return response('Source refresh requested; respects provider interval and backoff',202,
            result={'source_id':item.source_id,'next_fetch_at':iso(state.next_fetch_at),'active_run_id':state.active_run_id,'mode':'structured_feed_only'})


@bp.patch('/tenders/<int:id>/location')
@auth(permission='tenders.review', user_only=True)
def location(id):
    data=body('latitude','longitude','state','country','address','evidence','route_via_ors',required=('latitude','longitude','state','address','evidence'))
    db,cfg=context()
    consent=data.get('route_via_ors',False)
    if type(consent) is not bool:
        raise ValueError('route_via_ors must be a boolean')
    if consent and (not cfg.enrich_after_fetch or not cfg.ors_ready):
        raise ValueError('Enable post-fetch routing before requesting a road route')
    if cfg.base_latitude is None or cfg.base_longitude is None:
        raise ValueError('Configure verified office coordinates before manually verifying a location')
    lat=q.bounded_float(data['latitude'],'latitude',-90,90); lon=q.bounded_float(data['longitude'],'longitude',-180,180)
    state=data['state']; country=data.get('country','Australia')
    if not isinstance(state,str) or state not in q.STATES or not isinstance(country,str) or country not in ('Australia','AU','AUS'):
        raise ValueError('Provide an Australian state and country')
    for field,maxlen in [('address',512),('evidence',1000)]:
        if not isinstance(data[field],str) or not 1<=len(data[field].strip())<=maxlen: raise ValueError(f'Invalid {field}')
    # Restrict obviously implausible Australia coordinates. Operator must verify actual site.
    if not (-45<=lat<=-9 and 110<=lon<=155): raise ValueError('Coordinates outside mainland/Tasmania Australian bounds')
    d=haversine_km(cfg.base_latitude,cfg.base_longitude,lat,lon)
    match={'verified':True,'manual':True,'actor_id':actor(),'country':'Australia','state':state,'location':data['address'].strip(),
           'distance_km':d,'distance_min_km':d,'distance_max_km':d,'evidence':data['evidence'].strip(),
           'base_latitude':cfg.base_latitude,'base_longitude':cfg.base_longitude,'verified_at':iso(now()),
           'sites':[{'latitude':lat,'longitude':lon,'precision':'manual','location':data['address'].strip()}]}
    with db.transaction() as s:
        row=get_tender(s,id,True); before=snapshot(row)
        if consent:
            from app.services.route_worker import PROTECTED
            from app.models_v2 import Opportunity
            op=s.get(Opportunity,row.id)
            if (row.source_id in ('manual','nt_tenders') or row.distance_source=='manual'
                    or (op and PROTECTED.intersection(op.overrides or {}))):
                raise ValueError('Cannot auto-route a private override, NT mirror or manual distance.')
            match['route_via_ors']=True
            queue=s.get(AppSetting,'confirmed_route_change',with_for_update=True)
            if queue is None:
                queue=AppSetting(key='confirmed_route_change')
                s.add(queue)
            queue.value={'revision':digest([row.id,match['verified_at']])}
        row.latitude,row.longitude,row.state,row.country,row.location=lat,lon,state,'Australia',match['location']
        row.distance_km=row.distance_min_km=row.distance_max_km=d
        row.location_verified,row.location_precision,row.location_details=True,'manual',match
        normalized={c.name:getattr(row,c.name) for c in Tender.__table__.columns}
        reason=business_rejection_reason(normalized,cfg,now())
        row.match_reason=reason or _geographic_reason(normalized,cfg,match)
        row.match_status=MATCH_UNCLASSIFIED if reason else _classification(row.match_reason)
        row.updated_at=now()
        # Force the next feed hash comparison; manual override will be retained.
        row.content_hash=digest(['manual',row.id,match])
        record_revision(s,row,before,'manual_location',actor_id=actor())
        a.audit(s,actor(),'tender.location_verified',tender_id=id,route_via_ors=consent)
    return response(result=q.tender_detail(db,id))


@bp.delete('/tenders/<int:id>/location')
@auth(permission='tenders.review', user_only=True)
def clear_location(id):
    db,_=context()
    with db.transaction() as s:
        row=get_tender(s,id,True); before=snapshot(row)
        if not (row.location_details or {}).get('manual'):
            raise ValueError('No manual verification to clear')
        row.latitude=row.longitude=row.distance_km=row.distance_min_km=row.distance_max_km=None
        row.state=row.location=row.location_precision=row.location_details=None
        row.location_verified=False; row.match_status='needs_review'; row.match_reason='location_enrichment_pending'; row.updated_at=now()
        row.content_hash=digest(['clear_manual',row.id,iso(now())]); record_revision(s,row,before,'manual_location_cleared',actor_id=actor())
        a.audit(s,actor(),'tender.location_cleared',tender_id=id)
    return response('Manual verification cleared; next full feed will restore source location')


@bp.get('/favourites')
@auth(permission='favourites.manage', user_only=True)
def favourites():
    db,cfg=context(); limit,cursor=q.pagination(request.args,cfg)
    with db.transaction() as s:
        stmt=select(Tender,q.current_expr()).join(Favourite,Favourite.tender_id==Tender.id).join(SourceState,SourceState.id==Tender.source_id).where(Favourite.user_id==actor())
        if cursor: stmt=stmt.where(Tender.id<cursor)
        rows=list(s.execute(stmt.order_by(Tender.id.desc()).limit(limit+1))); more=len(rows)>limit; rows=rows[:limit]
        return response(count=len(rows),has_more=more,next_cursor=rows[-1][0].id if more else None,results=[q.tender_dict(*row) for row in rows])


@bp.put('/favourites/<int:id>')
@auth(permission='favourites.manage', user_only=True)
def favourite_add(id):
    db,_=context()
    with db.transaction() as s:
        # Serialize additions per user to make PUT idempotent.
        s.scalar(select(User.id).where(User.id==actor()).with_for_update()); get_tender(s,id,lock=True)
        if s.get(Favourite,(actor(),id)) is None: s.add(Favourite(user_id=actor(),tender_id=id))
    return response('Favourite saved')


@bp.delete('/favourites/<int:id>')
@auth(permission='favourites.manage', user_only=True)
def favourite_delete(id):
    db,_=context()
    with db.transaction() as s:
        s.execute(delete(Favourite).where(Favourite.user_id==actor(),Favourite.tender_id==id))
    return response('Favourite removed')


@bp.get('/worker/status')
@auth()
def worker():
    db,cfg=context()
    return response(result=settings.worker_status(db,cfg))


@bp.get('/settings/filters')
@auth()
def filter_settings():
    _,cfg=context(); return response(result=settings.filter_defaults(cfg))


@bp.patch('/settings/filters')
@auth(permission='settings.manage', user_only=True)
def filter_settings_update():
    db,cfg=context(); data=body('radius_km','radius_enabled','electrical_only','states','country','statuses','include_unknown')
    with db.transaction() as s:
        settings.set_filters(s,data,cfg); a.audit(s,actor(),'settings.filters_changed',fields=sorted(data))
    return response(result=settings.filter_defaults(settings.effective_config(db,current_app.config['TENDER_SETTINGS'])))


@bp.get('/settings/collection')
@auth()
def collection_settings():
    db,cfg=context()
    return response(result={'poll_seconds':min(cfg.poll_seconds,10),'sources':q.list_sources(db,cfg),
        'vendorpanel_min_interval_seconds':cfg.vendorpanel_min_interval,'geo_checks_per_run':cfg.geo_checks_per_run})


@bp.patch('/sources/<source_id>')
@auth(permission='sources.manage', user_only=True)
def source_update(source_id):
    db,cfg=context(); data=body('enabled','interval_seconds')
    with db.transaction() as s:
        settings.set_source(s,cfg,source_id,data); a.audit(s,actor(),'source.settings_changed',source_id=source_id,fields=sorted(data))
    updated=settings.effective_config(db,current_app.config['TENDER_SETTINGS'])
    with db.transaction() as s:
        return response(result=q.source_dict(updated.sources[source_id],s.get(SourceState,source_id),updated))


@bp.patch('/settings/collection')
@auth(permission='settings.manage', user_only=True)
def collection_settings_update():
    data=body('source_id','enabled','interval_seconds',required=('source_id',))
    source_id=data.pop('source_id')
    if not isinstance(source_id,str): raise ValueError('Invalid source_id')
    db,cfg=context()
    with db.transaction() as s:
        settings.set_source(s,cfg,source_id,data); a.audit(s,actor(),'source.settings_changed',source_id=source_id,fields=sorted(data))
    updated=settings.effective_config(db,current_app.config['TENDER_SETTINGS'])
    return response(result={'sources':q.list_sources(db,updated),'vendorpanel_min_interval_seconds':updated.vendorpanel_min_interval,
        'poll_seconds':min(updated.poll_seconds,10),'geo_checks_per_run':updated.geo_checks_per_run})


@bp.patch('/tenders/<int:id>/details')
@auth(permission='tenders.review', user_only=True)
def supplement_tender(id):
    from app.normalization import valid_url
    data=body('project_scope','contact','submission_requirements','notes','documents','evidence',required=('evidence',))
    evidence=data['evidence']
    if not isinstance(evidence,str) or not 1<=len(evidence.strip())<=1000:
        raise ValueError('Provide a source/evidence description for authorised information')
    for key in ('project_scope','contact','submission_requirements','notes'):
        if key in data and (not isinstance(data[key],str) or len(data[key])>16000):
            raise ValueError(f'Invalid {key}; maximum 16000 characters')
    if 'documents' in data:
        if not isinstance(data['documents'],list) or len(data['documents'])>100:
            raise ValueError('Provide at most 100 authorised document links')
        docs=[]
        for doc in data['documents']:
            if not isinstance(doc,dict) or set(doc)-{'url','name','content_type','kind'} or not isinstance(doc.get('url'),str):
                raise ValueError('Invalid document metadata')
            url=valid_url(doc['url'])
            if not url or not url.startswith('https://') or len(url)>4096:
                raise ValueError('Document links must use HTTPS')
            values={k:doc.get(k,'') for k in ('name','content_type','kind')}
            if any(not isinstance(v,str) or len(v)>255 for v in values.values()): raise ValueError('Invalid document metadata')
            docs.append(dict(values,url=url,origin='authorised_manual'))
        data['documents']=list({doc['url']:doc for doc in docs}.values())
    db,_=context()
    with db.transaction() as s:
        get_tender(s,id,True)
        extra=s.get(TenderSupplement,id)
        before=dict(extra.data) if extra else {}
        merged=dict(before,**data)
        if extra is None:
            s.add(TenderSupplement(tender_id=id,data=merged,updated_by=actor(),updated_at=now()))
        else:
            extra.data,extra.updated_by,extra.updated_at=merged,actor(),now()
        changes={k:{'before':before.get(k),'after':v} for k,v in merged.items() if before.get(k)!=v}
        if changes: s.add(TenderRevision(tender_id=id,kind='manual_detail',changes=changes,actor_id=actor()))
        a.audit(s,actor(),'tender.details_supplemented',tender_id=id,fields=sorted(data))
    return response(result=q.tender_detail(db,id))


@bp.route('/tenders/combined/<int:combined_id>/favorite', methods=['PUT', 'DELETE'])
@auth(permission='favourites.manage', user_only=True)
def combined_favorite(combined_id):
    """Resolve NT by source and stable identity, never by matching numeric IDs."""
    from app.models import NTTender
    if not 2 <= combined_id <= 9007199254740991:
        raise ValueError('Invalid combined ID')
    raw_id, shared = divmod(combined_id, 2)
    db, _ = context()
    adding = request.method == 'PUT'
    with db.transaction() as s:
        s.scalar(select(User.id).where(User.id == actor()).with_for_update())
        if shared:
            stmt = select(Tender.id).where(Tender.id == raw_id, Tender.source_id != 'nt_tenders')
        else:
            stmt = select(Tender.id).join(NTTender, (NTTender.identity_key == Tender.identity_key)
                & (NTTender.source_id == Tender.source_id)).where(
                    NTTender.id == raw_id, Tender.source_id == 'nt_tenders')
        key = s.scalar(stmt.with_for_update())
        if key is None:
            raise NotFound('Tender unavailable or missing workflow identity. Run init.')
        star = s.get(Favourite, (actor(), key))
        if adding and star is None:
            s.add(Favourite(user_id=actor(), tender_id=key))
            a.audit(s, actor(), 'favourite.added', tender_id=key)
        elif not adding and star is not None:
            s.delete(star)
            a.audit(s, actor(), 'favourite.removed', tender_id=key)
    return response(result=dict(combined_id=combined_id, opportunity_id=key, personal_favorite=adding))


@bp.post('/sources/notice-import')
@auth(permission='sources.manage', user_only=True)
def authorised_notice_import():
    """An admin can submit an approved notice export. Never accept portal sessions."""
    from app.services.notice_import import current_listings,import_groups
    db,cfg=context()
    data=body('csv', required=('csv',))
    if not isinstance(data['csv'],str):
        raise ValueError('Supply notice CSV text')
    a.rate_limit(db,'notice-import',str(actor()),20,300)
    groups=current_listings(cfg,data['csv'].encode('utf8'))
    with db.transaction() as session:
        a.audit(session,actor(),'sources.notice_import_requested',
                counts={sid:len(rows) for sid,rows in groups.items()})
    jobs=import_groups(db,cfg,groups)
    return response(result=[dict(source_id=j['source_id'],job_id=j['id'],
            received=j['result']['received'],new=j['result']['new'],
            updated=j['result']['updated']) for j in jobs])
