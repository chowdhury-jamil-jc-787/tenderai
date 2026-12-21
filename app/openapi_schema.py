"""Pure OpenAPI schema builder; usable without Flask."""
STATUSES = ['open', 'closed', 'cancelled', 'awarded', 'unknown']
STATES = ['ACT', 'NSW', 'NT', 'QLD', 'SA', 'TAS', 'VIC', 'WA']
MATCH_STATUSES = ['confirmed', 'needs_review', 'rejected', 'unclassified']


def ref(name):
    return {'$ref': f'#/components/schemas/{name}'}


def obj(properties, required=()):
    schema = {'type': 'object', 'properties': properties}
    if required:
        schema['required'] = list(required)
    return schema


def string(**kwargs):
    return {'type': 'string', **kwargs}


def integer(**kwargs):
    return {'type': 'integer', **kwargs}


def boolean(**kwargs):
    return {'type': 'boolean', **kwargs}


def number(**kwargs):
    return {'type': 'number', 'format': 'double', **kwargs}


def array(items):
    return {'type': 'array', 'items': items}


def timestamp(nullable=True):
    return string(format='date-time', nullable=nullable)


def count_map():
    return {'type': 'object', 'additionalProperties': integer(minimum=0)}


def envelope(**properties):
    return obj({'status_code': integer(), 'message': string(), **properties},
               ('status_code', 'message', *properties))


def page_schema(item):
    return envelope(count=integer(minimum=0), has_more=boolean(),
                    next_cursor=integer(format='int64', nullable=True),
                    results=array(ref(item)))


def param(name, type_='string', location='query', **kwargs):
    description = kwargs.pop('description', '')
    return {'name': name, 'in': location, 'required': location == 'path',
            'description': description, 'schema': {'type': type_, **kwargs}}


def endpoint(summary, tag, parameters=(), admin=False, public=False,
             *, schema='Envelope', description='', failure_schema=None):
    security = ([] if public else [{'AdminKey': []}] if admin
                else [{'ReadKey': []}, {'AdminKey': []}])
    responses = {}
    for code, text in (
        (200, 'Successful response'), (400, 'Invalid input'),
        (401, 'Unauthorised'), (403, 'Forbidden'), (404, 'Not found'),
        (409, 'Source busy'), (500, 'Internal server error'),
        (502, 'Collection or upstream service failed'),
        (503, 'Database unavailable or schema not ready'),
    ):
        name = schema if code == 200 else 'Envelope'
        if code == 502 and failure_schema:
            name = failure_schema
        if code == 503 and schema == 'HealthResponse':
            # Readiness failures can have a result; driver failures may not.
            name = 'Envelope'
        responses[str(code)] = {
            'description': text,
            'content': {'application/json': {'schema': ref(name)}},
        }
    return {'summary': summary, 'description': description, 'tags': [tag],
            'parameters': list(parameters), 'security': security,
            'responses': responses}


