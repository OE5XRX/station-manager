"""Project-wide middleware customisations.

* ``LoginRequiredMiddleware`` — our subclass of Django 5.1+'s
  ``django.contrib.auth.middleware.LoginRequiredMiddleware`` that bolts a
  two-part allow-list (exact paths + true prefixes) onto the framework's
  default-deny gate.
* ``UserLanguageMiddleware`` — gives a logged-in session without a
  language cookie the user's ``User.language`` (cookie + one redirect).
* ``PrivacyAckMiddleware`` — sends logged-in users who have not yet
  acknowledged the current privacy-policy version to the acknowledgement
  page (browser UI only).
* ``SsoModeMiddleware`` — in SSO client mode hides the provider-only and
  password surfaces (404) and asks for a fresh second factor before the
  Django admin.

See the docstrings on the classes for the rationale.
"""

import posixpath
import re
from typing import Final
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib.auth.middleware import (
    LoginRequiredMiddleware as DjangoLoginRequiredMiddleware,
)
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.deprecation import MiddlewareMixin
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import get_language_from_path
from django_htmx.http import HttpResponseClientRedirect


def normalise_path(path: str) -> str:
    """Normalise ``path`` for allow-list matching.

    ``posixpath.normpath`` collapses ``..`` segments and duplicate inner
    slashes, so a traversal like ``/sso/token/../authorize/`` cannot flip
    a gate decision. Two gotchas are handled: normpath preserves a leading
    ``//`` (collapsed to a single ``/`` here) and drops the trailing ``/``
    (re-appended, so every result ends with ``/``).
    """
    normalised = posixpath.normpath(path)
    # Collapse leading double-slashes that posixpath preserves.
    normalised = "/" + normalised.lstrip("/")
    if not normalised.endswith("/"):
        normalised += "/"
    return normalised


