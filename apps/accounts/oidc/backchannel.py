"""Receiver for the club app's OIDC Back-Channel Logout tokens (contract §3)."""

import logging
from functools import lru_cache

import jwt
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.oidc.sessions import terminate_user_sessions
from apps.accounts.oidc.sync import find_user_by_sub
from apps.accounts.oidc.views import ClientModeOnlyMixin

logger = logging.getLogger(__name__)

EVENT_KEY = "http://schemas.openid.net/event/backchannel-logout"
LEEWAY = 30
JTI_TTL = 300
MAX_TOKEN = 16 * 1024
REQUIRED = ["iss", "aud", "iat", "exp", "jti", "sub", "events"]


class LogoutTokenError(Exception):
    """The logout token is invalid (the sender must not retry)."""


class JwksUnavailableError(Exception):
    """The JWKS could not be fetched (the sender should retry)."""


@lru_cache(maxsize=4)
def _client_for(url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(url, cache_keys=True, lifespan=3600, timeout=10)


def jwks_client() -> jwt.PyJWKClient:
    """Lazy, per-URL client so settings changes (tests) are honoured."""
    return _client_for(settings.OIDC_OP_JWKS_ENDPOINT)


def validate_logout_token(token: str) -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise LogoutTokenError("malformed token") from exc
    if header.get("alg") != "RS256":
        raise LogoutTokenError("unexpected alg")
    if "typ" in header and header["typ"] != "logout+jwt":
        raise LogoutTokenError("unexpected typ")
    try:
        key = jwks_client().get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientConnectionError as exc:
        raise JwksUnavailableError from exc
    except jwt.PyJWTError as exc:
        raise LogoutTokenError("signing key not found") from exc
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=settings.SSO_ISSUER,
            audience=settings.OIDC_RP_CLIENT_ID,
            leeway=LEEWAY,
            options={"require": REQUIRED},
        )
    except jwt.PyJWTError as exc:
        raise LogoutTokenError(type(exc).__name__) from exc
    events = claims["events"]
    if not isinstance(events, dict) or not isinstance(events.get(EVENT_KEY), dict):
        raise LogoutTokenError("missing logout event")
    if "nonce" in claims:
        raise LogoutTokenError("nonce present")
    sub, jti = claims["sub"], claims["jti"]
    if not isinstance(sub, str) or not sub or not isinstance(jti, str) or not jti:
        raise LogoutTokenError("bad sub/jti")
    # Last check: only a token that is otherwise valid may consume its jti.
    if not cache.add(f"oidc-bcl-jti:{jti}", 1, JTI_TTL):
        raise LogoutTokenError("replayed jti")
    return claims


def _reject(reason: str) -> JsonResponse:
    logger.warning("sso back-channel logout rejected: reason=%s", reason)
    response = JsonResponse({"error": "invalid_request"}, status=400)
    response["Cache-Control"] = "no-store"
    return response


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class BackchannelLogoutView(ClientModeOnlyMixin, View):
    permission_exempt = "oidc back-channel logout: signed token"
    http_method_names = ["post", "options"]

    def post(self, request):
        token = request.POST.get("logout_token", "")
        if not token or len(token) > MAX_TOKEN:
            return _reject("missing or oversized token")
        try:
            claims = validate_logout_token(token)
        except JwksUnavailableError:
            logger.warning("sso back-channel logout: JWKS unavailable")
            return HttpResponse(status=503)
        except LogoutTokenError as exc:
            return _reject(str(exc))
        user = find_user_by_sub(claims["sub"])
        if user is not None:
            terminate_user_sessions(user, reason="sso:backchannel_logout")
        return HttpResponse(status=200)
