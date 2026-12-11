"""Safe operational errors."""
from sqlalchemy.exc import DBAPIError

class FetchError(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after

class BusyError(Exception):
    pass

class NotFound(Exception):
    pass

class LeaseLost(Exception):
    pass

MYSQL = {1040:'Too many connections',1044:'Database access denied',1045:'Authentication failed',1049:'Unknown database',1071:'Index key too long; check schema and index byte limits',1142:'Statement denied',1146:'Missing table; run init',1153:'Packet too large',1203:'Connection limit',1205:'Lock wait timeout',1213:'Deadlock',1226:'Account resource limit',1366:'Invalid data',1406:'Data too long',2003:'Cannot connect',2006:'Server disconnected',2013:'Connection lost'}

def safe_error(exc):
    if isinstance(exc, DBAPIError):
        args = getattr(exc.orig, 'args', ())
        code = args[0] if args and type(args[0]) is int else None
        return f'Database error {code}: {MYSQL.get(code,"check database server")}' if code is not None else 'Database driver error'
    if isinstance(exc,(FetchError,BusyError,NotFound,LeaseLost)):
        return str(exc)[:500]
    return type(exc).__name__
