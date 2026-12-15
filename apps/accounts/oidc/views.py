"""OIDC client endpoints (login at the club app). All 404 outside client mode."""

import logging

from django.conf import settings
from django.contrib import auth
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import resolve_url
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from mozilla_django_oidc.views import (
    OIDCAuthenticationCallbackView,
    OIDCAuthenticationRequestView,
)

from apps.accounts.axes import get_axes_client_ip
from apps.accounts.language import localized_url, set_language_cookie
from apps.accounts.oidc.mfa import ACR_MFA, mfa_fresh
from apps.accounts.oidc.mode import is_client_mode

logger = logging.getLogger(__name__)

#: Asked of the club app as max_age = SSO_MFA_MAX_AGE - margin, so clock skew
#: cannot make a just-accepted factor fail the local freshness check.
STEPUP_MARGIN_S = 300
STEPUP_PENDING = "sso_stepup_pending"
#: Token exchanges (not refunded by a success) allowed per client (IPv6: /64) and window.
CALLBACK_LIMIT = 20
CALLBACK_WINDOW_S = 300
#: Session keys written by this login flow before ``auth.login`` runs.
CARRIED_SESSION_KEYS = (
    "oidc_id_token",
    "oidc_login_next",
    "oidc_amr",
    "oidc_acr",
    "oidc_auth_time",
    "sso_mfa_at",
    STEPUP_PENDING,
)


class ClientModeOnlyMixin:
    def dispatch(self, request, *args, **kwargs):
        if not is_client_mode():
            raise Http404
        return super().dispatch(request, *args, **kwargs)


@method_decorator(login_not_required, name="dispatch")
class OidcAuthenticationRequestView(ClientModeOnlyMixin, OIDCAuthenticationRequestView):
    permission_exempt = "auth-flow"

    def get(self, request):
        if not settings.OIDC_RP_CLIENT_ID:
            logger.error("oidc: OIDC_RP_CLIENT_ID is empty, cannot start an SSO login")
            return HttpResponseRedirect(reverse("accounts:login") + "?failed=1")
        if not request.user.is_authenticated:
            # Crawlers hit this anonymously: do not keep a 7-day session row each.
            request.session.set_expiry(600)
        return super().get(request)

    def get_extra_params(self, request):
        params = dict(super().get_extra_params(request))
        if request.GET.get("stepup") == "1":
            params["acr_values"] = ACR_MFA
            params["max_age"] = str(settings.SSO_MFA_MAX_AGE - STEPUP_MARGIN_S)
            request.session[STEPUP_PENDING] = True
        else:
            request.session.pop(STEPUP_PENDING, None)
        return params


