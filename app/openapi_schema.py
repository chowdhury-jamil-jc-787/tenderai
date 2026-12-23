"""Pure OpenAPI schema builder; usable without Flask."""
ATTRIBUTION = '© openrouteservice.org by HeiGIT | Map data © OpenStreetMap contributors'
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
        'distance_km': {**distance, 'description': 'Straight-line distance from the configured office in kilometres. For multiple sites this is the maximum estimate.'},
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
    sample['properties'].update(suburb=nullable_text, postcode=nullable_text,
                                location_source=nullable_text, cbd_name=nullable_text)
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
        **{key: integer(minimum=0) for key in (
            'location_reused', 'manual_sites_protected', 'gemini_calls',
            'gemini_cache_hits', 'gemini_failures', 'gemini_verified')},
        'driving_route_candidates': integer(minimum=0, description=(
            'Verified sites with a configured CBD. Driving routes are requested when displaying results.')),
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
                        'This list uses saved data.')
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
                                     'Collection scope and office radius are configurable. '
                                     'Unknown or ambiguous sites are retained for review, while geographically rejected candidates are kept separately from confirmed matches. '
                                     'Feed coverage may be incomplete. Eligible combined pages can request OpenRouteService driving routes. '
                                     'Enter the raw API key without the Bearer prefix. Use CLI or scheduler for long collections.')},
            'servers': [{'url': script_root or '/'}],
            'tags': [{'name': name} for name in ('System', 'Sources', 'Collection', 'Tenders', 'Jobs')],
            'paths': paths,
            'components': {'securitySchemes': {'ReadKey': {'type': 'http', 'scheme': 'bearer', 'description': 'Read-only or admin API key for GET endpoints.'},
                                               'AdminKey': {'type': 'http', 'scheme': 'bearer', 'description': 'Admin API key for collection and raw data.'}},
                           'schemas': schemas()}}


    from app.openapi_v2 import extend_spec
    spec = extend_spec(spec)
    _add_combined_tenders(spec)
    return spec


def _route_fields():
    """Response fields shared by the dashboard and the combined list."""
    return {
        'suburb': string(nullable=True, maxLength=128, example='Darwin'),
        'postcode': string(nullable=True, pattern='^[0-9]{4}$', example='0800',
                           description='Australian postcode as text to preserve leading zeroes.'),
        'location_source': string(nullable=True, example='gemini', description=(
            'How the site was identified. Gemini suggestions require independent verification. '
            'Other sources include government and manual.')),
        'state_capital': string(nullable=True, example='Darwin',
            description='Capital of the Australian worksite state or territory. The configured reference is cbd_name.'),
        'route_from_cbd_label': string(nullable=True, example='Darwin CBD → Darwin NT 0800'),
        'route_to_cbd_label': string(nullable=True, example='Darwin NT 0800 → Darwin CBD'),
        'route_to_cbd_from': string(nullable=True, example='Darwin NT 0800'),
        'route_to_cbd_to': string(nullable=True, example='Darwin CBD'),
        'distance_to_cbd_km': number(nullable=True, minimum=0, example=13.02,
            description='Independent road distance from the verified worksite to the CBD.'),
        'driving_duration_to_cbd_minutes': number(nullable=True, minimum=0, example=17.2,
            description='Estimated worksite-to-CBD driving minutes without live traffic.'),
        'route_to_cbd_status': string(example='available',
            enum=['available', 'unverified_site', 'manual', 'missing_cbd', 'disabled', 'limited', 'unavailable'],
            description='Return journey only. A manual outbound distance suppresses automatic routing.'),
        'route_to_cbd_is_locality_estimate': boolean(description='The return starts at a representative point.'),
        'distance_to_cbd_source': string(nullable=True, enum=['openrouteservice', None], example='openrouteservice'),
        'route_to_cbd_calculated_at': {**timestamp(), 'description':'UTC time of the return route measurement.'},
        'cbd_name': string(nullable=True, example='Darwin CBD', description=(
            'Configured departure point for the worksite state or territory, or a manual reference.')),
        'cbd_latitude': number(nullable=True, minimum=-90, maximum=90, example=-12.4634),
        'cbd_longitude': number(nullable=True, minimum=-180, maximum=180, example=130.8456),
        'distance_from_cbd_km': number(nullable=True, minimum=0, example=12.345, description=(
            'Driving kilometres from the CBD to the worksite, or the manual distance. '
            'Zero is valid. Null means unavailable.')),
        'driving_duration_minutes': number(nullable=True, minimum=0, example=15.5,
            description='Estimated travel time for the returned route without live traffic.'),
        'distance_type': string(nullable=True, enum=['driving', None], example='driving',
            description='Driving for an OpenRouteService route. Null for manual and unavailable distances.'),
        'distance_source': string(nullable=True, enum=['openrouteservice', 'manual', None],
                                  example='openrouteservice'),
        'cbd_distance_origin': string(enum=['openrouteservice', 'manual', 'unknown'],
                                      example='openrouteservice'),
        'route_calculated_at': {**timestamp(), 'description': 'UTC time the driving result was obtained.'},
        'route_attribution': string(nullable=True, example=ATTRIBUTION,
                                    description='Provider attribution for the returned driving result.'),
        'office_distance_km': number(nullable=True, minimum=0, description=(
            'Separate straight-line distance from the office, used for geographic filtering.')),
    }


