"""Receiver for the club app's OIDC Back-Channel Logout tokens (contract §3)."""

import logging
import threading
import time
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
MAX_TOKEN = 16 * 1024
REQUIRED = ["iss", "aud", "iat", "exp", "jti", "sub", "events"]


class LogoutTokenError(Exception):
    """The logout token is invalid (the sender must not retry)."""


class JwksUnavailableError(Exception):
    """The JWKS could not be fetched (the sender should retry)."""


#: Minimum seconds between forced JWKS refreshes (unknown ``kid``) and between
#: retries after a failed fetch. The endpoint is reachable unauthenticated, so
#: without this every bogus token would cost an outbound request (<= 10 s).
JWKS_COOLDOWN = 60

#: Cloudflare in front of the club app answers the default ``Python-urllib/3.x``
#: User-Agent with 403, so the JWKS fetch has to identify itself.
USER_AGENT = "OE5XRX-station-manager/1.0 (+https://github.com/OE5XRX/station-manager)"


class _RateLimitedJwkClient(jwt.PyJWKClient):
    """PyJWKClient that bounds outbound JWKS traffic.

    * Unknown ``kid``: PyJWT forces at most one refresh per ``cooldown_duration``
      (every fetch starts it); inside the window the token is just rejected.
    * Failed fetch (network, non-JSON, garbage key set): all surface as
      ``PyJWKClientConnectionError`` and no new fetch is tried for
      ``JWKS_COOLDOWN`` seconds, so a broken endpoint cannot be used to tie up
      workers. Known keys keep being served from the cache without network.
    """

    def __init__(self, url: str):
        super().__init__(
            url,
            cache_keys=True,
            lifespan=3600,
            timeout=10,
            cooldown_duration=JWKS_COOLDOWN,
            headers={"User-Agent": USER_AGENT},
        )
        self._failed_at: float | None = None
        self._fetch_count = 0
        self._failure_lock = threading.Lock()

    def get_signing_keys(self, refresh: bool = False):
        needs_fetch = refresh or self.jwk_set_cache is None or self.jwk_set_cache.get() is None
        with self._failure_lock:
            failed_at = self._failed_at
        if needs_fetch and failed_at is not None and time.monotonic() - failed_at < JWKS_COOLDOWN:
            raise jwt.PyJWKClientConnectionError("JWKS fetch cooling down after a failure")
        try:
            return super().get_signing_keys(refresh)
        except jwt.PyJWKClientConnectionError:
            self._record_failure()
            raise
        except Exception as exc:  # non-JSON body, garbage key set, ...
            self._record_failure()
            raise jwt.PyJWKClientConnectionError(f"unusable JWKS response: {exc}") from exc

    def fetch_data(self):
        self._fetch_count += 1
        return super().fetch_data()

    def get_signing_key(self, kid):
        with self._client_lock:
            fetched_before = self._fetch_count
            try:
                return super().get_signing_key(kid)
            except jwt.PyJWKClientConnectionError:
                raise
            except jwt.PyJWKClientError as exc:
                if self._fetch_count == fetched_before:
                    # Unknown kid, but the forced refresh was skipped by the
                    # cooldown: the key may just have been rotated. Tell the
                    # sender to retry later instead of giving up (fail-open).
                    raise jwt.PyJWKClientConnectionError(
                        "unknown kid, JWKS refresh rate-limited"
                    ) from exc
                raise

    def _record_failure(self) -> None:
        with self._failure_lock:
            self._failed_at = time.monotonic()


@lru_cache(maxsize=4)
def _client_for(url: str) -> jwt.PyJWKClient:
    return _RateLimitedJwkClient(url)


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
    # A missing ``typ`` is accepted on purpose (the RFC 8725 explicit-typing
    # check only applies when the sender sets one); a wrong one is rejected.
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
    # Tokens are accepted until exp + leeway, so the jti must be remembered that long.
    ttl = max(int(claims["exp"] - time.time()) + LEEWAY, 1)
    if not cache.add(f"oidc-bcl-jti:{jti}", 1, ttl):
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
        except JwksUnavailableError as exc:
            names, err = [], exc.__cause__
            while err is not None and len(names) < 4:
                names.append(type(err).__name__)
                err = err.__cause__
            logger.warning("sso back-channel logout: JWKS unavailable (%s)", " <- ".join(names))
            return HttpResponse(status=503)
        except LogoutTokenError as exc:
            return _reject(str(exc))
        user = find_user_by_sub(claims["sub"])
        if user is not None:
            try:
                terminate_user_sessions(user, reason="sso:backchannel_logout")
            except Exception:
                # Free the jti so the sender's retry is not rejected as a replay.
                cache.delete(f"oidc-bcl-jti:{claims['jti']}")
                raise
        return HttpResponse(status=200)
