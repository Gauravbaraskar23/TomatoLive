"""
One consistent error format for the whole API:
{"error" : {"code": "ILLEGAL_TRANSITION", "message": "...", "details": {...}, "request_id": "..."}}
`code ` is a stable machine-readable string, `message` is for humans.


"""

import logging
import uuid

from django.http import Http404, JsonResponse
from rest_framework import exceptions as drf
from rest_framework.response import Response

log = logging.getLogger(__name__)

class APIError(Exception):
    status_code = 400
    code = "BAD_REQUEST"
    default_message = "BAD_REQUEST"
    
    def __init__(self, message=None, *, code=None, status_code=None, details=None, headers=None):
        super().__init__(message or self.default_message)
        self.message = message or self.default_message
        if code:
            self.code = code
        if status_code: 
            self.status_code = status_code
        self.details = details
        self.headers = headers or {}
     
        
class NotFound(APIError):
    status_code, code, default_message = 404, "NOT_FOUND", "Resource not found"
    
class Conflict(APIError):
    status_code, code, default_message = 409, "CONFLICT", "Request conflicts with current state"
    

class Forbidden(APIError):
    status_code, code, default_message = 403, "FORBIDDEN", "You do not have permission to do this"
    
class Unauthorized(APIError):
    status_code, code, default_message = 401, "UNAUTHENTICATED", "Authentication required"
    
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.headers.setdefault("WWW-Authenticate", 'Bearer realm="tomatolive"')
        

class ValidationFailed(APIError):
    status_code, code, default_message = 422, "VALIDATION_ERROR", "Request validation failed"
    
def error_body(code, message, details=None, request_id=None):
    return {
        "error" : {
            "code": code,
            "message": message,
            "details": details,
            "request_id": request_id or uuid.uuid4().hex[:16],
            
        }
    }
    

def error_response(status, code, message, details=None, headers=None):
    resp = JsonResponse(error_body(code, message, details), status=status)
    for k, v in (headers or {}).items():
        resp[k] = v
        return resp
    
def _plain(detail):
    # Turn DRF's Error Detail structures into plain JSON-able data.
    if isinstance(detail, dict):
        return {k: _plain(v) for k,v in detail.items()}
    if isinstance(detail, (list, tuple)):
        return [_plain(v) for v in detail]
    return str(detail)

def exception_handler(exc, context):
    headers = {}
    if isinstance(exc, APIError):
        status, code, message, details = exc.status_code, exc.code, exc.message, exc.details
        headers = exc.headers
    elif isinstance(exc, drf.ValidationError):
            status, code, message = 422, "VALIDATION_ERROR", "Request validation failed"
            details = _plain(exc.detail)
    elif isinstance(exc, (drf.NotAuthenticated, drf.AuthenticationFailed)):
        status, code, message, details = 401, "UNAUTHENTICATED", "Authentication required", None
        headers = {"WWW-Authenticate": 'Bearer realm="tomatolive"'}
    elif isinstance(exc, drf.PermissionDenied):
        status, code, message, details = 403, "FORBIDDEN", "You do not have permission to do this", None
    elif isinstance(exc, (drf.NotFound, Http404)):
        status, code, message, details = 404, "NOT_FOUND", "Resource Not Found", None
    elif isinstance(exc, drf.MethodNotAllowed):
        status, code, message, details = 405, "METHOD_NOT_ALLOWED", str(exc.detail), None
    elif isinstance(exc, drf.ParseError):
        status, code, message, details = 400, "INVALID_JSON", "Malformerd JSON Body", None
    elif isinstance(exc, drf.UnsupportedMediaType):
        status, code, message, details = 415, "UNSUPPORTED_MEDIA_TYPE", "Send Application/JSON", None
    elif isinstance(exc, drf.Throttled):
        status, code, message, details = 429, "RATE_LIMITED", "Too many requests", None
        headers = {"Retry-After": str(int(exc.wait or 1))}
    else:
        log.exception("Unhandled error in %s", context.get("view"), exc_info=exc)
        status, code, message, details = 500, "INTERNAL_ERROR", "Internal server error ", None
    resp = Response(error_body(code, message, details), status=status)
    for k,v in headers.items():
        resp[k] = v
    return resp


# Django-level handlers for URLs that never reach DRF (unknown paths, crashes)
def handler404(request, exception=None):
    return error_response(404, "NOT_FOUND", "Resource not found")


def handler500(request):
    return error_response(500, "INTERNAL_ERROR", "Internal server error")


        
            
            
            
            
            
            
            