def _combined_example(status):
    """Synthetic data for Swagger UI. Never read credentials or run a provider query."""
    item = dict(
        id=42, combined_id=85, storage='shared', opportunity_id=42,
        source_id='vendorpanel', source='VendorPanel', source_name='VendorPanel',
        external_id='DEMO-42', reference_no='DEMO-42', title='Electrical upgrade',
        description='Example worksite for a lighting upgrade.', organisation='Example Council',
        country='Australia', state='NT', province='NT', location='Darwin NT 0800',
        suburb='Darwin', postcode='0800', location_source='gemini',
        location_verified=True, location_precision='gazetteer_locality',
        latitude=-12.45, longitude=130.85, cbd_name='Darwin CBD',
        cbd_latitude=-12.4634, cbd_longitude=130.8456,
        distance_from_cbd_km=12.345, driving_duration_minutes=15.5,
        state_capital='Darwin', route_from_cbd_label='Darwin CBD → Darwin NT 0800',
        route_to_cbd_label='Darwin NT 0800 → Darwin CBD', route_to_cbd_from='Darwin NT 0800',
        route_to_cbd_to='Darwin CBD', distance_to_cbd_km=13.02, driving_duration_to_cbd_minutes=17.2,
        route_to_cbd_status=status, route_to_cbd_is_locality_estimate=status=='available',
        distance_to_cbd_source='openrouteservice', route_to_cbd_calculated_at='2026-12-22T06:30:03Z',
        distance_source='openrouteservice', distance_type='driving', cbd_distance_origin='openrouteservice',
        route_status=status, route_calculated_at='2026-12-22T06:30:00Z', route_attribution=ATTRIBUTION,
        distance_km=None, distance_min_km=None, distance_max_km=None, office_distance_km=None,
        status='open', source_status='open', workflow='opening', categories=['Electrical'],
        published_at='2026-12-20T00:00:00Z', closing_at='2027-01-12T03:00:00Z',
        closing_date=None, closing_precision='datetime', expires_at='2027-01-12T03:00:00Z',
        first_seen_at='2026-12-20T08:00:00Z', last_seen_at='2026-12-22T06:00:00Z',
        updated_at='2026-12-20T08:00:00Z', seen_in_latest_collection=True,
        match_status='confirmed', match_reason=None, electrical_relevant=True,
        specification_document_count=None, tender_url=None, manual_fields=[], missing_fields=['fit_with'])
    if status != 'available':
        item.update(distance_from_cbd_km=None, driving_duration_minutes=None, distance_type=None,
                    distance_to_cbd_km=None, driving_duration_to_cbd_minutes=None,
                    distance_to_cbd_source=None, route_to_cbd_calculated_at=None,
                    distance_source=None, cbd_distance_origin='unknown', route_calculated_at=None,
                    route_attribution=None, missing_fields=['distance_from_cbd_km', 'fit_with'])
    if status == 'manual':
        item.update(distance_from_cbd_km=0, distance_source='manual', cbd_distance_origin='manual',
                    manual_fields=['distance_from_cbd_km'], missing_fields=['fit_with'])
    if status == 'unverified_site':
        item.update(latitude=None, longitude=None, location_verified=False, location_precision=None,
                    route_to_cbd_from=None, route_from_cbd_label=None, route_to_cbd_label=None,
                    location_source=None, match_status='needs_review', match_reason='location_unverified')
    return item