class LoginRequiredMiddleware(DjangoLoginRequiredMiddleware):
    """Default-deny middleware with an allow-list for unowned endpoints.

    Django's ``LoginRequiredMiddleware`` (Django 5.1+) enforces
    no-anonymous-access globally and respects the
    ``django.contrib.auth.decorators.login_not_required`` marker on
    individual views. That works for views we own — we just decorate
    them. It does *not* work for the OAuth/OIDC public surface that
    lives in ``django-oauth-toolkit``: those views ship without the
    marker and subclassing each one in our URL conf would be six
    re-implementations of one-liners (token, revoke, introspect,
    userinfo, RP-initiated logout, JWKS / discovery).

    Instead we maintain a two-part allow-list here:

    * :pyattr:`PUBLIC_EXACT_PATHS` — exact-match entries for
      single-endpoint exemptions (``/sso/token/``, ``/sso/userinfo/``,
      …). A future view added beneath one of these (e.g.
      ``/sso/token/audit/``) does **not** silently inherit anonymous
      access.
    * :pyattr:`PUBLIC_PATH_PREFIXES` — true-prefix entries reserved
      for genuine registries whose member URIs are bounded by an
      external spec (currently only ``/sso/.well-known/``).

    Trade-offs:

    * Pro: a *single* place in the code base declares which OIDC/OAuth
      paths are public. Adding a new public endpoint is one line.
    * Pro: the third-party views need no patching; an upstream
      django-oauth-toolkit refactor can land without touching us.
    * Con: tightly coupled to ``apps.sso``'s URL mounting (``/sso/``).
      If you ever re-mount oauth2_provider under a different prefix,
      update both attributes to match. The companion regression tests
      in ``tests/test_login_required_middleware.py`` catch a stale
      allow-list immediately.

    Paths NOT on the allow-list — e.g. ``/sso/authorize/``, which needs
    a session — stay gated (default-deny). django-oauth-toolkit's
    admin-style management views are not mounted at all (see
    ``config/urls.py``); client management lives in ``apps.sso``.

    ``request.path`` carries no locale prefix on the matched URLs
    because the public OIDC endpoints are mounted *outside*
    ``i18n_patterns`` in ``config/urls.py`` (RFC 8414 well-known URLs
    must not carry a locale prefix). Note that Django itself does NOT
    strip locale prefixes from ``request.path`` / ``request.path_info``
    — locale-prefix handling happens at URL-resolution time via
    ``LocalePrefixPattern`` and never writes back to the request
    object. So if a future change ever re-mounted public endpoints
    inside ``i18n_patterns``, every locale-prefixed variant
    (``/de/sso/token/``, ``/en/sso/token/``, …) would have to be added
    to the allow-list — or the matching here would need to be made
    locale-aware. The companion test
    ``test_locale_prefixed_sso_is_gated`` codifies the current contract.
    """

    #: **Exact-match** public paths. Each entry maps 1:1 to a single
    #: view; a hypothetical sub-path (``/sso/token/foo/``) is **not**
    #: covered, so a future view added beneath one of these prefixes
    #: would still be gated by default. That's the intended security
    #: posture — explicit additions only.
    #:
    #: **Invariant:** every entry MUST end with ``/`` to match the
    #: post-normalisation form produced by :pymeth:`_is_public_path`.
    #:
    #: ``/i18n/setlang/`` — Django's language switcher posts here. The
    #: login form itself offers the switcher, so it must be reachable
    #: pre-authentication.
    #:
    #: ``/sso/token/`` — OAuth 2.0 token endpoint (RFC 6749 §3.2). The
    #: client authenticates via the request body, not a Django session.
    #:
    #: ``/sso/revoke_token/`` — OAuth 2.0 token revocation (RFC 7009).
    #: Same auth model as ``/sso/token/``.
    #:
    #: ``/sso/introspect/`` — OAuth 2.0 token introspection (RFC 7662).
    #: Same auth model.
    #:
    #: ``/sso/userinfo/`` — OIDC UserInfo endpoint. Uses Bearer token
    #: authentication, not Django sessions.
    #:
    #: ``/sso/logout/`` — OIDC RP-Initiated Logout. The spec allows
    #: requests without a session to be redirected to the post-logout
    #: URI; the view must run to honour that contract.
    #:
    #: ``/oidc/authenticate/``, ``/oidc/callback/`` — SSO client mode:
    #: start and end of the login at the club app (anonymous by nature).
    #: ``/oidc/logged-out/`` — post-logout landing (locale-free URI the club
    #: app registers); forwards to the login page.
    #: ``/oidc/backchannel-logout/``, ``/oidc/provisioning/`` — club app
    #: server-to-server calls, authenticated by a signed token / HMAC.
    #: ``/emergency-login/`` — the local emergency admin login.
    #: All of these answer 404 outside client mode.
    #:
    #: Not on this list: OAuth 2.0 Device Authorization Grant
    #: (RFC 8628) endpoints. ``config/urls.py`` does not mount them at
    #: all (they bypass the per-app SSO policy and no RP uses them).
    PUBLIC_EXACT_PATHS: Final[frozenset[str]] = frozenset(
        {
            "/i18n/setlang/",
            "/sso/token/",
            "/sso/revoke_token/",
            "/sso/introspect/",
            "/sso/userinfo/",
            "/sso/logout/",
            "/oidc/authenticate/",
            "/oidc/callback/",
            "/oidc/logged-out/",
            "/oidc/backchannel-logout/",
            "/oidc/provisioning/",
            "/emergency-login/",
        }
    )

    #: **True-prefix** public paths. Anything *beneath* the entry is
    #: covered too — used only for genuine registries whose member URIs
    #: are bounded by an external spec (so the surface doesn't sprawl
    #: silently).
    #:
    #: **Invariant:** every entry MUST end with ``/``. Without the
    #: trailing slash, ``/sso/.well-known`` would also match a
    #: hypothetical ``/sso/.well-knownfoo/`` — boundary-sensitive
    #: matching is the whole point.
    #:
    #: ``/sso/.well-known/`` — RFC 8615 "well-known URIs" registry.
    #: Covers ``openid-configuration`` (OIDC Discovery), ``jwks.json``,
    #: and any future spec-defined ``.well-known`` entry. RPs read
    #: these to bootstrap before any user is involved.
    PUBLIC_PATH_PREFIXES: Final[tuple[str, ...]] = ("/sso/.well-known/",)

    @classmethod
    def _is_public_path(cls, path: str) -> bool:
        """Return True iff ``path`` matches the public allow-list.

        Defense-in-depth: we normalise the path with ``posixpath.normpath``
        before matching so that traversal sequences like
        ``/sso/token/../authorize/`` don't slip through the prefix
        check. Note that Django's URL resolver matches against the raw
        ``PATH_INFO`` and does NOT perform dot-segment normalisation —
        whether such a path resolves to ``/sso/authorize/``, returns
        404, or is rewritten by an upstream reverse proxy depends on
        the deployment. Our normalisation here is therefore the only
        guaranteed defense against an attacker using ``..`` to flip the
        gate decision; we do not rely on Django to re-route the request
        after the fact.

        ``posixpath.normpath`` collapses ``..`` segments and removes
        duplicate inner slashes. Two gotchas to handle:

        * It preserves a leading ``//`` (POSIX allows implementation-defined
          semantics for paths starting with exactly two slashes), so
          ``//sso//token//`` normalises to ``//sso/token``. We collapse
          all leading slashes to a single ``/`` before matching.
        * It drops a trailing ``/``, which would cause an exact-match
          path like ``/sso/token/`` to fail the lookup against
          :pyattr:`PUBLIC_EXACT_PATHS`. We re-append the slash
          afterwards.
        """
        normalised = normalise_path(path)
        if normalised in cls.PUBLIC_EXACT_PATHS:
            return True
        return normalised.startswith(cls.PUBLIC_PATH_PREFIXES)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if self._is_public_path(request.path):
            return None
        return super().process_view(request, view_func, view_args, view_kwargs)