@method_decorator(login_not_required, name="dispatch")
class OidcCallbackView(ClientModeOnlyMixin, OIDCAuthenticationCallbackView):
    permission_exempt = "auth-flow"

    @property
    def failure_url(self):
        return reverse("accounts:login") + "?failed=1"

    @staticmethod
    def _throttle_key(request) -> str:
        return f"oidc-callback-exchange:{get_axes_client_ip(request) or 'unknown'}"

    def _reserve_exchange(self, request) -> bool:
        """Reserve a token-exchange slot for this client (IPv6 per /64).

        Only real exchanges are counted; they are refunded on a successful
        login, so the budget bounds failing exchanges against the club app.
        """
        key = self._throttle_key(request)
        cache.add(key, 0, CALLBACK_WINDOW_S)
        try:
            count = cache.incr(key)
        except ValueError:  # key expired between add and incr
            cache.set(key, 1, CALLBACK_WINDOW_S)
            count = 1
        if count > CALLBACK_LIMIT:
            self._refund_exchange_key(key)
            logger.warning("oidc: callback throttled, too many token exchanges")
            return False
        self._reserved_key = key
        return True

    @staticmethod
    def _refund_exchange_key(key) -> None:
        try:
            cache.decr(key)
        except ValueError:
            pass

    def _abort(self, request):
        """Failure that never touches the session's login state or the token endpoint."""
        if request.user.is_authenticated:
            return HttpResponseRedirect(resolve_url(settings.LOGIN_REDIRECT_URL))
        return HttpResponseRedirect(self.failure_url)

    def _handle_error(self, request):
        """``?error=``: consume a known pending state, never log anyone out."""
        states = request.session.get("oidc_states") or {}
        state = request.GET.get("state")
        if not state or state not in states:
            return self._abort(request)
        del states[state]
        request.session["oidc_states"] = states
        if request.session.pop(STEPUP_PENDING, False):
            if request.GET.get("error") == "access_denied":
                # Cancelled, or the account has no second factor to offer.
                return HttpResponseRedirect(reverse("accounts:stepup_failed"))
            return self._stepup_retry(request)
        return self._abort(request)

    def _stepup_retry(self, request):
        """Technical step-up failure: a non-guarded page (never the guarded ``next``,
        which would step up again and loop)."""
        if request.user.is_authenticated:
            return HttpResponseRedirect(reverse("accounts:stepup_failed") + "?retry=1")
        return HttpResponseRedirect(self.failure_url)

    def get(self, request):
        # RFC 9207 (contract §1): every authorize response carries the issuer.
        if request.GET.get("iss") != settings.SSO_ISSUER:
            logger.warning("oidc: callback with missing or wrong iss rejected")
            return self._abort(request)
        if request.GET.get("error"):
            return self._handle_error(request)
        # A reload/back of the callback URL after its state was consumed: the
        # upstream view raises SuspiciousOperation (400); end at the login page.
        if "code" in request.GET and "state" in request.GET:
            states = request.session.get("oidc_states") or {}
            if request.GET["state"] not in states:
                return self.login_failure()
            # A known state means a real token exchange follows: budget it.
            if not self._reserve_exchange(request):
                return self._abort(request)
        return super().get(request)

    def login_failure(self):
        session = self.request.session
        if session.pop(STEPUP_PENDING, False):
            # The login itself failed (token endpoint, signature, locked
            # account, ...): not a missing second factor. Back to where the
            # user came from, with a message.
            return self._stepup_retry(self.request)
        return super().login_failure()

    def login_success(self):
        if getattr(self, "_reserved_key", None):
            self._refund_exchange_key(self._reserved_key)
        session = self.request.session
        # ``auth.login`` (and the lazy ``request.user`` of an invalidated old
        # session) flush the session when another user, or a terminated
        # session, was in it; carry over what this login just stored.
        carried = {k: session[k] for k in CARRIED_SESSION_KEYS if k in session}
        user = self.request.user
        if not user.is_authenticated or user != self.user:
            auth.login(self.request, self.user)
        else:
            # Step-up by the same user raises the session's privilege (fresh
            # MFA): rotate the key like a login does.
            session.cycle_key()
        for key, value in carried.items():
            session.setdefault(key, value)
        # Drop the short anonymous expiry: the normal rolling session age applies.
        session.set_expiry(None)
        response = HttpResponseRedirect(self.success_url)
        if session.pop(STEPUP_PENDING, False) and not mfa_fresh(session):
            response = HttpResponseRedirect(reverse("accounts:stepup_failed"))
        # Continue in the user's language, like the password login does.
        language = self.user.language
        if set_language_cookie(response, language):
            response["Location"] = localized_url(response["Location"], language)
        return response


@method_decorator(login_not_required, name="dispatch")
class OidcLoggedOutView(ClientModeOnlyMixin, View):
    """Locale-free ``post_logout_redirect_uri``: one URI to register at the club app.

    Forwards to the login page in the user's language (cookie / Accept-Language).
    """

    permission_exempt = "auth-flow"

    def get(self, request):
        return HttpResponseRedirect(reverse("accounts:login") + "?logged_out=1")
