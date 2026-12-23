""" JWT auth
The token carries `sub` (userid) and `role `, so authenticating a request needs No database query.
That matters for the rider-ping hot path (thousands of requests/second).
"""

import time 
from dataclasses import dataclass

import jwt
from django.conf import settings
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import BasePermission

from .errors import Unauthorized

CUSTOMER, RESTAURANT, RIDER, ADMIN = "customer", "restaurant", "rider", "admin"

@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    is_authenticated: bool = True
    
    @property
    def pk(self):
        return self.id


def issue_token(user_id, role, ttl=None):
    now = int(time.time())
    payload = {"sub": str(user_id), "role": role, "iat": now, "exp": now + (ttl or settings.JWT_TTL_SECONDS)}
    return jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")


def decode_token(token):
    try:
        claims = jwt.decode(
            token, settings.JWT_SECRET, algorithms=["HS256"], options={"require": ["exp", "sub", "role"]}
        )
    except jwt.PyJWTError:
        raise Unauthorized("Invalid or expired token", code="INVALID_TOEKEN")
    return Principal(id=claims["sub"], role=claims["role"]), claims


def bearer_token(request):
    header = request.headers.get("Authorization", "")
    parts = header.split()
    if len(parts) == 2 and parts[0].lower() == "bearer": 
        return parts[1]
    return None


class JWTAuthentication(BaseAuthentication):
    def authenticate(self, request):
        token = bearer_token(request)
        if not token:
            return None  # DRF then answers 401 via the default IsAuthenticated permission
        principal, claims = decode_token(token)
        return principal, claims
    
    def authenticate_header(self, request):
        return 'Bearer realm="tomato"'
    

def roles(*allowed):
    '''
        Permission factory: `permission_classes = [roles("rider", "admin")].`
    '''
    
    class _HasRole(BasePermission):
        def has_permission(self, request, view):
            user = request.user
            return bool(user and getattr(user, "role", None) in allowed)
        
        
    _HasRole.__name__ = "Role_" + "_".join(allowed)
    return _HasRole