def _response_examples():
    common = dict(status_code=200, message='OK', source_counts={'vendorpanel': 1},
                  open_source_counts={'vendorpanel': 1},
                  sources=[dict(source_id='vendorpanel', name='VendorPanel', count=1)])
    examples = {}
    for status, label in (
        ('available', 'Illustrative CBD driving route'),
        ('manual', 'Manual distance of zero kilometres'),
        ('unverified_site', 'Worksite awaiting verification'),
        ('limited', 'Routing paused at a request limit'),
        ('unavailable', 'No driving result returned'),
    ):
        examples[status] = dict(summary=label, value=dict(
            common, count=1, total=1, has_more=False, next_cursor=None,
            results=[_combined_example(status)]))
    examples['summary'] = dict(summary='Summary only, no route calls', value=dict(
        common, tab_counts=dict(opening=1, favorite=0, closing_soon=0)))
    return examples


def _add_combined_tenders(spec):
    schemas = spec['components']['schemas']
    paths = spec['paths']
    spec['info']['description'] = (
        'Collect tender feeds and review opportunities. Sign in at /api/auth/login and authorize '
        'with UserToken using the access token without the Bearer prefix. Legacy integration keys '
        'are optional. Both methods on /api/tenders/all return worksite details and can request '
        'driving routes from OpenRouteService. Collection and office-radius filters are separate.')
    travel = _route_fields()
    # The V2 opportunity schema is registered before this extension.
    opportunity = schemas['Opportunity']['properties']
    opportunity.update(travel, location_verified=boolean(), location_precision=string(nullable=True))
    edits = schemas['OpportunityFields']['properties']
    edits['postcode'] = string(pattern='^[0-9]{4}$', example='0800')
    edits['distance_from_cbd_km']['description'] = 'Manual distance override. Reset it to restore automatic routing.'
    for p in paths['/api/opportunities']['get']['parameters']:
        if p['name'] == 'max_distance_km':
            p['description'] = 'Maximum CBD driving or manual distance in kilometres.'

    # The combined list can return empty descriptions as null and date-only edits.
    # Keep the stricter original schema on the single-source endpoints.
    base = schemas['Tender']
    fields = dict(base['properties'])
    fields.update(
        description=string(nullable=True, maxLength=400),
        published_at=string(nullable=True, description='Effective opening date or ISO timestamp.'),
        closing_at=string(nullable=True, description='Effective closing date or ISO timestamp.'),
        state=string(nullable=True, example='NT', description='Australian worksite state or territory.'),
        location=string(nullable=True, example='Darwin NT 0800', description='Project site or locality.'),
        location_verified=boolean(description='Check location_precision before treating a point as a street address.'),
        location_precision=string(nullable=True, example='gazetteer_locality', description=(
            'A locality uses a representative point. Multiple sites have no single driving destination.')))
    schemas['CombinedTenderBase'] = obj(fields, base['required'])
    extra = {
        'combined_id': integer(format='int64', minimum=1, description='Unique ID across both storage tables.'),
        'storage': string(enum=['nt', 'shared']),
        'opportunity_id': integer(format='int64', nullable=True),
        'version': integer(minimum=0), 'time_left_seconds': integer(nullable=True, minimum=0),
        'manual_fields': array(string()), 'missing_fields': array(string()),
        **{key: string(nullable=True) for key in (
            'opening_at', 'type_of_work', 'source', 'source_name', 'authority_council', 'province',
            'goes_with', 'assigned_person', 'fit_with', 'workflow', 'favorite_url', 'share_url', 'deadline_at')},
        **{key: boolean() for key in (
            'is_favorite', 'team_favorite', 'personal_favorite', 'is_submitted', 'is_discarded')},
        **travel,
        'location_issue': string(nullable=True, description='Reason no single verified worksite is available.'),
        'route_note': string(nullable=True, description='Reason or scope for an incomplete road journey.'),
        'planning_routes': array(obj(dict(origin=string(),destination=string(),estimated=boolean(),
            basis=string(),driving_km=number(minimum=0),driving_minutes=number(minimum=0),
            calculated_at=string(format='date-time'),attribution=string()))),
        'route_is_locality_estimate': boolean(description='Road route to a representative locality point.'),
        'route_status': string(
            enum=['available', 'manual', 'unverified_site', 'missing_cbd', 'disabled', 'limited', 'unavailable'],
            example='available', description=(
                'available means OpenRouteService returned a route. manual preserves a supplied distance. '
                'unverified_site means there is no single verified destination. missing_cbd means '
                'the origin lacks coordinates. disabled means routing is not configured or enabled. '
                'limited means a request limit or cooldown blocked routing. '
                'unavailable means no usable driving result was obtained.')),
    }
    schemas['CombinedTender'] = {'allOf': [
        ref('CombinedTenderBase'),
        obj(extra, ('combined_id', 'storage', *travel, 'route_status')),
    ]}

    counts = dict(source_counts=count_map(), open_source_counts=count_map(),
                  sources=array(obj({'source_id': string(), 'name': string(), 'count': integer(minimum=0)})))
    schemas['MobileTenderSummary'] = envelope(
        tab_counts=obj({k: integer(minimum=0) for k in ('opening', 'favorite', 'closing_soon')},
                       ('opening', 'favorite', 'closing_soon')), **counts)
    for page_name, response_name, mobile in (
        ('CombinedTenderPage', 'CombinedTenderResponse', False),
        ('MobileTenderPage', 'MobileTenderResponse', True),
    ):
        page = page_schema('CombinedTender')
        if mobile:
            page['properties']['next_cursor'] = string(nullable=True)
        page['properties'].update(total=integer(minimum=0, description='First page only.'), **counts)
        schemas[page_name] = page
        schemas[response_name] = {'oneOf': [ref(page_name), ref('MobileTenderSummary')]}

    search = 'Search tender text, location, state, suburb or postcode.'
    common = {
        'source_id': string(maxLength=60, default='all'),
        'q': string(maxLength=200, description=search),
        'summary_only': boolean(default=False, description='Return counts only. No OpenRouteService calls.'),
        'published_date': string(description='Use today or YYYY-MM-DD without published_from or published_to.'),
        'published_from': string(description='Start date or ISO timestamp with time zone.'),
        'published_to': string(description='Last calendar date or exclusive ISO timestamp with time zone.'),
        'closing_days': integer(minimum=1, maximum=365, default=3),
        **{key: string(maxLength=512) for key in ('state', 'fit_with', 'goes_with', 'assigned_person', 'type_of_work')},
    }
    tabs = ['opening', 'favorite', 'favourite', 'closing_soon', 'all']
    keys = {**array(string(maxLength=600)), 'maxItems': 5000}
    schemas['MobileTenderPageRequest'] = obj({
        'limit': integer(minimum=1, maximum=50, default=50),
        'tab': string(enum=tabs, default='opening'),
        'cursor': string(description='Opaque POST next_cursor. Keep all filters unchanged.'),
        'favorite_keys': keys, 'fit_keys': keys, **common,
    })
    params = [
        param('limit', 'integer', minimum=1, maximum=500,
              description='Defaults to 100 or the configured page size, whichever is smaller.'),
        param('cursor', 'integer', format='int64', minimum=1, maximum=9007199254740991,
              description='Numeric GET next_cursor. Keep all filters unchanged.'),
        param('tab', enum=tabs, default='all'),
    ]
    for name, field in common.items():
        options = dict(field)
        params.append(param(name, options.pop('type'), **options))

    description = (
        'The outbound route starts at cbd_name (cbd_latitude, cbd_longitude) and ends at the verified '
        'worksite (latitude, longitude). Check location_precision for locality-level results. '
        'Use distance_from_cbd_km for driving kilometres and driving_duration_minutes for travel time. '
        'The reverse trip is calculated separately. Use route_to_cbd_label, distance_to_cbd_km, '
        'driving_duration_to_cbd_minutes and route_to_cbd_status for worksite to CBD. '
        'Manual distances take priority. Missing routes return null with a route_status. '
        'distance_km and office_distance_km measure straight-line distance from the office. '
        'OpenRouteService may be called for distinct journeys on the selected page. '
        'A page may be shorter than limit when the route call budget is reached. '
        'Follow has_more and next_cursor with the same filters. Totals appear on the first page. '
        'Set summary_only=true to get counts without route calls. '
        'User tokens include team edits. Integration keys see source records only.')
    path = paths['/api/tenders/all'] = {
        'get': endpoint('List tenders with CBD driving distances', 'Tenders', params,
                        schema='CombinedTenderResponse', description='Uses numeric cursors. ' + description),
        'post': endpoint('List mobile tenders with CBD driving distances', 'Tenders',
                         schema='MobileTenderResponse', description='Uses string cursors. ' + description),
    }
    path['post']['requestBody'] = {'required': True, 'content': {'application/json': {
        'schema': ref('MobileTenderPageRequest'),
        'example': {'limit': 20, 'tab': 'opening', 'source_id': 'all'},
    }}}
    for operation in path.values():
        operation['security'].insert(0, {'UserToken': []})
        operation['responses']['200']['content']['application/json']['examples'] = _response_examples()