class PrivacyAckMiddleware(MiddlewareMixin):
    """Gate the browser UI until the current privacy policy is acknowledged.

    Active only when ``settings.PRIVACY_POLICY_VERSION > 0`` and the user
    is authenticated with ``privacy_ack_version`` below that version. Such
    a user is redirected to ``accounts:privacy_ack`` (with ``next`` for
    ``GET``/``HEAD``, so e.g. an OIDC ``/sso/authorize/?…`` flow resumes
    exactly where it was). HTMX requests get an ``HX-Redirect`` instead of
    a 302 that would otherwise be swapped into a fragment.

    Only the UI is gated — never the API, the station agent, WebSockets or
    the OIDC protocol endpoints an RP calls server-to-server:

    * Token/DeviceKey auth (DRF) sets ``request.user`` inside the view, so
      at ``process_view`` time those requests are anonymous → untouched.
    * WebSockets don't run through HTTP middleware (Channels).
    * Everything else machine-facing is listed in
      :pyattr:`EXEMPT_PATH_PREFIXES` / the ``/sso/`` rule below.

    ``process_view`` (not ``__call__``) so ``request.resolver_match`` is
    available for :pyattr:`EXEMPT_VIEW_NAMES` regardless of the locale
    prefix; unresolved paths (404) never reach the gate.
    """

    #: Machine-facing path prefixes that are never gated. Matched against
    #: the :func:`normalise_path` form (always ends with ``/``); entries
    #: without a trailing ``/`` (single files like ``/sw.js``) are matched
    #: boundary-sensitively as ``<entry>/`` so ``/sw.jsx`` is not covered.
    #: ``/api/`` is exempt as a whole: session-auth JSON fetches there
    #: cannot digest an HTML redirect either.
    EXEMPT_PATH_PREFIXES: Final[tuple[str, ...]] = (
        "/api/",
        "/oidc/",
        "/static/",
        "/media/",
        "/i18n/",
        "/webpush/",
        "/sw.js",
        "/manifest.webmanifest",
        "/__debug__/",
    )

    #: The OIDC protocol surface under ``/sso/`` is exempt (token, revoke,
    #: introspect, userinfo, RP logout, ``.well-known``/JWKS) — except the
    #: browser authorize flow, which a human walks through and which must
    #: show the notice before handing identity to another app.
    SSO_PREFIX: Final[str] = "/sso/"
    SSO_GATED_PREFIX: Final[str] = "/sso/authorize/"

    #: Views reachable while un-acknowledged (matched on the resolved
    #: ``view_name``, i.e. independent of the locale prefix).
    EXEMPT_VIEW_NAMES: Final[frozenset[str]] = frozenset(
        {"accounts:logout", "accounts:privacy_ack", "set_language", "javascript-catalog"}
    )

    _EXEMPT_PREFIXES_NORMALISED: Final[tuple[str, ...]] = tuple(
        p if p.endswith("/") else p + "/" for p in EXEMPT_PATH_PREFIXES
    )

    @classmethod
    def _is_exempt_path(cls, path: str) -> bool:
        """Return True iff ``path`` is a machine surface (never gated).

        Uses the same :func:`normalise_path` as
        ``LoginRequiredMiddleware._is_public_path`` so ``..`` traversal
        can't turn a gated path into an exempt one.
        """
        normalised = normalise_path(path)
        if normalised.startswith(cls._EXEMPT_PREFIXES_NORMALISED):
            return True
        return normalised.startswith(cls.SSO_PREFIX) and not normalised.startswith(
            cls.SSO_GATED_PREFIX
        )

    def process_view(self, request, view_func, view_args, view_kwargs):
        version = settings.PRIVACY_POLICY_VERSION
        if version <= 0:
            return None
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return None
        if user.privacy_ack_version >= version:
            return None
        if self._is_exempt_path(request.path):
            return None
        match = getattr(request, "resolver_match", None)
        if match is not None and match.view_name in self.EXEMPT_VIEW_NAMES:
            return None

        url = reverse("accounts:privacy_ack")
        if request.headers.get("HX-Request") == "true":
            # The request path is a fragment endpoint (e.g. a polling
            # partial); come back to the page the user is looking at.
            next_url = self._htmx_page_path(request)
            if next_url:
                url += "?" + urlencode({"next": next_url})
            return HttpResponseClientRedirect(url)
        if request.method in ("GET", "HEAD"):
            url += "?" + urlencode({"next": request.get_full_path()})
        return redirect(url)

    @staticmethod
    def _htmx_page_path(request) -> str:
        """Path + query of ``HX-Current-URL``, or ``""`` if absent.

        Host and scheme are dropped; the ack view still validates ``next``.
        """
        parts = urlsplit(request.headers.get("HX-Current-URL", ""))
        if not parts.path.startswith("/"):
            return ""
        return parts.path + (f"?{parts.query}" if parts.query else "")