def schemas():
    nullable_text = string(nullable=True)
    distance = number(nullable=True, minimum=0)
    location = {
        'latitude': number(nullable=True, minimum=-90, maximum=90),
        'longitude': number(nullable=True, minimum=-180, maximum=180),
        'distance_km': {**distance, 'description': 'Straight-line estimate in km; for multiple sites, the maximum site estimate.'},
        'distance_min_km': {**distance, 'description': 'Conservative lower distance bound.'},
        'distance_max_km': {**distance, 'description': 'Conservative upper distance bound, used by the radius filter.'},
        'location_verified': boolean(description='Stored geographic verification. May be true for rejected out-of-radius sites; false for unresolved review candidates. Not proof of an exact street address.'),
        'location_precision': string(nullable=True, description='Examples: address, suburb, named_place, multiple.'),
    }
    tender = {
        'id': integer(format='int64'), 'source_id': string(),
        'external_id': nullable_text, 'reference_no': nullable_text,
        'title': string(), 'description': string(description='List responses truncate description to 400 characters; details include the full stored scope.'),
        'organisation': nullable_text, 'country': string(), 'state': nullable_text,
        'location': nullable_text, 'categories': array(string()),
        'tender_url': nullable_text, 'closing_precision': nullable_text,
        'published_at': timestamp(), 'closing_at': timestamp(),
        'closing_date': string(format='date', nullable=True), 'expires_at': timestamp(),
        'status': string(enum=STATUSES, description='Effective status, evaluated against the saved deadline.'),
        'source_status': string(enum=STATUSES),
        'first_seen_at': timestamp(False), 'last_seen_at': timestamp(False),
        'updated_at': timestamp(False),
        'seen_in_latest_collection': boolean(description='Seen in the latest successful collection; not independently verified live status.'),
        **location,
        'match_status': string(enum=MATCH_STATUSES, description='Collection classification, separate from tender lifecycle status. Unclassified indicates a legacy record awaiting reclassification.'),
        'match_reason': string(nullable=True, maxLength=128, description='Machine-readable reason for review or rejection; null for a confirmed match.', example='project_location_not_found'),
    }
    site = obj({'location': string(), 'latitude': number(minimum=-90, maximum=90),
                'longitude': number(minimum=-180, maximum=180), 'precision': string(),
                'distance_km': number(minimum=0), 'distance_min_km': number(minimum=0),
                'distance_max_km': number(minimum=0),
                'evidence': {'type': 'object', 'additionalProperties': True,
                             'description': 'Optional geographical lookup provenance and locality evidence.'}})
    details = {**obj({'verified': boolean(), 'country': nullable_text,
                     'state': nullable_text, 'location': nullable_text,
                     'distance_km': distance, 'distance_min_km': distance,
                     'distance_max_km': distance, 'sites': array(ref('LocationSite')),
                     'reason': nullable_text}), 'nullable': True}
    sample = obj({key: tender[key] for key in (
        'title', 'external_id', 'reference_no', 'organisation', 'country', 'state',
        'location', 'published_at', 'closing_at', 'closing_date', 'tender_url',
        'categories', 'status', 'closing_precision', *location,
        'match_status', 'match_reason')})
    rejected = obj({'reference_no': nullable_text, 'title': string(),
                    'state': nullable_text, 'location': nullable_text,
                    'distance_km': distance, 'distance_min_km': distance,
                    'distance_max_km': distance, 'reason': nullable_text,
                    'resolver_reason': nullable_text})
    collection = obj({
        **{key: integer(minimum=0) for key in (
            'received', 'unique', 'duplicates_in_response', 'pages',
            'business_candidates', 'location_checks',
            'location_verified', 'selected_location_verified', 'new', 'updated', 'unchanged')},
        'selected': integer(minimum=0, description='Confirmed matches only.'),
        'filtered_out': integer(minimum=0, description='All non-confirmed records, including retained review and rejected candidates.'),
        'retained_candidates': integer(minimum=0, description='All retained business candidates across the three classifications.'),
        'discarded': integer(minimum=0, description='Unique records not retained by the business filters, including any that become ineligible during collection.'),
        'classification_counts': obj({name: integer(minimum=0) for name in MATCH_STATUSES[:3]}, MATCH_STATUSES[:3]),
        'field_coverage': count_map(), 'coverage_verified': boolean(),
        'warnings': array(string()), 'radius_km': distance,
        'rejection_reasons': {**count_map(), 'description': 'Counts for all non-confirmed records, including stored review and rejected candidates.'},
        'rejection_samples': {'type': 'object', 'additionalProperties': {
            **array(ref('RejectedSample')), 'maxItems': 3}},
        'source_id': string(),
        'sample': {**array(ref('TenderSample')), 'maxItems': 5, 'description': 'Confirmed examples from the probe.'},
        'review_sample': {**array(ref('TenderSample')), 'maxItems': 5, 'description': 'Needs-review examples from the probe.'},
        'rejected_sample': {**array(ref('TenderSample')), 'maxItems': 5, 'description': 'Rejected electrical examples from the probe.'},
    })
    run = obj({'id': integer(format='int64'), 'source_id': string(),
               'status': string(enum=['running', 'succeeded', 'failed']),
               'started_at': timestamp(False), 'finished_at': timestamp(),
               'error': nullable_text, 'result': {**collection, 'nullable': True}})
    # Single-source collection may fail before a run is claimed, returning only
    # the generic error envelope. Batch items also support busy/failed summaries.
    outcome = obj({'id': integer(format='int64'), 'source_id': string(),
                   'status': string(enum=['succeeded', 'failed', 'busy']),
                   'result': {**collection, 'nullable': True}, 'error': nullable_text},
                  ('source_id', 'status'))
    source = obj({'id': string(), 'name': string(), 'format': string(enum=['rss', 'json', 'nt_html', 'wa_html', 'vic_html', 'tas_html', 'qld_json', 'deferred']),
                  'enabled': boolean(), 'website': string(), 'endpoint': nullable_text,
                  'attribution': nullable_text, 'interval_seconds': integer(minimum=60),
                  'availability': string(enum=['structured_endpoint_identified', 'public_html_endpoint_configured', 'deferred_no_verified_api']),
                  'last_success_at': timestamp(), 'last_attempt_at': timestamp(),
                  'last_error': nullable_text, 'last_count': integer(minimum=0, description='All retained records in the latest full successful collection.'),
                  'next_fetch_at': timestamp(), 'active_run_id': integer(format='int64', nullable=True),
                  'lease_until': timestamp()})
    stats = obj({'total': integer(minimum=0, description='All stored records across classifications, including historical and unclassified records.'),
                 'by_status': count_map(), 'by_source': count_map(),
                 'seen_in_latest_collection': integer(minimum=0),
                 'current_open': integer(minimum=0, description='Current open confirmed matches, with configured geography enforced. Use this for the confirmed-match dashboard.'),
                 'current_open_by_source': count_map(),
                 'current_open_location_verified': integer(minimum=0),
                 'by_match_status': count_map(),
                 'current_classification_counts': obj({name: integer(minimum=0) for name in MATCH_STATUSES}, MATCH_STATUSES),
                 'current_needs_review': integer(minimum=0),
                 'current_rejected': integer(minimum=0),
                 'current_unclassified': integer(minimum=0, description='Current open legacy rows awaiting classification; not returned in normal tender lists.'),
                 'current_candidates': integer(minimum=0, description='Sum of current_open, current_needs_review and current_rejected; excludes unclassified rows.')})
    return {
        'Envelope': {**obj({'status_code': integer(), 'message': string(),
                            'count': integer(), 'has_more': boolean(),
                            'next_cursor': integer(format='int64', nullable=True),
                            'results': array({'type': 'object'}), 'result': {'type': 'object'}},
                           ('status_code', 'message')), 'additionalProperties': True},
        'LocationSite': site, 'LocationDetails': details,
        'Tender': obj(tender, tender.keys()),
        'TenderDetail': obj({**tender, 'documents': array({}),
                             'normalization': {'type': 'object'}, 'location_details': ref('LocationDetails')},
                            (*tender, 'documents', 'normalization', 'location_details')),
        'TenderSample': sample, 'RejectedSample': rejected, 'CollectionSummary': collection,
        'FetchRun': run, 'CollectionOutcome': outcome, 'Source': source, 'TenderStats': stats,
        'TenderPage': page_schema('Tender'), 'RunPage': page_schema('FetchRun'),
        'TenderResponse': envelope(result=ref('TenderDetail')),
        'RawResponse': envelope(result={'type': 'object', 'additionalProperties': True}),
        'StatsResponse': envelope(result=ref('TenderStats')),
        'SourceResponse': envelope(result=ref('Source')),
        'SourcesResponse': envelope(count=integer(minimum=0), results=array(ref('Source'))),
        'ProbeResponse': envelope(result=ref('CollectionSummary')),
        'CollectResponse': envelope(result=ref('CollectionOutcome')),
        'CollectFailureResponse': {'oneOf': [ref('CollectResponse'), {
            **obj({'status_code': integer(), 'message': string()}, ('status_code', 'message')),
            'not': {'required': ['result']},
        }]},
        'BatchResponse': envelope(count=integer(minimum=0), results=array(ref('CollectionOutcome'))),
        'RunResponse': envelope(result=ref('FetchRun')),
        'LiveResponse': envelope(result=obj({'alive': boolean()})),
        'HealthResponse': envelope(result=obj({'database': string(), 'schema': string(),
                                              'registered_sources': integer(minimum=0),
                                              'configured_sources': integer(minimum=0)})),
    }


