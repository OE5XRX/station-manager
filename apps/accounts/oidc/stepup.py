"""Step-up: admin functions need a second factor confirmed in the last 12 h.

Only active in SSO client mode. Ordinary radio use (``control.use`` and
friends) never asks for it. Enforcement points: ``AreaPermissionMixin`` /
``area_permission`` (redirect through the club login), the DRF
``AreaPermission`` (403 ``mfa_required``, session auth only) and
``AreaConsumerMixin`` (denied frame ``mfa_required`` + 4403 on connect).
"""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import resolve_url
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from apps.accounts.oidc.mfa import mfa_fresh
from apps.accounts.oidc.mode import is_client_mode

#: ``(area, verb)`` pairs that need a fresh second factor in client mode.
MFA_GUARDED: frozenset[tuple[str, str]] = frozenset(
    {
        ("deployments", "manage"),
        ("rollouts", "manage"),
        ("images", "manage"),
        ("modules", "manage"),
        ("provisioning", "manage"),
        ("users", "manage"),
        ("topology", "manage"),
        ("stations", "manage"),
        ("terminal", "use"),
        ("sso", "manage"),
    }
)


class MfaRequired(PermissionDenied):
    """The action needs a fresh second factor (no session/audit side effects)."""

    code = "mfa_required"

    def __init__(self):
        super().__init__(
            str(_("This action needs a second factor confirmed within the last 12 hours."))
        )

    def as_api_body(self, session=None) -> dict:
        body = {"code": self.code, "detail": str(self)}
        if session is not None:  # token requests have no session to step up
            body["stepup_url"] = stepup_target(session)
        return body


def mfa_required(user, area: str, verb: str) -> bool:
    """True iff ``user`` may do ``area.verb`` but only with a fresh second factor."""
    if not is_client_mode():
        return False
    from apps.accounts.permissions import Level, can, level_of

    guarded = (area, verb) in MFA_GUARDED
    if not guarded and (area, verb) == ("api_tokens", "use"):
        # A token minted without step-up would bypass it for every admin API.
        level = level_of(user)
        guarded = level is not None and level >= Level.STAFF
    return guarded and can(user, area, verb)


def check_session_mfa(session, user, area: str, verb: str) -> None:
    """Raise :class:`MfaRequired` if the action needs a fresh factor the session lacks."""
    if mfa_required(user, area, verb) and not mfa_fresh(session if session is not None else {}):
        raise MfaRequired


def _next_url(request) -> str:
    if request.method in ("GET", "HEAD"):
        return request.get_full_path()
    referer = urlsplit(request.headers.get("Referer", ""))
    if referer.path.startswith("/") and referer.netloc == request.get_host():
        return referer.path + (f"?{referer.query}" if referer.query else "")
    return resolve_url(settings.LOGIN_REDIRECT_URL)


def stepup_target(session, next_path: str | None = None) -> str:
    """The one place that decides where a step-up leads (redirect, WS frame, API body)."""
    if session.get("sso_emergency"):
        # The club app may be down (that is why the emergency account is used).
        base, params = reverse("emergency_login"), {}
    else:
        base, params = reverse("oidc_authentication_init"), {"stepup": "1"}
    if next_path:
        params["next"] = next_path
    return base + ("?" + urlencode(params) if params else "")


def stepup_redirect(request):
    """Send the user through the club login with a step-up request, then back."""
    url = stepup_target(request.session, _next_url(request))
    if request.headers.get("HX-Request") == "true":
        from django_htmx.http import HttpResponseClientRedirect

        return HttpResponseClientRedirect(url)
    return HttpResponseRedirect(url)