class UserLanguageMiddleware:
    """Carry ``User.language`` into sessions that predate the language cookie.

    Login, the switcher and the profile form set the language cookie
    themselves (``apps.accounts.language``). A session that is already
    logged in (7-day rolling, no re-login after a deploy) has no cookie yet;
    for such a request (authenticated user, no cookie) this middleware

    * sets the cookie to ``user.language`` on the response, and
    * on a ``GET`` to a locale-prefixed UI page whose prefix differs from
      ``user.language`` (not HTMX) redirects once to the translated URL.

    Once the cookie exists it never redirects — an explicit ``/en/...`` link is
    respected — but a cookie that differs from ``user.language`` is re-set (a
    change made on another device reaches this browser). Machine surfaces
    (:pyattr:`EXEMPT_PATH_PREFIXES`, the JS catalogue) are never touched;
    WebSockets don't run through HTTP middleware. A cookie the view itself
    set (switcher, profile) wins. Placed directly after
    ``AuthenticationMiddleware``.
    """

    EXEMPT_PATH_PREFIXES: Final[tuple[str, ...]] = (
        "/api/",
        "/sso/",
        "/oidc/",
        "/emergency-login/",
        "/i18n/",
        "/jsi18n/",
        "/static/",
        "/media/",
        "/webpush/",
        "/sw.js/",
        "/manifest.webmanifest/",
        "/__debug__/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def _is_exempt_path(cls, path: str) -> bool:
        normalised = normalise_path(path)
        language = get_language_from_path(normalised)
        if language:
            # ``/de/jsi18n/`` → ``/jsi18n/``
            normalised = normalised[len(language) + 1 :]
        return normalised.startswith(cls.EXEMPT_PATH_PREFIXES)

    def __call__(self, request):
        from apps.accounts.language import (
            is_supported_language,
            localized_url,
            set_language_cookie,
        )

        # Path check first: exempt paths never touch the (lazy) user/session.
        if self._is_exempt_path(request.path):
            return self.get_response(request)
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or not is_supported_language(user.language):
            return self.get_response(request)

        language = user.language
        cookie = request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME)
        if cookie is not None:
            # Cookie present: an explicit prefixed URL is respected (no
            # redirect), but the cookie follows User.language so a change made
            # on another device reaches this browser too.
            response = self.get_response(request)
            if cookie != language and settings.LANGUAGE_COOKIE_NAME not in response.cookies:
                set_language_cookie(response, language)
            return response
        if request.method == "GET" and request.headers.get("HX-Request") != "true":
            path_language = get_language_from_path(request.path_info)
            if path_language and path_language != language:
                full_path = request.get_full_path()
                target = localized_url(full_path, language)
                if target != full_path:
                    response = redirect(target)
                    set_language_cookie(response, language)
                    return response

        response = self.get_response(request)
        if settings.LANGUAGE_COOKIE_NAME not in response.cookies:
            set_language_cookie(response, language)
        return response