def build_spec(script_root=''):
    page = [param('limit', 'integer', minimum=1, maximum=500,
                  description='Default min(50, API_MAX_PAGE_SIZE); configured cap applies.'),
            param('cursor', 'integer', format='int64', minimum=1,
                  description='Use next_cursor from the previous response; keep other filters unchanged.')]
    filters = page + [
        param('q', maxLength=200, description='Case-insensitive substring search of title, description, organisation, reference and external ID.'),
        param('source_id', example='vendorpanel'),
        param('state', enum=STATES, example='NSW'),
        param('country', example='Australia'), param('organisation'),
        param('category', example='ELEC, Lighting, Equip & Services', description='Exact stored marketplace category; not a keyword search.'),
        param('status', enum=STATUSES, description='Defaults to open when current_only=true; omitted means all statuses when current_only=false.'),
        param('closing_from', format='date', description='Inclusive lower closing-date bound.'),
        param('closing_to', format='date', description='Inclusive upper closing-date bound.'),
        param('current_only', 'boolean', default=True,
              description='True: latest successful records in this endpoint\'s classification, from enabled sources. The confirmed list also enforces configured geography. False: include historical records of the same classification, regardless of source or configured geography; all lifecycle statuses unless status is supplied.'),
        param('max_distance_km', 'number', format='double', minimum=0, maximum=20000,
              example=15, description='Maximum conservative distance bound in km. Requires a verified location and a nonnegative upper distance bound. Cannot expand the configured radius in the current confirmed view. Optional for review and rejected lists; unresolved locations are excluded when this filter is supplied.'),
        param('location_verified', 'boolean', description='Filter by stored location verification. The current confirmed list requires verification when a radius is configured. Review and rejected lists do not impose that requirement.'),
        param('match_reason', maxLength=128, example='project_location_not_found',
              description='Exact stored classification reason; e.g. project_location_not_found, outside_radius, radius_boundary_unverified. The endpoint fixes the match_status; this parameter cannot change classification.'),
    ]
    source = [param('source_id', location='path', example='vendorpanel')]
    id_ = [param('id', 'integer', location='path', format='int64', minimum=1)]
    runs = page + [param('source_id'), param('status', enum=['running', 'succeeded', 'failed'])]
    list_description = ('Returns current open records by default, newest database IDs first. '
                        'An explicit status filter may select other lifecycle statuses. '
                        'Electrical eligibility and classification are determined at collection time. '
                        'Run a successful new collection after changing business filters, geographical scope or base coordinates. '
                        'Use current_only=false for history within the same classification. '
                        'GET requests never call upstream services.')
    confirmed_description = ('Confirmed matches only. The default view enforces configured country, state and radius. '
                             'Unclassified migration records are excluded. ' + list_description)
    review_description = ('Needs-review electrical candidates only. Missing, ambiguous or boundary-overlapping locations are retained. '
                          'No automatic confirmed-geography restriction applies; explicit geography filters still apply. '
                          'This is a read-only queue, not an approval or manual location-edit endpoint. ' + list_description)
    rejected_description = ('Rejected business-eligible electrical candidates only, including known out-of-area sites. '
                            'No automatic confirmed-geography restriction applies; explicit geography filters still apply. ' + list_description)
    paths = {
        '/api/live': {'get': endpoint('Process liveness', 'System', public=True, schema='LiveResponse')},
        '/api/health': {'get': endpoint('Database, geographic and classification schema readiness', 'System', public=True, schema='HealthResponse')},
        '/api/sources': {'get': endpoint('List configured sources', 'Sources', schema='SourcesResponse')},
        '/api/sources/{source_id}': {'get': endpoint('Source details and collection status', 'Sources', source, schema='SourceResponse')},
        '/api/sources/{source_id}/test': {'post': endpoint('Probe structured feed without saving', 'Collection', source, admin=True, schema='ProbeResponse', description='Runs the business and location pipeline, returning classification counts, field coverage, rejection reasons and up to five examples of each retained classification. Does not write tenders to MySQL.')},
        '/api/sources/{source_id}/fetch': {'post': endpoint('Fetch and commit one source', 'Collection', source, admin=True, schema='CollectResponse', failure_schema='CollectFailureResponse', description='Synchronous collection of an enabled source. Retains confirmed, needs-review and geographically rejected business candidates; discards records that fail business filters. Persistence counters include all retained classifications. A failed run preserves the previous successful collection. Prefer CLI for long runs.')},
        '/api/fetch/all': {'post': endpoint('Collect all enabled sources', 'Collection', admin=True, schema='BatchResponse', description='Synchronous batch; HTTP 200 means the batch finished, not that all individual sources succeeded. Inspect each result. CLI preferred.')},
        '/api/nt/tenders': {'get': endpoint('List NT tenders from dedicated table', 'Tenders', page + [param('q', maxLength=200), param('current_only', 'boolean', default=False)], schema='TenderPage', description='NT-only storage. IDs are local to NT; no NSW or CBD filter applies.')},
        '/api/nt/tenders/{id}': {'get': endpoint('NT tender details', 'Tenders', id_, schema='TenderResponse', description='NT-specific ID, not the shared tender table ID.')},
        '/api/tenders': {'get': endpoint('List confirmed matching tenders', 'Tenders', filters, schema='TenderPage', description=confirmed_description)},
        '/api/tenders/latest': {'get': endpoint('List confirmed tenders, newest IDs first', 'Tenders', filters, schema='TenderPage', description='Alias for /api/tenders. ' + confirmed_description)},
        '/api/tenders/review': {'get': endpoint('List tenders requiring location review', 'Tenders', filters, schema='TenderPage', description=review_description)},
        '/api/tenders/rejected': {'get': endpoint('List geographically rejected electrical tenders', 'Tenders', filters, schema='TenderPage', description=rejected_description)},
        '/api/tenders/stats': {'get': endpoint('Historical totals and current open matches', 'Tenders', schema='StatsResponse', description='Use current_open for confirmed matches, current_needs_review and current_rejected for the separate queues, and current_candidates for their sum. Total includes historical and unclassified records.')},
        '/api/tenders/{id}': {'get': endpoint('Tender details and site information', 'Tenders', id_, schema='TenderResponse', description='Direct ID lookup includes all stored classifications and historical records. Returns full description, documents, classification and stored location evidence.')},
        '/api/tenders/{id}/raw': {'get': endpoint('Original structured feed fields', 'Tenders', id_, admin=True, schema='RawResponse')},
        '/api/jobs': {'get': endpoint('Collection run history', 'Jobs', runs, schema='RunPage')},
        '/api/jobs/{id}': {'get': endpoint('Collection run details', 'Jobs', id_, schema='RunResponse')},
        '/api/fetch/logs': {'get': endpoint('Alias for collection run history', 'Jobs', runs, schema='RunPage')},
        '/api/fetch/jobs/{id}': {'get': endpoint('Alias for collection run details', 'Jobs', id_, schema='RunResponse')},
    }
    spec = {'openapi': '3.0.3',
            'info': {'title': 'TEC Tender API — Version 1', 'version': '1.0.0',
                     'description': ('Official public structured feeds -> electrical and geographical filtering -> MySQL -> REST API. '
                                     'Business scope is configured in .env (TEC: NSW, 25 km from Ampec Technologies). '
                                     'Unknown or ambiguous sites are retained for review, while geographically rejected candidates are kept separately from confirmed matches. '
                                     'Feed coverage may be incomplete. GET requests only read saved data. '
                                     'Enter the raw API key without the Bearer prefix. Use CLI or scheduler for long collections.')},
            'servers': [{'url': script_root or '/'}],
            'tags': [{'name': name} for name in ('System', 'Sources', 'Collection', 'Tenders', 'Jobs')],
            'paths': paths,
            'components': {'securitySchemes': {'ReadKey': {'type': 'http', 'scheme': 'bearer', 'description': 'Read-only or admin API key for GET endpoints.'},
                                               'AdminKey': {'type': 'http', 'scheme': 'bearer', 'description': 'Admin API key for collection and raw data.'}},
                           'schemas': schemas()}}


    from app.openapi_v2 import extend_spec
    return extend_spec(spec)

