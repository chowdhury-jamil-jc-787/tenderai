"""Install mobile pagination route and matching OpenAPI docs, idempotently."""
import ast
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = ROOT / 'app' / 'api.py'
SPEC = ROOT / 'app' / 'openapi_schema.py'
SERVICE = ROOT / 'app' / 'services' / 'paged_tender_queries.py'
ROUTE = '''

# Mobile-only read pagination. POST carries local favorite keys without long URLs.
@bp.post('/tenders/all')
@auth()
def mobile_all_tender_page():
    from app.services.paged_tender_queries import mobile_page
    db, cfg = context()
    return response(**mobile_page(db, cfg, request.get_json()))
'''
DOC = '''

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
    return spec
'''

def main():
    if not all(p.is_file() for p in (API, SPEC, SERVICE)):
        raise SystemExit('Copy into the backend root containing app/ and paged_tender_queries.py.')
    ast.parse(SERVICE.read_text(encoding='utf-8-sig'))
    api = API.read_text(encoding='utf-8-sig')
    doc = SPEC.read_text(encoding='utf-8-sig')
    if 'def all_stored_tenders(' not in api or 'CombinedTender' not in doc:
        raise SystemExit('Install the previous unified GET API and documentation first.')
    if not all(x in doc for x in ('def build_spec(', 'def page_schema(', 'def endpoint(', 'def count_map(')):
        raise SystemExit('Unexpected OpenAPI schema layout; no files changed.')
    changes = []
    if 'def mobile_all_tender_page(' not in api:
        changes.append((API, api.rstrip() + ROUTE + '\n'))
    if '_build_spec_before_mobile_pagination = build_spec' not in doc:
        changes.append((SPEC, doc.rstrip() + DOC + '\n'))
    for path, text in changes:
        ast.parse(text, filename=str(path))
    for path, text in changes:
        backup = path.with_name(path.name + '.before_ci_pagination_fix.bak')
        if not backup.exists():
            shutil.copy2(path, backup)
        path.write_text(text, encoding='utf-8')
        print('Updated', path.relative_to(ROOT))
    print('POST /api/tenders/all route and OpenAPI documentation installed.')

if __name__ == '__main__':
    main()
