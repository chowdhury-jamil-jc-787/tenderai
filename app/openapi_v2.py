"""OpenAPI V2 extensions with request bodies, access rules and typed responses."""
from app.openapi_schema import obj, string, integer, boolean, number, array, timestamp, envelope, ref, page_schema, endpoint, param, STATES, STATUSES, MATCH_STATUSES
from app.services.accounts import ROLES, PERMISSIONS


def extend_spec(spec):
    spec['info'] = {'title':'TEC Tender API V2','version':'2.0.0',
        'description':'Collect permitted structured feed records into MySQL. Driving lookups may run on read requests. '
            'For human users, POST /api/auth/login with username or email and password, then Authorize using UserToken and the returned access_token (without Bearer). '
            'Legacy integration keys are optional. Public feeds may omit project sites and documents; no authenticated scraping. '
            'Classification is a collection-time snapshot; dynamic query filters are independent.'}
    schemas=spec['components']['schemas']
    paths=spec['paths']
    schemes=spec['components']['securitySchemes']
    schemes['UserToken']={'type':'http','scheme':'bearer','description':'Opaque access token from /api/auth/login; expires in 15 minutes.'}
    schemes['ReadKey']['description']='Optional legacy integration read key. Do not embed in web/mobile apps.'
    schemes['AdminKey']['description']='Optional legacy integration admin key; cannot manage user accounts.'
    for methods in paths.values():
        for operation in methods.values():
            if operation.get('security'):
                operation['security'].insert(0,{'UserToken':[]})
            operation['responses']['429']={'description':'Rate limited; retry later','content':{'application/json':{'schema':ref('Envelope')}}}
    nullable=string(nullable=True)
    id_schema=integer(format='int64',minimum=1)
    role=string(enum=list(ROLES))
    email=string(format='email',maxLength=254)
    username=string(minLength=1,maxLength=120,pattern=r'^[A-Za-z0-9_.-]+$',example='jamil',
        description='Case-insensitive username. Letters, digits, dots, underscores and hyphens. Existing database length limits apply.')
    optional_username=dict(username,nullable=True,
        description='Optional for accounts where the database permits NULL. Use null for email-only login.')
    login_request=dict(obj({
        'email':string(maxLength=254,example='user@example.com',
            description='Registered email. Older clients may also send a username in this field.'),
        'username':username,
        'password':string(format='password',writeOnly=True,maxLength=128),
    },('password',)),additionalProperties=False,
        oneOf=[{'required':['email']},{'required':['username']}],
        description='Provide the password and exactly one of email or username.')
    password=string(format='password',minLength=15,maxLength=128,writeOnly=True)
    token=string(minLength=20,maxLength=128,writeOnly=True)
    user=obj({'id':id_schema,'email':email,
        'username':string(nullable=True,description='Stored username, or null for an email-only account.'),
        'name':string(),'role':role,'active':boolean(),
        'permissions':array(string(enum=PERMISSIONS)),'created_at':timestamp(False),'updated_at':timestamp(False)},
        ('id','email','username','name','role','active','permissions'))
    doc=obj({'url':string(format='uri'),'name':string(),'content_type':string(),'kind':string(),'origin':string()},('url',))
    supplement=obj({'project_scope':string(maxLength=16000),'contact':string(maxLength=16000),
        'submission_requirements':string(maxLength=16000),'notes':string(maxLength=16000),
        'evidence':string(maxLength=1000),'documents':array(ref('Document'))})
    filter_props={'radius_km':number(minimum=0,maximum=20000),'radius_enabled':boolean(),
        'electrical_only':boolean(),'states':array(string(enum=STATES)),'country':string(maxLength=80),
        'statuses':array(string(enum=STATUSES)),'include_unknown':boolean()}
    source_props={'enabled':boolean(),'interval_seconds':integer(minimum=60,maximum=86400)}
    schemas.update({
        'User':user,'UserPage':page_schema('User'),'UserResponse':envelope(result=ref('User')),
        'LoginRequest':login_request,
        'RefreshRequest':obj({'refresh_token':token},('refresh_token',)),
        'EmailRequest':obj({'email':email},('email',)),
        'PasswordChange':obj({'current_password':string(format='password',writeOnly=True,maxLength=128),'new_password':password},('current_password','new_password')),
        'PasswordResetRequest':obj({'token':token,'new_password':password},('token','new_password')),
        'TokenResponse':envelope(result=obj({'access_token':string(),'refresh_token':string(),'token_type':string(example='Bearer'),
            'expires_in':integer(example=900),'session_expires_at':timestamp(False),'user':ref('User')})),
        'CreateUser':dict(obj({'email':email,'username':optional_username,'name':string(minLength=1,maxLength=120),
            'password':password,'role':role},('email','name','password')),additionalProperties=False),
        'UpdateUser':dict(obj({'name':string(minLength=1,maxLength=120),'username':optional_username,
            'role':role,'active':boolean()}),additionalProperties=False,minProperties=1),
        'ResetIssued':envelope(result=obj({'token':string(),'expires_in':integer(example=1200)})),
        'RolesResponse':envelope(count=integer(),results=array(obj({'name':role,'permissions':array(string(enum=PERMISSIONS))}))),
        'PermissionsResponse':envelope(count=integer(),results=array(string(enum=PERMISSIONS))),
        'Document':doc,'Supplement':supplement,
        'DocumentResponse':envelope(result=obj({'tender_id':id_schema,'declared_count':integer(nullable=True),'available_count':integer(),
            'missing_count':integer(nullable=True),'documents':array(ref('Document')),'original_tender_url':nullable,'access_status':string(),'note':string()})),
        'Revision':obj({'id':id_schema,'kind':string(),'changes':{'type':'object','additionalProperties':True},'created_at':timestamp(False)}),
        'RevisionPage':page_schema('Revision'),
        'AuditRecord':obj({'id':id_schema,'actor_id':integer(nullable=True),'action':string(),'details':{'type':'object'},'created_at':timestamp(False)}),
        'AuditPage':page_schema('AuditRecord'),
        'VerifyLocation':obj({'latitude':number(minimum=-45,maximum=-9),'longitude':number(minimum=110,maximum=155),
            'state':string(enum=STATES),'country':string(example='Australia'),'address':string(minLength=1,maxLength=512),
            'route_via_ors':{'type':'boolean','default':False,'description':'Allow the worker to send this confirmed worksite point to ORS for both driving directions.'},
            'evidence':string(minLength=1,maxLength=1000)},('latitude','longitude','state','address','evidence')),
        'SupplementRequest':dict(supplement,required=['evidence']),
        'FilterSettings':obj(filter_props),
        'FilterDefaults':obj({**filter_props,'base_address':string(),'base_latitude':number(nullable=True),'base_longitude':number(nullable=True)}),
        'FilterResponse':envelope(result=ref('FilterDefaults')),
        'FilterOptions':envelope(result=obj({'defaults':ref('FilterDefaults'),'states':array(string()),'statuses':array(string()),
            'categories':array(string()),'sources':array(obj({'id':string(),'name':string(),'enabled':boolean()}))})),
        'SourceSettings':obj(source_props),
        'CollectionSettings':obj({'source_id':string(example='vendorpanel'),**source_props},('source_id',)),
        'CollectionSettingsResponse':envelope(result=obj({'poll_seconds':integer(),'sources':array(ref('Source')),
            'vendorpanel_min_interval_seconds':integer(),'geo_checks_per_run':integer()})),
        'WorkerResponse':envelope(result=obj({'state':string(),'healthy':boolean(),'heartbeat_at':timestamp(),
            'age_seconds':integer(),'source_id':nullable,'last_error':nullable,
            'enrichment_mode':string(),'processing_phase':string(),
            'site_refresh':{'type':'object','additionalProperties':True}})),
        'RefreshTenderResponse':envelope(result=obj({'source_id':string(),'next_fetch_at':timestamp(),'active_run_id':integer(nullable=True),'mode':string()})),
    })
    # Existing schemas describe the expanded response fields too.
    for name in ('Tender','TenderDetail'):
        schemas[name]['properties'].update(electrical_relevant=boolean(nullable=True),specification_document_count=integer(nullable=True,minimum=0))
        schemas[name]['required']+=['electrical_relevant','specification_document_count']
        schemas[name]['properties']['match_status']['description']='Collection-time scope classification, not a permanent eligibility filter.'
    schemas['TenderDetail']['properties'].update(documents=array(ref('Document')),detail_source=string(),detail_status=string(enum=['feed_only','supplemented']),
        specification_documents_available=integer(minimum=0),specification_documents_missing=integer(nullable=True),missing_fields=array(string()),
        detail_last_synced_at=timestamp(),supplement={'type':'object','nullable':True},supplement_updated_at=timestamp(),
        detail_availability=obj({'fields': {'type':'object','additionalProperties':obj({'available':boolean(),'origin':string(),'verified':boolean()})},
            'additional_fields_missing':array(string()),'documents':obj({'declared_count':integer(nullable=True),
                'available_links':integer(minimum=0),'missing_count':integer(nullable=True),'status':string(),
                'files_downloaded':boolean()}),'original_tender_url':string(nullable=True),'provider_detail_access':string()}))
    schemas['CollectionSummary']['properties'].update(not_modified=boolean(),location_cache_hits=integer(),
        retained_candidates=integer(description='Unique rows retained after the collection policy'),discarded=integer(description='Non-electrical entries skipped before persistence'),
        classification_counts=obj({name:integer(minimum=0) for name in MATCH_STATUSES}))
    schemas['TenderStats']['properties'].update(current_all_open=integer(),electrical_total=integer(),
        current_open=integer(description='Current count matching the configurable default list'),
        current_candidates=integer(description='Sum of stored confirmed, needs-review and rejected open classifications'))
    schemas['HealthResponse']['properties']['result']['properties']['api_version']=string(example='2.0.0')
    schemas['Source']['properties']['format']['enum'] += ['sa_html','tamworth_html','sl360_public']
    schemas['Source']['properties'].update(scheduled_reader=string(nullable=True),
        last_collection_method=string(nullable=True),supplier_access_configured=boolean(nullable=True),
        last_full_fetch_at=timestamp(),consecutive_failures=integer(minimum=0))
    # Replace misleading V1 query documentation.
    for path in ('/api/tenders','/api/tenders/latest','/api/tenders/review','/api/tenders/rejected'):
        op=paths[path]['get']; filters=op['parameters']
        for p in filters:
            if p['name']=='state': p['schema']['enum']=STATES+['all']
            if p['name']=='status': p['schema']['enum']=STATUSES+['all'];p['description']='Open by default for current records; all disables lifecycle filtering.'
            if p['name']=='max_distance_km': p['description']='Independent maximum upper distance bound; may exceed the office default.'
            if p['name']=='current_only': p['description']='True: latest successful feed membership of enabled sources; false includes stored history.'
            if p['name']=='location_verified': p['description']='Filter by recorded geographical evidence.'
            if p['name']=='match_reason': p['description']='Exact collection-time classification reason.'
        filters.extend([param('scope',enum=['default','all'],default='default',description='all disables office defaults; current/open still default unless overridden.'),
            param('radius_enabled','boolean',description='false disables radius restriction immediately.'),
            param('electrical_only','boolean',description='Override the office electrical preference.'),
            param('include_unknown_location','boolean',description='Include unknown or boundary-overlapping locations, not definitely outside.'),
            param('match_status',enum=MATCH_STATUSES+['all'],description='Optional snapshot classification; review/rejected endpoints have fixed classes.')])
        op['summary']='List stored tenders with optional filters' if path in ('/api/tenders','/api/tenders/latest') else op['summary']
        op['description']='Dynamic filters are applied to MySQL without another collection. Use scope=all&current_only=false&status=all for every stored record. Review/rejected use the saved snapshot class.'
    paths['/api/sources/{source_id}/fetch']['post']['description']='Collect eligible records when due. Apply electrical selection before persistence. Retain previous data on failure; respect intervals and Retry-After. Returns 409 when not due.'
    paths['/api/tenders/stats']['get']['description']='Total stored history, configurable default count, all current open count, electrical total and snapshot classification counts.'
    id_param=[param('id','integer',location='path',format='int64',minimum=1)]
    source_param=[param('source_id',location='path',example='vendorpanel')]
    page=[param('limit','integer',minimum=1,maximum=500),param('cursor','integer',minimum=1,format='int64')]
    def add(path,method,title,tag,*,schema='Envelope',request=None,parameters=(),permission=None,public=False,legacy=False,status=200,description=''):
        op=endpoint(title,tag,parameters,public=public,schema=schema,description=description)
        if not public:
            op['security']=[{'UserToken':[]}]+([{'ReadKey':[]},{'AdminKey':[]}] if legacy else [])
            if permission: op['description']+=' Required permission: '+permission+'.'
        if request:
            op['requestBody']={'required':True,'content':{'application/json':{'schema':ref(request)}}}
        if status!=200:
            op['responses'][str(status)]=op['responses'].pop('200')
        op['responses']['429']={'description':'Too many requests','content':{'application/json':{'schema':ref('Envelope')}}}
        paths.setdefault(path,{})[method]=op
    schemas['NoticeImportRequest']=dict(obj({'csv':string(maxLength=65536)},('csv',)),additionalProperties=False)
    add('/api/sources/notice-import','post','Import authorised WA, SA or Tamworth notices','Sources',
        request='NoticeImportRequest',permission='sources.manage',
        description='One complete export of open notices with closing dates. Maximum JSON body 65536 bytes.')
    add('/api/auth/login','post','Sign in with username or email','Authentication',
        schema='TokenResponse',request='LoginRequest',public=True,
        description='Provide exactly one login identity and the existing password. Both login methods share account rate limits.')
    paths['/api/auth/login']['post']['requestBody']['content']['application/json']['examples']={
        'username_login':{'summary':'Username and password',
            'value':{'username':'jamil','password':'example-password'}},
        'email_login':{'summary':'Email and password',
            'value':{'email':'user@example.com','password':'example-password'}},
    }
    add('/api/auth/refresh','post','Rotate access and refresh tokens','Authentication',schema='TokenResponse',request='RefreshRequest',public=True,description='Serialize refresh requests. Reuse of a consumed token revokes the session.')
    add('/api/auth/me','get','Current user','Authentication',schema='UserResponse',permission='profile.manage')
    add('/api/auth/logout','post','Revoke current session','Authentication',permission='profile.manage')
    add('/api/auth/change-password','post','Change password and revoke sessions','Authentication',request='PasswordChange',permission='profile.manage')
    add('/api/auth/forgot-password','post','Request password recovery','Authentication',request='EmailRequest',public=True,status=202,description='Optional SMTP sends reset token; otherwise administrator request is logged. No account existence is disclosed.')
    add('/api/auth/reset-password','post','Redeem one-time reset token','Authentication',request='PasswordResetRequest',public=True)
    add('/api/users','get','List users','Users',schema='UserPage',
        parameters=page+[param('q',maxLength=200,description='Search name, username or email.')],permission='users.manage')
    add('/api/users','post','Create internal user','Users',schema='UserResponse',
        request='CreateUser',permission='users.manage',status=201,
        description='Register an email and password, with a unique username for username login.')
    paths['/api/users']['post']['responses']['409']['description']='Email or username conflict'
    add('/api/users/{id}','get','User details','Users',schema='UserResponse',parameters=id_param,permission='users.manage')
    add('/api/users/{id}','patch','Update username, name, role or activation','Users',
        schema='UserResponse',request='UpdateUser',parameters=id_param,permission='users.manage',
        description='A new username changes the login identity. Existing account ID and password stay the same.')
    paths['/api/users/{id}']['patch']['responses']['409']['description']='Username or user modification conflict'
    add('/api/users/{id}/reset-password','post','Issue reset token once','Users',schema='ResetIssued',parameters=id_param,permission='users.manage')
    add('/api/roles','get','List built-in roles','Users',schema='RolesResponse',permission='users.manage')
    add('/api/permissions','get','List permission catalog','Users',schema='PermissionsResponse',permission='users.manage')
    add('/api/audit-logs','get','Audit history','Users',schema='AuditPage',parameters=page,permission='audit.read')
    add('/api/tenders/filters','get','Filter options and defaults','Tenders',schema='FilterOptions',legacy=True)
    add('/api/tenders/{id}/documents','get','Declared count and available document links','Tenders',schema='DocumentResponse',parameters=id_param,legacy=True)
    add('/api/tenders/{id}/history','get','Tender revision history','Tenders',schema='RevisionPage',parameters=id_param+page,legacy=True)
    add('/api/tenders/{id}/refresh','post','Queue next permitted full source refresh','Tenders',schema='RefreshTenderResponse',parameters=id_param,permission='collection.run',status=202)
    add('/api/tenders/{id}/location','patch','Verify project site manually','Tenders',schema='TenderResponse',request='VerifyLocation',parameters=id_param,permission='tenders.review')
    add('/api/tenders/{id}/location','delete','Clear manual location override','Tenders',parameters=id_param,permission='tenders.review')
    add('/api/tenders/{id}/details','patch','Add authorised tender scope, contacts and document links','Tenders',schema='TenderResponse',request='SupplementRequest',parameters=id_param,permission='tenders.review')
    add('/api/favourites','get','List your saved tenders','Favourites',schema='TenderPage',parameters=page,permission='favourites.manage')
    for method,title in [('put','Save favourite'),('delete','Remove favourite')]:
        add('/api/tenders/combined/{combined_id}/favorite', method, title + ' by combined ID',
            'Favourites', parameters=[param('combined_id','integer',location='path',format='int64', minimum=2)],
            permission='favourites.manage', description='Uses combined_id from /api/tenders/all. Requires a user token.')
        add('/api/favourites/{id}',method,title,'Favourites',parameters=id_param,permission='favourites.manage')
    add('/api/worker/status','get','Scheduler heartbeat and state','System',schema='WorkerResponse',legacy=True)
    add('/api/settings/filters','get','Current default filters','Settings',schema='FilterResponse',legacy=True)
    add('/api/settings/filters','patch','Update default filters','Settings',schema='FilterResponse',request='FilterSettings',permission='settings.manage')
    add('/api/settings/collection','get','Collection settings and approved minimum','Settings',schema='CollectionSettingsResponse',legacy=True)
    add('/api/settings/collection','patch','Change source interval and activation','Settings',schema='CollectionSettingsResponse',request='CollectionSettings',permission='settings.manage')
    add('/api/sources/{source_id}','patch','Update source settings','Sources',schema='SourceResponse',request='SourceSettings',parameters=source_param,permission='sources.manage')
    spec['tags']=[{'name':name} for name in ('System','Authentication','Tenders','Favourites','Sources','Collection','Jobs','Users','Settings')]
    from app.openapi_opportunities import extend_opportunities
    return extend_opportunities(spec)