# Add the unified list to the existing Swagger documentation.
_build_spec_before_all_tenders = build_spec

def build_spec(script_root=''):
    spec = _build_spec_before_all_tenders(script_root)
    schemas = spec['components']['schemas']
    schemas['CombinedTender'] = {
        'allOf': [ref('Tender'), obj({
            'combined_id': integer(format='int64'),
            'storage': string(enum=['nt', 'shared']),
        }, ('combined_id', 'storage'))],
    }
    page = page_schema('CombinedTender')
    page['properties'].update(total=integer(minimum=0),
        source_counts=count_map(), open_source_counts=count_map())
    schemas['CombinedTenderPage'] = page
    spec['paths']['/api/tenders/all'] = {'get': endpoint(
        'List all stored tenders from every website', 'Tenders', [
            param('limit', 'integer', minimum=1, maximum=500),
            param('cursor', 'integer', format='int64', minimum=1,
                  description='Use the next_cursor from this endpoint.'),
            param('source_id', example='vendorpanel'),
            param('q', maxLength=200),
        ], schema='CombinedTenderPage', description=(
            'Reads NT and shared tenders using the configured electrical policy. '
            'Includes all '
            'statuses. Counts by source are supplied on the first page. '
            'Each id remains the original table ID; combined_id is globally '
            'unique across the two tables.'))}
    return spec

