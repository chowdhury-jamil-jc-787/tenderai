"""Opportunity Alert REST routes, separate from legacy personal tender APIs."""
from flask import request, g, send_file
from sqlalchemy import select
from app.api import bp, auth, context, response
from app.api_v2 import body
from app.models_v2 import TenderRevision
from app.normalization import iso
from app.services import opportunities as o, queries as q
from app.services.accounts import rate_limit


@bp.get('/opportunities')
@auth(user_only=True)
def opportunities_list():
    db,cfg=context()
    return response(**o.dashboard(db,cfg,request.args))


@bp.post('/opportunities')
@auth(permission='tenders.review',user_only=True)
def opportunity_create():
    data=body('fields',required=('fields',)); db,cfg=context()
    return response('Opportunity created',201,result=o.create(db,cfg,g.principal['id'],data['fields']))


@bp.get('/opportunities/<int:id>')
@auth(user_only=True)
def opportunity_detail(id):
    db,cfg=context()
    return response(result=o.details(db,cfg,id))


@bp.patch('/opportunities/<int:id>')
@auth(permission='tenders.review',user_only=True)
def opportunity_edit(id):
    data=body('version','fields','reset',required=('version',)); db,cfg=context()
    return response(result=o.edit(db,cfg,id,g.principal['id'],data['version'],data.get('fields',{}),data.get('reset',[])))


@bp.post('/opportunities/<int:id>/workflow')
@auth(permission='tenders.review',user_only=True)
def opportunity_workflow(id):
    data=body('version','workflow',required=('version','workflow')); db,cfg=context()
    return response(result=o.transition(db,cfg,id,g.principal['id'],data['version'],data['workflow']))


@bp.get('/opportunities/<int:id>/history')
@auth(user_only=True)
def opportunity_history(id):
    db,cfg=context(); limit,cursor=q.pagination(request.args,cfg)
    with db.transaction() as s:
        o.get_pair(s,id)
        stmt=select(TenderRevision).where(TenderRevision.tender_id==id)
        if cursor: stmt=stmt.where(TenderRevision.id<cursor)
        rows=list(s.scalars(stmt.order_by(TenderRevision.id.desc()).limit(limit+1)))
        more=len(rows)>limit; rows=rows[:limit]
        return response(count=len(rows),has_more=more,next_cursor=rows[-1].id if more else None,
                        results=[{'id':r.id,'kind':r.kind,'actor_id':r.actor_id,'changes':r.changes,'created_at':iso(r.created_at)} for r in rows])


@bp.get('/opportunities/<int:id>/share.png')
@auth(user_only=True)
def opportunity_share(id):
    from app.services.opportunity_image import render_png
    db,cfg=context()
    rate_limit(db,'opportunity-png',str(g.principal['id']),20,60)
    record=o.details(db,cfg,id)
    with db.transaction() as s: zone=o.settings(s).value['timezone']
    return send_file(render_png(record,zone),mimetype='image/png',as_attachment=True,
                     download_name=f'opportunity-{id}.png',max_age=0)


@bp.get('/opportunities/options')
@auth(user_only=True)
def opportunity_options():
    db,cfg=context(); return response(result=o.options(db,cfg))


@bp.put('/opportunities/options/<field>')
@auth(permission='settings.manage',user_only=True)
def opportunity_options_update(field):
    data=body('values',required=('values',)); db,_=context()
    return response(result={'field':field,'values':o.update_options(db,g.principal['id'],field,data['values'])})


@bp.get('/opportunities/settings')
@auth(user_only=True)
def opportunity_settings():
    db,_=context()
    with db.transaction() as s: return response(result=o.settings(s).value)


@bp.patch('/opportunities/settings')
@auth(permission='settings.manage',user_only=True)
def opportunity_settings_update():
    data=body('timezone','cbd'); db,_=context()
    return response(result=o.update_settings(db,g.principal['id'],data))
