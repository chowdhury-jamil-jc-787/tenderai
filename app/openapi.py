"""Interactive API documentation using bundled Swagger assets."""
from flask import Blueprint, jsonify, redirect, request
from flask_swagger_ui import get_swaggerui_blueprint
from app.openapi_schema import build_spec
bp = Blueprint('docs', __name__)

@bp.get('/api/openapi.json')
def openapi():
    return jsonify(build_spec(request.script_root))


@bp.get('/')
def index():
    return redirect(f'{request.script_root}/docs/')


def register_docs(app):
    app.register_blueprint(bp)
    # Relative spec URL works behind a reverse proxy with a mount prefix.
    swagger = get_swaggerui_blueprint('/docs', '../api/openapi.json', config={
        'app_name': 'TEC Tender API V2', 'deepLinking': True,
        'displayRequestDuration': True, 'filter': True,
        'persistAuthorization': False, 'validatorUrl': None, 'docExpansion': 'list',
    })
    app.register_blueprint(swagger, url_prefix='/docs')