# Mobile pagination uses a JSON body and a string keyset cursor.
_build_spec_before_mobile_pagination = build_spec

def build_spec(script_root=''):
    spec = _build_spec_before_mobile_pagination(script_root)
    schemas = spec['components']['schemas']
    if 'CombinedTender' not in schemas:
        raise RuntimeError('Install the unified GET API documentation first.')
    keys = array(string(maxLength=600))
    keys['maxItems'] = 5000
    schemas['MobileTenderPageRequest'] = obj({
        'limit': integer(minimum=1, maximum=50, default=50),
        'tab': string(enum=['opening', 'favorite', 'closing_soon', 'all'], default='opening'),
        'source_id': string(maxLength=60, default='all'),
        'q': string(maxLength=200, default=''),
        'cursor': string(description='Opaque next_cursor from the preceding mobile page.'),
        'favorite_keys': keys,
        'fit_keys': keys,
        'summary_only': boolean(default=False),
        'published_date': string(
            description='today or YYYY-MM-DD'
        ),
        'published_from': string(
            description='Start date or ISO timestamp'
        ),
        'published_to': string(
            description='End date or ISO timestamp'
        ),
    })
    page = page_schema('CombinedTender')
    page['properties']['next_cursor'] = string(nullable=True)
    page['properties']['total'] = integer(minimum=0, description='Returned on first page only.')
    schemas['MobileTenderPage'] = page
    schemas['MobileTenderSummary'] = envelope(
        tab_counts=obj({k: integer(minimum=0) for k in ('opening', 'favorite', 'closing_soon')},
                       ('opening', 'favorite', 'closing_soon')),
        source_counts=count_map())
    schemas['MobileTenderResponse'] = {'oneOf': [ref('MobileTenderPage'), ref('MobileTenderSummary')]}
    operation = endpoint('List mobile tenders with server-side pagination', 'Tenders',
                         schema='MobileTenderResponse',
                         description='Read-only POST. Returns up to 50 tenders or tab counts when summary_only is true. Keep filters unchanged when requesting the next cursor.')
    path = spec['paths']['/api/tenders/all']
    operation['security'] = path['get']['security']
    operation['requestBody'] = {'required': True, 'content': {'application/json': {
        'schema': ref('MobileTenderPageRequest'),
        'example': {'limit': 50, 'tab': 'opening', 'source_id': 'all'},
    }}}
    path['post'] = operation
    fields = schemas['CombinedTender']['allOf'][1]['properties']
    for key in ('opening_at','type_of_work','source','source_name','authority_council','province','goes_with',
                'assigned_person','fit_with','workflow','favorite_url','share_url','cbd_name',
                'cbd_distance_origin','deadline_at'):
        fields[key] = string(nullable=True)
    fields.update(opportunity_id=integer(nullable=True), version=integer(), time_left_seconds=integer(nullable=True),
                  distance_from_cbd_km=number(nullable=True), is_favorite=boolean(), team_favorite=boolean(),
                  personal_favorite=boolean(), is_submitted=boolean(), is_discarded=boolean())
    choices = array(obj({'source_id': string(), 'name': string(), 'count': integer()}))
    for schema in ('CombinedTenderPage','MobileTenderPage','MobileTenderSummary'):
        schemas[schema]['properties'].update(sources=choices, open_source_counts=count_map(),source_counts=count_map())
    extras = ('state','fit_with','goes_with','assigned_person','type_of_work')
    schemas['MobileTenderPageRequest']['properties'].update({k: string() for k in extras},
                                                          closing_days=integer(minimum=1, maximum=365))
    path['get']['parameters'].extend([param(k) for k in (*extras,'tab','published_date','published_from','published_to')])
    path['get']['parameters'].extend([param('summary_only','boolean'),param('closing_days','integer',minimum=1,maximum=365)])
    return spec

