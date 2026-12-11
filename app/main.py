"""Application factory for development, Waitress and WSGI."""
import logging
from flask import Flask,request
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException
from app.config import settings
from app.db import Database
from app.errors import BusyError, FetchError, NotFound, safe_error
from app.api import bp,response
from app import api_v2, api_opportunities  # register all routes before blueprint registration
from app.services.accounts import AccountError
from app.openapi import register_docs


def create_app(cfg=None,db=None):
    cfg=cfg or settings()
    logging.basicConfig(level=cfg.log_level,format='%(asctime)s %(levelname)s %(name)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    app=Flask(__name__)
    app.config['TENDER_SETTINGS']=cfg
    app.config['MAX_CONTENT_LENGTH']=65536
    app.extensions['tender_db']=db or Database(cfg)
    app.register_blueprint(bp)
    register_docs(app)

    @app.after_request
    def headers(r):
        r.headers['X-Content-Type-Options']='nosniff'
        r.headers['Referrer-Policy']='no-referrer'
        r.headers['X-Frame-Options']='DENY'
        if request.path.startswith('/api/'):
            r.headers['Cache-Control']='no-store'
            origin=request.headers.get('Origin')
            if origin and origin in cfg.cors_origins:
                r.headers['Access-Control-Allow-Origin']=origin
                r.headers['Access-Control-Allow-Methods']='GET, POST, PATCH, PUT, DELETE, OPTIONS'
                r.headers['Access-Control-Allow-Headers']='Authorization, Content-Type'
                r.headers['Access-Control-Expose-Headers']='Content-Disposition'
                r.headers.add('Vary','Origin')
        return r

    @app.errorhandler(AccountError)
    def account_error(exc):
        return response(str(exc), exc.status)

    @app.errorhandler(ValueError)
    def invalid(exc):
        # Input validation messages are authored by our service. Do not echo arbitrary driver errors.
        return response(str(exc)[:250],400)

    @app.errorhandler(NotFound)
    def missing(exc):
        return response(str(exc),404)

    @app.errorhandler(BusyError)
    def busy(exc):
        return response(str(exc),409)

    @app.errorhandler(FetchError)
    def source_error(exc):
        return response(str(exc),502)

    @app.errorhandler(SQLAlchemyError)
    def database_error(exc):
        message=safe_error(exc)
        app.logger.error(message)
        return response(message,503)

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return response(exc.name,exc.code or 500)

    @app.errorhandler(Exception)
    def unexpected(exc):
        app.logger.error('Unexpected error: %s',type(exc).__name__)
        return response('Internal server error',500)

    return app
