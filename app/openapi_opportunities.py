"""OpenAPI descriptions for the shared Opportunity Alert API."""
from app.openapi_schema import obj, string, integer, boolean, number, array, envelope, ref, endpoint, param, page_schema, timestamp
from app.services.opportunities import TEXT_LIMITS, DEFAULT_OPTIONS, WORKFLOWS


def extend_opportunities(spec):
    schemas=spec['components']['schemas']
    paths=spec['paths']
    id_schema=integer(minimum=1,format='int64')
    version=integer(minimum=0,description='Use version from the latest detail response; stale writes return 409.')
    date_input=string(description='ISO YYYY-MM-DD or offset-aware ISO timestamp. Date-only deadlines end at next local midnight.')
    fields={k:string(minLength=1,maxLength=v) for k,v in TEXT_LIMITS.items()}
    fields.update(opening_at=date_input,closing_at=date_input,submitted_at=date_input,
                  tender_url=string(format='uri',maxLength=4096),status=string(enum=['open','closed','cancelled','awarded','unknown']),
                  latitude=number(minimum=-90,maximum=90),longitude=number(minimum=-180,maximum=180),
                  cbd_latitude=number(minimum=-90,maximum=90),cbd_longitude=number(minimum=-180,maximum=180),
                  distance_from_cbd_km=number(minimum=0,maximum=20100),assigned_user_id=id_schema,
                  specification_document_count=integer(minimum=0,maximum=1000000))
    field_schema=obj(fields); field_schema['additionalProperties']=False
    nullable_fields={k:{**v,'nullable':True} for k,v in fields.items()}
    # Response dates may be date-only, and source description/fields may be missing.
    for key in TEXT_LIMITS:
        nullable_fields[key]=string(nullable=True)
    nullable_fields.update(opening_at=string(nullable=True),closing_at=string(nullable=True),submitted_at=string(nullable=True),
                           status=string(),id=id_schema,source_id=string(),external_id=string(nullable=True),
                           version=version,workflow=string(enum=sorted(WORKFLOWS)),previous_workflow=string(nullable=True),
                           favourite=boolean(),deadline_at=timestamp(),time_left_seconds=integer(nullable=True,minimum=0),
                           is_overdue=boolean(),source_status=string(),closing_precision=string(nullable=True),
                           cbd_distance_origin=string(enum=['manual','unknown','calculated_straight_line']),
                           office_distance_km=number(nullable=True),suggested_fit=string(nullable=True),categories=array(string()),
                           manual_fields=array(string()),missing_fields=array(string()),seen_in_latest_collection=boolean(),
                           first_seen_at=timestamp(),last_seen_at=timestamp(),opening_date_basis=string(),
                           submitted_by=integer(nullable=True),updated_by=integer(nullable=True),workflow_updated_at=timestamp(),
                           fetched_values={'type':'object','additionalProperties':True},source_location_verified=boolean(),
                           documents_endpoint=string(),history_endpoint=string(),documents=array(ref('Document')),
                           supplement={'type':'object','nullable':True,'additionalProperties':True},
                           specification_documents_available=integer(),specification_documents_missing=integer(nullable=True),detail_status=string(),submission_snapshot={'type':'object','nullable':True,'additionalProperties':True})
    refs={'type':'object','additionalProperties':obj({'name':string(),'latitude':number(minimum=-90,maximum=90),'longitude':number(minimum=-180,maximum=180)},('name','latitude','longitude'))}
    settings=obj({'timezone':string(example='Australia/Sydney'),'cbd':refs})
    history=obj({'id':id_schema,'kind':string(),'actor_id':integer(nullable=True),'changes':{'type':'object','additionalProperties':True},'created_at':timestamp(False)})
    schemas.update({'OpportunityFields':field_schema,'Opportunity':obj(nullable_fields,('id','version','workflow','title','manual_fields','missing_fields')),
                    'OpportunityResponse':envelope(result=ref('Opportunity')),
                    'OpportunityPage':envelope(count=integer(),has_more=boolean(),next_cursor=string(nullable=True),results=array(ref('Opportunity')),
                                               tab=string(),period=string(),sort=string(),timezone=string(),scanned=integer()),
                    'OpportunityCreate':obj({'fields':ref('OpportunityFields')},('fields',)),
                    'OpportunityEdit':obj({'version':version,'fields':ref('OpportunityFields'),'reset':array(string(enum=sorted(fields)))},('version',)),
                    'OpportunityWorkflow':obj({'version':version,'workflow':string(enum=sorted(WORKFLOWS|{'restore'}))},('version','workflow')),
                    'OpportunityHistory':history,'OpportunityHistoryPage':page_schema('OpportunityHistory'),
                    'OpportunityOptions':envelope(result=obj({'choices':obj({k:array(string()) for k in DEFAULT_OPTIONS}),
                        'assigned_users':array(obj({'id':id_schema,'name':string()})),'settings':settings})),
                    'OpportunityOptionsUpdate':obj({'values':array(string())},('values',)),
                    'OpportunityOptionsResponse':envelope(result=obj({'field':string(),'values':array(string())})),
                    'OpportunitySettings':settings,'OpportunitySettingsResponse':envelope(result=ref('OpportunitySettings'))})
    page=[param('limit','integer',minimum=1,maximum=100),param('cursor','integer',minimum=1,format='int64')]
    params=[param('tab',enum=['opening','favourite','closing_soon','submitted','discarded','all'],default='opening'),
            param('period',enum=['daily','weekly','all','next','above','unknown'],description='Opening: daily(default)/weekly/all. Closing soon: next(default)/above/unknown/all.'),
            param('days','integer',minimum=1,maximum=365,default=7),param('shortlisted_only','boolean',default=True,description='Closing Soon: false includes unshortlisted opening opportunities.'),
            param('current_only','boolean',description='Defaults true for Opening; false elsewhere.'),
            param('opening_from',format='date'),param('opening_to',format='date'),
            param('status',enum=['all','open','closed','cancelled','awarded','unknown']),param('max_distance_km','number',minimum=0,maximum=20100,description='Optional CBD radius, not office distance.'),
            param('include_unknown_distance','boolean',default=False),param('radius_enabled','boolean',default=True),
            param('electrical_only','boolean',default=False,description='Filter by fetched electrical relevance.'),
            param('sort',enum=['newest','closing'],description='Default closing for Closing Soon, newest otherwise.')] + [param(k,maxLength=512) for k in ('q','state','source','type_of_work','fit_with','goes_with','assigned_person')] + [page[0],param('cursor',description='Pass the returned next_cursor unchanged with the same filters and sort.')]
    idp=[param('id','integer','path',minimum=1,format='int64')]
    def add(path,method,title,schema,*,parameters=(),request=None,permission='tenders.read',status=200,description=''):
        op=endpoint(title,'Opportunities',parameters,schema=schema,description=description+' Required permission: '+permission+'. UserToken only.')
        op['security']=[{'UserToken':[]}]
        op['responses']['429']={'description':'Rate limited','content':{'application/json':{'schema':ref('Envelope')}}}
        op['responses']['409']['description']='Stale opportunity version or conflict; reload before retrying'
        if request: op['requestBody']={'required':True,'content':{'application/json':{'schema':ref(request)}}}
        if status!=200: op['responses'][str(status)]=op['responses'].pop('200')
        paths.setdefault(path,{})[method]=op
        return op
    add('/api/opportunities','get','Dashboard tabs and dynamic filters','OpportunityPage',parameters=params,
        description='No mandatory radius. Cursor pagination; if a sparse filtered page has zero results but has_more=true, continue using next_cursor.')
    add('/api/opportunities','post','Create a manual opportunity','OpportunityResponse',request='OpportunityCreate',permission='tenders.review',status=201)
    add('/api/opportunities/{id}','get','Effective saved and original source details','OpportunityResponse',parameters=idp)
    add('/api/opportunities/{id}','patch','Edit fields or reset to fetched values','OpportunityResponse',parameters=idp,request='OpportunityEdit',permission='tenders.review',description='Only supplied fields change. Reset names remove overrides. Supply coordinate pairs together. Use assigned_user_id OR assigned_person.')
    add('/api/opportunities/{id}/workflow','post','Favourite, discard, submit, restore or reopen','OpportunityResponse',parameters=idp,request='OpportunityWorkflow',permission='tenders.review')
    add('/api/opportunities/{id}/history','get','Opportunity and source revision history','OpportunityHistoryPage',parameters=idp+page)
    op=add('/api/opportunities/{id}/share.png','get','Download WhatsApp-ready PNG','Envelope',parameters=idp,description='Returns image/png, not a JSON envelope. All dashboard fields and bounded summary excerpts; no upstream calls.')
    op['responses']['200']={'description':'PNG image attachment','content':{'image/png':{'schema':string(format='binary')}}}
    add('/api/opportunities/options','get','Reusable dropdown choices and active user names','OpportunityOptions')
    add('/api/opportunities/options/{field}','put','Replace editable custom dropdown choices','OpportunityOptionsResponse',parameters=[param('field','string','path',enum=list(DEFAULT_OPTIONS))],request='OpportunityOptionsUpdate',permission='settings.manage',description='Does not rename previously saved records or delete live source choices.')
    add('/api/opportunities/settings','get','Dashboard timezone and CBD references','OpportunitySettingsResponse')
    add('/api/opportunities/settings','patch','Change dashboard timezone and city reference coordinates','OpportunitySettingsResponse',request='OpportunitySettings',permission='settings.manage',description='CBD values merge by state; null removes a reference. Existing stored manual date-only deadlines retain their original UTC expiry.')
    spec['tags'].append({'name':'Opportunities'})
    spec['info']['description']+=' Opportunity Alert adds shared review, editable values, CBD distances, assignments, history and PNG sharing.'
    return spec