def strip_locale_prefix(path: str) -> str:
    """:func:`normalise_path` of ``path`` without its ``/<lang>`` prefix."""
    normalised = normalise_path(path)
    language = get_language_from_path(normalised)
    if language:
        normalised = normalised[len(language) + 1 :]
    return normalised


class SsoModeMiddleware:
    """SSO client mode: hide provider/password surfaces, guard the admin.

    In client mode the club app is the identity provider, so this app's own
    OIDC provider (``/sso/``), its client management (``sso-admin``) and the
    local password flows (set/reset password, e-mail verification, welcome
    mail) answer 404 — for everyone, before the login gate. Matching is on the
    normalised, locale-stripped path.

    The Django admin needs a fresh second factor (``mfa.mfa_fresh``): a
    logged-in user without one is sent through the step-up login. That check
    runs in ``process_view``, i.e. after ``PrivacyAckMiddleware``.

    Provider mode: no-op.
    """

    CLIENT_MODE_404_PREFIXES: Final[tuple[str, ...]] = (
        "/sso/",
        "/sso-admin/",
        "/accounts/set-password/",
        "/accounts/password-reset/",
        "/accounts/verify-email/",
        "/accounts/profile/password/",
    )
    CLIENT_MODE_404_PATTERNS: Final[tuple[re.Pattern, ...]] = (
        re.compile(r"^/accounts/users/[^/]+/welcome/"),
    )
    ADMIN_PREFIX: Final[str] = "/admin/"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from apps.accounts.oidc.mode import is_client_mode

        if is_client_mode() and self._is_hidden_path(request.path):
            raise Http404
        if is_client_mode() and self._is_admin_login(request):
            return self._to_emergency_login(request)
        return self.get_response(request)

    @staticmethod
    def _is_admin_login(request):
        if strip_locale_prefix(request.path) != "/admin/login/":
            return False  # never touch the lazy request.user (session/DB) elsewhere
        user = getattr(request, "user", None)
        return not (user is not None and user.is_authenticated)

    @staticmethod
    def _to_emergency_login(request):
        """The admin login form is no password path in client mode: use the audited one."""
        url = reverse("emergency_login")
        nxt = request.GET.get("next", "")
        if nxt and url_has_allowed_host_and_scheme(
            nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            url += "?" + urlencode({"next": nxt})
        return redirect(url)

    @classmethod
    def _is_hidden_path(cls, path: str) -> bool:
        stripped = strip_locale_prefix(path)
        if stripped.startswith(cls.CLIENT_MODE_404_PREFIXES):
            return True
        return any(p.match(stripped) for p in cls.CLIENT_MODE_404_PATTERNS)

    def process_view(self, request, view_func, view_args, view_kwargs):
        from apps.accounts.oidc.mfa import mfa_fresh
        from apps.accounts.oidc.mode import is_client_mode
        from apps.accounts.oidc.stepup import stepup_redirect

        if not is_client_mode():
            return None
        if not strip_locale_prefix(request.path).startswith(self.ADMIN_PREFIX):
            return None
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or mfa_fresh(request.session):
            return None
        return stepup_redirect(request)
