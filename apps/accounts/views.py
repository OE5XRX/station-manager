import logging
from contextlib import nullcontext
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_not_required
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import (
    CreateView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
)
from django.views.i18n import set_language as django_set_language

from apps.stations.models import StationAssignment
from config.csrf import wants_reauth

from .forms import (
    LoginForm,
    PasswordChangeForm,
    ProfileAddressForm,
    ProfileIdentityForm,
    ProfileProfileForm,
    UserChangeForm,
    UserCreationForm,
)
from .geocoding import geocode_address, lat_lon_to_locator
from .language import is_supported_language, localized_url, set_language_cookie
from .models import AccountAuditLog
from .oidc.mode import is_client_mode
from .oidc.sync import is_emergency_account
from .permissions import AreaPermissionMixin, can, permission_exempt
from .visibility import directory_queryset

logger = logging.getLogger(__name__)

User = get_user_model()


def _client_ip(request):
    """Lazy wrapper around `apps.accounts.views_membership._get_client_ip`.

    Imported lazily to avoid a circular import with views_membership.
    """
    from .views_membership import _get_client_ip

    return _get_client_ip(request)


def _session_backend_path():
    """Pick a session-compatible auth backend from settings.

    ``django.contrib.auth.login()`` complains when multiple
    AUTHENTICATION_BACKENDS are configured and the user wasn't fetched
    via ``authenticate()`` — typical for token-driven flows. We need
    an explicit backend path; skip ``axes.*`` backends since axes only
    intercepts authenticate() and isn't a session-creating backend.
    Falls back to the first listed backend if none match.
    """
    from django.conf import settings

    return next(
        (b for b in settings.AUTHENTICATION_BACKENDS if not b.startswith("axes.")),
        settings.AUTHENTICATION_BACKENDS[0],
    )


# Set of User fields whose changes are tracked in USER_UPDATED audit
# entries (form_valid diffs form.changed_data against this set). Geocoding-
# derived fields (latitude/longitude) are intentionally NOT tracked — they
# are recomputed from `address`, not user-edited.
TRACKED_USER_FIELDS = frozenset(
    {
        "username",
        "email",
        "first_name",
        "last_name",
        "language",
        "bio",
        "avatar",
        "qth_name",
        "qrz_url",
        "phone",
        "address",
        "locator",
        "is_directory_visible",
    }
)


# The login & logout pages must be reachable without a session, otherwise
# we trap unauthenticated users in a redirect loop the moment
# ``LoginRequiredMiddleware`` is active. ``@login_not_required`` is the
# decorator equivalent of marking the view function for the middleware
# to skip.
@method_decorator(login_not_required, name="dispatch")
class LoginView(auth_views.LoginView):
    permission_exempt = "auth-flow"
    template_name = "accounts/login.html"
    authentication_form = LoginForm
    # A stale login tab (user already logged in elsewhere) must not show a
    # login form again; Django validates ``next`` against open redirects.
    redirect_authenticated_user = True

    def dispatch(self, request, *args, **kwargs):
        if is_client_mode():
            return self._client_mode(request)
        if request.user.is_authenticated:
            # Same precedence as Django's ``get_redirect_url``: POST first.
            raw_next = (
                request.POST.get(self.redirect_field_name)
                or request.GET.get(self.redirect_field_name)
                or ""
            )
            # ``next=<login page>`` would make Django raise on an authenticated
            # user (crafted link); treat it as no ``next`` at all.
            if raw_next.split("?")[0] == request.path:
                return HttpResponseRedirect(resolve_url(settings.LOGIN_REDIRECT_URL))
            # OIDC ``prompt=login``: keep showing the form to a logged-in user.
            if wants_reauth(raw_next):
                self.redirect_authenticated_user = False
        return super().dispatch(request, *args, **kwargs)

    def _client_mode(self, request):
        """SSO client mode: no password form, sign-in happens at the club app."""
        if request.method not in ("GET", "HEAD"):
            return HttpResponseNotAllowed(["GET", "HEAD"])
        failed = "failed" in request.GET
        logged_out = "logged_out" in request.GET
        if failed or logged_out:
            return render(
                request,
                "accounts/login_sso.html",
                {
                    "failed": failed,
                    "logged_out": logged_out,
                    "sso_login_url": reverse("oidc_authentication_init"),
                },
            )
        url = reverse("oidc_authentication_init")
        next_url = request.GET.get(self.redirect_field_name)
        if next_url:
            url += "?" + urlencode({self.redirect_field_name: next_url})
        return HttpResponseRedirect(url)

    def form_valid(self, form):
        """Log in, then continue in the user's language (cookie + URL prefix).

        Unprefixed targets (``/sso/authorize/?...``) keep their URL; the
        cookie selects the language there.
        """
        response = super().form_valid(form)
        language = form.get_user().language
        if set_language_cookie(response, language):
            response["Location"] = localized_url(response["Location"], language)
        return response


@login_not_required
@permission_exempt("locale switch")
def set_language(request):
    """Django's ``set_language`` + persist the choice on a logged-in user.

    Mounted at Django's own path ``/i18n/setlang/`` (name ``set_language``)
    in ``config/urls.py``. Anonymous users get the unchanged Django
    behaviour (cookie only).
    """
    response = django_set_language(request)
    language = request.POST.get("language")
    if (
        request.method == "POST"
        and request.user.is_authenticated
        and is_supported_language(language)
        and request.user.language != language
    ):
        request.user.language = language
        request.user.save(update_fields=["language"])
    # Django's translate_url resolves ``next`` under the *active* language, so
    # a ``next`` whose prefix differs from the cookie language comes back
    # untranslated; resolve it under its own prefix instead (same as login).
    if (
        request.method == "POST"
        and is_supported_language(language)
        and response.has_header("Location")
    ):
        response["Location"] = localized_url(response["Location"], language)
    return response


@method_decorator(login_not_required, name="dispatch")
class LogoutView(auth_views.LogoutView):
    permission_exempt = "auth-flow"

    def post(self, request, *args, **kwargs):
        if not is_client_mode():
            return super().post(request, *args, **kwargs)
        id_token = request.session.get("oidc_id_token")
        auth_logout(request)
        login_url = reverse("accounts:login") + "?logged_out=1"
        if not id_token:
            # Emergency (or pre-SSO) session: nothing to end at the club app.
            return HttpResponseRedirect(login_url)
        params = {
            "id_token_hint": id_token,
            "client_id": settings.OIDC_RP_CLIENT_ID,
            "post_logout_redirect_uri": request.build_absolute_uri(reverse("oidc_logged_out")),
        }
        return HttpResponseRedirect(f"{settings.OIDC_OP_LOGOUT_ENDPOINT}?{urlencode(params)}")


class StepUpFailedView(TemplateView):
    """Step-up at the club app did not yield a fresh second factor."""

    permission_exempt = "auth-flow"
    template_name = "accounts/stepup_failed.html"

    def dispatch(self, request, *args, **kwargs):
        if not is_client_mode():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["profile_url"] = settings.SSO_PROFILE_URL
        ctx["retry"] = self.request.GET.get("retry") == "1"
        if ctx["retry"]:
            from apps.accounts.oidc.stepup import stepup_target

            ctx["retry_url"] = stepup_target(
                self.request.session, self.request.session.get("oidc_login_next")
            )
        return ctx


class ProfileView(AreaPermissionMixin, TemplateView):
    area = "profile"
    verb = "use"
    template_name = "accounts/profile.html"

    def dispatch(self, request, *args, **kwargs):
        # Client mode: identity, password and second factor live at the club app.
        if is_client_mode() and request.user.is_authenticated:
            return HttpResponseRedirect(settings.SSO_PROFILE_URL)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx["identity_form"] = ProfileIdentityForm(instance=user, prefix="identity")
        ctx["profile_form"] = ProfileProfileForm(instance=user, prefix="profile")
        ctx["address_form"] = ProfileAddressForm(instance=user, prefix="address")
        ctx["password_form"] = PasswordChangeForm(user=user)
        ctx["onboarding_hints"] = self._onboarding_hints(user)
        from apps.sso.views import _active_sessions_for

        ctx["self_sessions"] = _active_sessions_for(user)
        return ctx

    def post(self, request, *args, **kwargs):
        form_name = request.POST.get("form_name", "")
        user = request.user
        if form_name == "identity":
            return self._save_identity(request, user)
        if form_name == "profile":
            return self._save_profile(request, user)
        if form_name == "address":
            return self._save_address(request, user)
        messages.error(request, _("Unknown form."))
        return redirect("accounts:profile")

    def _save_identity(self, request, user):
        form = ProfileIdentityForm(request.POST, instance=user, prefix="identity")
        if form.is_valid():
            changed = set(form.changed_data)
            new_email = form.cleaned_data.get("email") if "email" in changed else None
            form.save()
            # USER_UPDATED audit excludes "email" — that change is still pending.
            self._emit_user_updated(request, user, changed - {"email"})
            if new_email:
                self._trigger_email_verify(request, user, new_email)
            new_language = (
                user.language
                if "language" in changed and is_supported_language(user.language)
                else None
            )
            # The flash renders on the next page, which is already in the new
            # language: build it in that language (str() — a lazy string would
            # be evaluated later under the request's old language).
            with translation.override(new_language) if new_language else nullcontext():
                if new_email:
                    messages.info(
                        request,
                        str(
                            _(
                                "Confirmation link sent to %(new)s. "
                                "Until you click it, %(old)s stays active."
                            )
                        )
                        % {"new": new_email, "old": user.email},
                    )
                if changed - {"email"}:
                    messages.success(request, str(_("Identity updated.")))
            if new_language:
                response = redirect(localized_url(reverse("accounts:profile"), new_language))
                set_language_cookie(response, new_language)
                return response
        else:
            for errors in form.errors.values():
                messages.error(request, "; ".join(errors))
        return redirect("accounts:profile")

    def _trigger_email_verify(self, request, user, new_email):
        from django.db import transaction

        from .emails import send_account_email
        from .models import AccountToken
        from .tokens import invalidate_pending_tokens, issue_token

        with transaction.atomic():
            invalidate_pending_tokens(user, AccountToken.TokenType.VERIFY)
            raw = issue_token(
                user,
                AccountToken.TokenType.VERIFY,
                payload={"new_email": new_email},
                ip=_client_ip(request),
            )
            send_account_email(
                user,
                "verify",
                {
                    "raw_token": raw,
                    "new_email": new_email,
                    "old_email": user.email,
                    "override_to": new_email,
                },
            )
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.EMAIL_VERIFY_REQUESTED,
                actor=user,
                target_user=user,
                message="email change requested",
                ip_address=_client_ip(request),
            )

    def _save_profile(self, request, user):
        form = ProfileProfileForm(request.POST, request.FILES, instance=user, prefix="profile")
        if form.is_valid():
            changed = set(form.changed_data)
            form.save()
            self._emit_user_updated(request, user, changed)
            messages.success(request, _("Profile updated."))
        else:
            for errors in form.errors.values():
                messages.error(request, "; ".join(errors))
        return redirect("accounts:profile")

    def _save_address(self, request, user):
        # Snapshot the locator from the in-memory user instance BEFORE the
        # form runs is_valid() (which mutates `user` via _post_clean →
        # construct_instance), so _maybe_geocode can restore it on
        # geocode-fail. The form includes locator and would otherwise blow
        # away a previously-stored value when the user edits address
        # without touching locator (POST sends "").
        pre_locator = user.locator
        form = ProfileAddressForm(request.POST, instance=user, prefix="address")
        if form.is_valid():
            changed = set(form.changed_data)
            form.save()
            self._maybe_geocode(user, changed, pre_locator)
            self._emit_user_updated(request, user, changed)
            messages.success(request, _("Address updated."))
        else:
            for errors in form.errors.values():
                messages.error(request, "; ".join(errors))
        return redirect("accounts:profile")

    def _maybe_geocode(self, user, changed_fields, pre_locator=""):
        if "address" not in changed_fields:
            return
        if not user.address:
            user.latitude = None
            user.longitude = None
            if "locator" not in changed_fields:
                user.locator = ""
            user.save(update_fields=["latitude", "longitude", "locator"])
            return
        coords = geocode_address(user.address)
        if coords:
            lat, lon = coords
            user.latitude = lat
            user.longitude = lon
            if "locator" not in changed_fields:
                user.locator = lat_lon_to_locator(float(lat), float(lon))
            user.save(update_fields=["latitude", "longitude", "locator"])
        elif "locator" not in changed_fields and user.locator != pre_locator:
            # Fail closed: Nominatim returned no coords. The browser-rendered
            # form pre-populates the locator input from the instance, so a
            # POST that leaves locator untouched arrives with the existing
            # value and `changed_fields` does not include "locator". If for
            # any reason form.save() still blanked it (e.g. an artificial
            # POST without the field), restore the pre-save value so the
            # user's existing locator isn't lost just because Nominatim was
            # down.
            #
            # Manual-override path: when the user deliberately typed a value
            # (or cleared it), "locator" IS in changed_fields → skip restore
            # and honor the user's intent.
            user.locator = pre_locator
            user.save(update_fields=["locator"])

    def _emit_user_updated(self, request, user, changed_fields):
        tracked = changed_fields & TRACKED_USER_FIELDS
        if not tracked:
            return
        AccountAuditLog.log(
            event_type=AccountAuditLog.EventType.USER_UPDATED,
            actor=user,
            target_user=user,
            message=f"self-edit changed: {', '.join(sorted(tracked))}",
            ip_address=_client_ip(request),
        )

    def _onboarding_hints(self, user):
        return {
            "name_missing": not (user.first_name or user.last_name),
            "avatar_missing": not user.avatar,
            "bio_missing": not user.bio,
            "qth_missing": not user.qth_name,
            "address_missing": not user.address,
        }


class ProfilePasswordChangeView(AreaPermissionMixin, View):
    """Self-only password change endpoint posted from the Profile page."""

    area = "profile"
    verb = "use"

    http_method_names = ["post"]

    def post(self, request):
        from django.contrib.auth import update_session_auth_hash

        form = PasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.PASSWORD_CHANGED,
                actor=request.user,
                target_user=request.user,
                message="self-edit changed: password",
                ip_address=_client_ip(request),
            )
            messages.success(request, _("Password updated successfully."))
        else:
            for errors in form.errors.values():
                messages.error(request, "; ".join(errors))
        return redirect("accounts:profile")


@method_decorator(login_not_required, name="dispatch")
class SetPasswordView(View):
    """Consume a WELCOME or RESET token and set a fresh password.

    GET-Phase: looks up the token but does NOT mark used (so Outlook
    Safe-Links + similar email-scanners don't consume it on link preview).
    POST-Phase: validates password form, then consumes token, then sets
    password, then auto-logs-in.
    """

    permission_exempt = "auth-flow"

    template_name = "accounts/set_password.html"

    def get(self, request, token):
        from .forms import SetPasswordForm

        token_row = self._lookup(token)
        if token_row is None:
            return self._invalid_response(request)
        form = SetPasswordForm(user=token_row.user)
        return render(request, self.template_name, {"form": form, "token": token})

    def post(self, request, token):
        from django.db import transaction

        from .forms import SetPasswordForm
        from .tokens import consume_token

        token_row = self._lookup(token)
        if token_row is None:
            return self._invalid_response(request)
        form = SetPasswordForm(user=token_row.user, data=request.POST)
        if form.is_valid():
            with transaction.atomic():
                consumed = consume_token(token, token_row.token_type)
                if consumed is None:
                    # Another request beat us to the consume.
                    return self._invalid_response(request)
                form.save()
                AccountAuditLog.log(
                    event_type=AccountAuditLog.EventType.PASSWORD_SET_FROM_TOKEN,
                    actor=token_row.user,
                    target_user=token_row.user,
                    message=f"via {token_row.token_type}",
                    ip_address=_client_ip(request),
                )
            auth_login(request, token_row.user, backend=_session_backend_path())
            messages.success(request, _("Password set. Welcome to OE5XRX."))
            return redirect("accounts:profile")
        return render(request, self.template_name, {"form": form, "token": token})

    def _lookup(self, raw):
        import hashlib

        from .models import AccountToken

        secret_hash = hashlib.sha256(raw.encode()).hexdigest()
        return AccountToken.objects.filter(
            secret_hash=secret_hash,
            token_type__in=[
                AccountToken.TokenType.WELCOME,
                AccountToken.TokenType.RESET,
            ],
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
            user__is_active=True,  # block tokens for deactivated users
        ).first()

    def _invalid_response(self, request):
        messages.error(
            request,
            _(
                "Link invalid or expired. Ask an admin for a new Welcome link, "
                "or request a password reset."
            ),
        )
        return redirect("accounts:login")


@method_decorator(login_not_required, name="dispatch")
class VerifyEmailView(View):
    """GET-only: swap the user's email to the pending verified address.

    Idempotent in the sense that a second click on the same link shows
    an "invalid or expired" message — the token is single-use.
    """

    permission_exempt = "auth-flow"

    http_method_names = ["get"]

    def get(self, request, token):
        import hashlib

        from django.db import transaction

        from .models import AccountToken

        # Lookup WITHOUT consuming: if the race-guard fails, the user can
        # click again later (e.g. once the conflicting email is freed).
        # Also filter deactivated users — consistent with SetPasswordView.
        secret_hash = hashlib.sha256(token.encode()).hexdigest()
        token_row = AccountToken.objects.filter(
            secret_hash=secret_hash,
            token_type=AccountToken.TokenType.VERIFY,
            used_at__isnull=True,
            expires_at__gt=timezone.now(),
            user__is_active=True,
        ).first()
        if token_row is None:
            messages.error(request, _("Email verification link invalid or expired."))
            return redirect("accounts:login")

        new_email = token_row.payload.get("new_email", "")
        if not new_email:
            messages.error(request, _("Email verification token has no target address."))
            return redirect("accounts:login")
        # Commit: race-check + consume + swap + audit all in one transaction.
        # The race-check INSIDE the lock closes the window between the
        # pre-check and the swap. Token is only marked used AFTER the
        # email swap commits, so the user can re-click if the conflict
        # was a false positive (e.g. the conflicting user releases the
        # email).
        with transaction.atomic():
            # SELECT FOR UPDATE so two concurrent clicks serialize.
            # Re-apply user__is_active=True so a deactivation between
            # the unlocked pre-lookup and the lock-acquire is caught.
            # Catch DoesNotExist for the rare case where the row was
            # deleted in the meantime (e.g. user hard-deleted via
            # CASCADE) — return the same generic-invalid response
            # instead of 500-ing.
            try:
                locked = AccountToken.objects.select_for_update().get(
                    pk=token_row.pk, user__is_active=True
                )
            except AccountToken.DoesNotExist:
                messages.error(request, _("Email verification link invalid or expired."))
                return redirect("accounts:login")
            if not locked.is_active():
                messages.error(request, _("Email verification link invalid or expired."))
                return redirect("accounts:login")
            # Race-guard inside the transaction: another account may have
            # grabbed the target email since the verify-request was issued
            # OR since our unlocked pre-fetch above.
            if User.objects.exclude(pk=locked.user.pk).filter(email__iexact=new_email).exists():
                messages.error(
                    request,
                    _("Cannot verify: another account is already using %(email)s.")
                    % {"email": new_email},
                )
                target = "accounts:profile" if request.user.is_authenticated else "accounts:login"
                return redirect(target)
            locked.user.email = new_email
            # The DB-level case-insensitive unique constraint on
            # accounts.User.email is the final backstop against two
            # parallel verify-clicks claiming the same email — if
            # both passed the race-guard above (rare but possible),
            # exactly one save() commits and the other raises
            # IntegrityError, which we translate to a user-facing
            # "another account uses this email" message.
            from django.db import IntegrityError

            try:
                locked.user.save(update_fields=["email"])
            except IntegrityError:
                messages.error(
                    request,
                    _("Cannot verify: another account is already using %(email)s.")
                    % {"email": new_email},
                )
                target = "accounts:profile" if request.user.is_authenticated else "accounts:login"
                return redirect(target)
            locked.used_at = timezone.now()
            locked.save(update_fields=["used_at"])
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.EMAIL_VERIFIED,
                actor=locked.user,
                target_user=locked.user,
                message="email changed",
                ip_address=_client_ip(request),
            )
        messages.success(request, _("Email updated to %(email)s.") % {"email": new_email})
        if request.user.is_authenticated and request.user.pk == token_row.user.pk:
            return redirect("accounts:profile")
        return redirect("accounts:login")


@method_decorator(login_not_required, name="dispatch")
class PasswordResetRequestView(View):
    """Anon endpoint: 'I forgot my password, send me a reset link.'

    Timing-safe and rate-limited. Always responds with the same
    generic message (no email-enumeration). Rate-limit hits are
    audit-logged (PASSWORD_RESET_RATE_LIMITED, target_user=None
    when email is unknown). Successful issue is audit-logged
    (PASSWORD_RESET_REQUESTED). Plain unknown-email requests are
    NOT audit-logged — that would flood the audit feed and serve
    no forensic purpose beyond what the web-server access log
    already shows.
    """

    permission_exempt = "auth-flow"

    template_name = "accounts/password_reset_request.html"

    def get(self, request):
        from .forms import PasswordResetRequestForm

        return render(request, self.template_name, {"form": PasswordResetRequestForm()})

    def post(self, request):
        from django.db import transaction

        from .emails import send_account_email
        from .forms import PasswordResetRequestForm
        from .models import AccountToken
        from .throttle import _ip_rate_exceeded, _user_rate_exceeded
        from .tokens import invalidate_pending_tokens, issue_token

        form = PasswordResetRequestForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        email = form.cleaned_data["email"].strip()
        ip = _client_ip(request)

        if _ip_rate_exceeded(ip):
            self._audit_rate_limited(ip, reason="ip")
            return self._generic_success(request, email)

        try:
            user = User.objects.get(email__iexact=email, is_active=True)
        except User.DoesNotExist:
            return self._generic_success(request, email)
        except User.MultipleObjectsReturned:
            # E-mail is no longer unique (SSO client mode), so duplicates are
            # legal. Fail closed with the same generic response: never send a
            # reset link to an ambiguous account, never leak the anomaly.
            return self._generic_success(request, email)

        if _user_rate_exceeded(user):
            self._audit_rate_limited(ip, target_user=user, reason="user")
            return self._generic_success(request, email)

        with transaction.atomic():
            invalidate_pending_tokens(user, AccountToken.TokenType.RESET)
            raw = issue_token(user, AccountToken.TokenType.RESET, ip=ip)
            send_account_email(user, "reset", {"raw_token": raw})
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.PASSWORD_RESET_REQUESTED,
                actor=None,
                target_user=user,
                message="reset link sent",
                ip_address=ip,
            )

        return self._generic_success(request, email)

    def _generic_success(self, request, email):
        messages.info(
            request,
            _(
                "If %(email)s is a registered account, a password reset link "
                "has been sent. Check your inbox."
            )
            % {"email": email},
        )
        return redirect("accounts:login")

    def _audit_rate_limited(self, ip, target_user=None, reason=""):
        AccountAuditLog.log(
            event_type=AccountAuditLog.EventType.PASSWORD_RESET_RATE_LIMITED,
            actor=None,
            target_user=target_user,
            message=f"rate limited ({reason})",
            ip_address=ip,
        )


class ResendWelcomeView(AreaPermissionMixin, View):
    """Admin-only: re-issue a Welcome token + mail.

    Useful when the original Welcome-Mail expired (7d) or got lost.
    Refuses if:
    - the user already has a usable password (no point),
    - the user is deactivated (token would be unusable — consume_token
      filters user__is_active=True),
    - the user has no email set (mail-send would fail or land in
      a black hole).
    """

    area = "users"
    verb = "manage"

    http_method_names = ["post"]

    def post(self, request, pk):
        from django.db import transaction
        from django.shortcuts import get_object_or_404

        from .emails import send_account_email
        from .models import AccountToken
        from .tokens import invalidate_pending_tokens, issue_token

        user = get_object_or_404(User, pk=pk)
        if user.has_usable_password():
            messages.error(request, _("User already has a password set."))
            return redirect("accounts:user_detail", pk=pk)
        if not user.is_active:
            messages.error(
                request,
                _("Cannot resend Welcome: user is deactivated. Re-activate first."),
            )
            return redirect("accounts:user_detail", pk=pk)
        if not user.email:
            messages.error(
                request,
                _("Cannot resend Welcome: user has no email address. Set one first."),
            )
            return redirect("accounts:user_detail", pk=pk)
        with transaction.atomic():
            invalidate_pending_tokens(user, AccountToken.TokenType.WELCOME)
            raw = issue_token(user, AccountToken.TokenType.WELCOME, ip=_client_ip(request))
            send_account_email(
                user,
                "welcome",
                {
                    "raw_token": raw,
                    "actor": request.user.username,
                },
            )
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.WELCOME_TOKEN_SENT,
                actor=request.user,
                target_user=user,
                message="welcome link re-sent",
                ip_address=_client_ip(request),
            )
        messages.success(request, _("Welcome link re-sent."))
        return redirect("accounts:user_detail", pk=pk)


class UserListView(AreaPermissionMixin, ListView):
    """Audience-aware list (``users.view``).

    Managers (``users.manage``) see everyone incl. Applicants and the
    lifecycle buckets; Members see the active, non-Applicant directory
    (``visibility.directory_queryset``). Applicants are refused with 403 by
    the area gate. Filter-bar params (q, role, status) are applied on top.
    """

    area = "users"
    model = User
    template_name = "accounts/user_list.html"
    context_object_name = "users"
    paginate_by = 25

    def _is_manager(self):
        return can(self.request.user, "users", "manage")

    def get_queryset(self):
        is_manager = self._is_manager()
        if is_manager:
            # Managers start from everyone and pick a lifecycle bucket
            # (active/inactive/deleted/all). Default "active" hides
            # soft-deleted AND deactivated users.
            qs = User.objects.all()
            show = self.request.GET.get("show", "active")
            if show == "deleted":
                qs = qs.filter(deleted_at__isnull=False)
            elif show == "inactive":
                qs = qs.filter(deleted_at__isnull=True, is_active=False)
            elif show != "all":
                qs = qs.filter(deleted_at__isnull=True, is_active=True)
        else:
            # Non-managers get the shared directory queryset (active, not
            # deleted, no Applicants) — the same set the users API returns.
            qs = directory_queryset(self.request.user)
        qs = qs.order_by("username")

        q = self.request.GET.get("q", "").strip()
        if q and is_manager:
            qs = qs.filter(
                Q(username__icontains=q)
                | Q(email__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
            )
        elif q:
            # Non-managers search the callsign only: email/names are hidden on
            # some rows (is_directory_visible=False), a substring search on
            # them would leak those values. Same rule as the users API.
            qs = qs.filter(username__icontains=q)

        role = self.request.GET.get("role", "")
        valid_roles = {x.value for x in User.MembershipLevel}
        if not is_manager:
            valid_roles -= {User.MembershipLevel.APPLICANT.value}
        if role in valid_roles:
            qs = qs.filter(membership_level=role)

        if not is_manager and is_client_mode():
            return qs  # members see no topology column in client mode
        return qs.prefetch_related(
            "region_assignments__region",
            "station_assignments__station",
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["is_admin_view"] = self._is_manager()
        ctx["is_member_view"] = not ctx["is_admin_view"]
        ctx["filter_q"] = self.request.GET.get("q", "")
        ctx["filter_role"] = self.request.GET.get("role", "")
        # Mirror get_queryset's hard-pinning for non-admin viewers so the
        # template's active-pill state matches the actual queryset.
        if ctx["is_admin_view"]:
            ctx["filter_show"] = self.request.GET.get("show", "active")
        else:
            ctx["filter_show"] = "active"
        return ctx


class UserCreateView(AreaPermissionMixin, CreateView):
    area = "users"
    verb = "manage"
    model = User
    template_name = "accounts/user_form.html"
    form_class = UserCreationForm

    def dispatch(self, request, *args, **kwargs):
        # Client mode: accounts are provisioned from the club app only.
        if is_client_mode():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse("accounts:user_detail", kwargs={"pk": self.object.pk})

    def form_valid(self, form):
        from django.db import transaction

        from .emails import send_account_email
        from .models import AccountToken
        from .tokens import issue_token

        with transaction.atomic():
            user = form.save(commit=False)
            user.save()
            self.object = user
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.USER_CREATED,
                actor=self.request.user,
                target_user=user,
                message=user.username,
                ip_address=_client_ip(self.request),
            )
            raw = issue_token(
                user,
                AccountToken.TokenType.WELCOME,
                ip=_client_ip(self.request),
            )
            send_account_email(
                user,
                "welcome",
                {
                    "raw_token": raw,
                    "actor": self.request.user.username,
                },
            )
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.WELCOME_TOKEN_SENT,
                actor=self.request.user,
                target_user=user,
                message="welcome link sent",
                ip_address=_client_ip(self.request),
            )
        messages.success(
            self.request,
            _("User created. Welcome link sent to %(email)s.") % {"email": user.email},
        )
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form_title"] = _("Create User")
        return context


class UserUpdateView(AreaPermissionMixin, UpdateView):
    area = "users"
    verb = "manage"
    model = User
    template_name = "accounts/user_form.html"
    form_class = UserChangeForm

    def dispatch(self, request, *args, **kwargs):
        # Client mode: accounts are provisioned from the club app only.
        if is_client_mode():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse("accounts:user_detail", kwargs={"pk": self.object.pk})

    def form_valid(self, form):
        changed_fields = set(form.changed_data)
        response = super().form_valid(form)
        self._maybe_geocode(self.object, changed_fields)

        tracked = changed_fields & TRACKED_USER_FIELDS
        if tracked:
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.USER_UPDATED,
                actor=self.request.user,
                target_user=self.object,
                message=f"changed: {', '.join(sorted(tracked))}",
                ip_address=_client_ip(self.request),
            )
        if "is_active" in changed_fields:
            event = (
                AccountAuditLog.EventType.USER_ACTIVATED
                if self.object.is_active
                else AccountAuditLog.EventType.USER_DEACTIVATED
            )
            AccountAuditLog.log(
                event_type=event,
                actor=self.request.user,
                target_user=self.object,
                message="",
                ip_address=_client_ip(self.request),
            )

        messages.success(self.request, _("User updated successfully."))
        return response

    def _maybe_geocode(self, user, changed_fields):
        if "address" not in changed_fields:
            return
        if not user.address:
            user.latitude = None
            user.longitude = None
            if "locator" not in changed_fields:
                user.locator = ""
            user.save(update_fields=["latitude", "longitude", "locator"])
            return
        coords = geocode_address(user.address)
        if coords:
            lat, lon = coords
            user.latitude = lat
            user.longitude = lon
            if "locator" not in changed_fields:
                user.locator = lat_lon_to_locator(float(lat), float(lon))
            user.save(update_fields=["latitude", "longitude", "locator"])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["form_title"] = _("Edit User")
        return context


def _revoke_all_topology(request, user):
    """Auto-revoke alle Region- + Station-Assignments des Users.

    Returnt eine Liste menschenlesbarer Strings ("Station-Admin: OE5XRX")
    die im Success-Banner gezeigt werden, damit der Admin weiß welche
    Positionen jetzt frei sind.

    Audit-emission läuft über den post_delete-Signal-Handler in
    ``apps.stations.signals`` — wir stashen ``_revoke_reason`` +
    ``_revoke_actor`` auf der Instance, der Signal-Handler liest die
    Marker und schreibt ``reason=user_soft_deleted`` in die Message.
    Doppelt-Audit wird so vermieden.
    """
    freed = []
    for assignment in list(user.region_assignments.select_related("region")):
        freed.append(f"Region-{assignment.get_role_display()}: {assignment.region.name}")
        assignment._revoke_reason = "user_soft_deleted"
        assignment._revoke_actor = request.user
        assignment.delete()

    for assignment in list(user.station_assignments.select_related("station")):
        label = assignment.station.callsign or assignment.station.name
        freed.append(f"Station-{assignment.get_role_display()}: {label}")
        assignment._revoke_reason = "user_soft_deleted"
        assignment._revoke_actor = request.user
        assignment.delete()
    return freed


def _revoke_sso(request, user):
    """Revoke alle SSO-Grants + Sessions des Users.

    Keine per-event Audits — der USER_SOFT_DELETED-Audit plus die
    Impact-Counts auf der Confirm-Page reichen als Forensik.

    ``AppGrant`` has only ``revoked_at`` (no ``revoked_by`` — the
    audit-trail uses ``SsoAuditLog`` for accountability). ``TokenSession``
    has both ``revoked_at`` and ``revoked_by``.
    """
    now = timezone.now()
    if hasattr(user, "app_grants"):
        user.app_grants.filter(revoked_at__isnull=True).update(revoked_at=now)
    if hasattr(user, "token_sessions"):
        # Carry the revoke_reason explicitly. The post_save signal that
        # would normally set USER_DEACTIVATED runs AFTER this update, but
        # by then revoked_at is non-NULL and the signal's idempotent
        # filter skips these rows — without this kwarg the reason would
        # stay blank and we lose forensic continuity.
        from apps.sso.models import TokenSession

        user.token_sessions.filter(revoked_at__isnull=True).update(
            revoked_at=now,
            revoked_by=request.user,
            revoke_reason=TokenSession.RevokeReason.USER_DEACTIVATED,
        )


class UserSoftDeleteView(AreaPermissionMixin, View):
    """Soft-delete an active user.

    GET shows the impact confirm-page (counts of topology assignments,
    SSO grants, sessions, group memberships, pending tokens). POST runs
    the atomic 6-step lifecycle: topology revoke → tokens invalidate →
    SSO revoke → groups clear → deleted_at/deleted_by/is_active stamp →
    USER_SOFT_DELETED audit.

    A 404 is returned if the user is already soft-deleted — re-soft-
    delete is meaningless. Restore (Task 5) is the inverse path for
    soft-deleted users.
    """

    area = "users"
    verb = "manage"

    template_name = "accounts/user_confirm_soft_delete.html"

    def get_object(self):
        # 404 wenn schon soft-deleted — Re-Soft-Delete nicht möglich.
        return get_object_or_404(
            User,
            pk=self.kwargs["pk"],
            deleted_at__isnull=True,
        )

    def get(self, request, pk):
        target = self.get_object()
        ctx = {
            "target_user": target,
            "n_station_assignments": target.station_assignments.count(),
            "n_region_assignments": target.region_assignments.count(),
            "station_admin_assignments": list(
                target.station_assignments.filter(
                    role=StationAssignment.Role.ADMIN
                ).select_related("station")
            ),
            # Only count ACTIVE grants — those are the ones the soft-delete
            # flow will revoke. Counting already-revoked grants would
            # over-report the impact.
            "n_sso_grants": (
                target.app_grants.filter(revoked_at__isnull=True).count()
                if hasattr(target, "app_grants")
                else 0
            ),
            "n_active_sessions": (
                target.token_sessions.filter(revoked_at__isnull=True).count()
                if hasattr(target, "token_sessions")
                else 0
            ),
            "n_group_memberships": target.groups.count(),
            "n_pending_tokens": target.account_tokens.filter(used_at__isnull=True).count(),
        }
        return render(request, self.template_name, ctx)

    def post(self, request, pk):
        target = self.get_object()
        if target == request.user:
            messages.error(request, _("You cannot delete your own account."))
            return redirect("accounts:user_detail", pk=pk)

        with transaction.atomic():
            freed_positions = _revoke_all_topology(request, target)
            target.account_tokens.filter(used_at__isnull=True).update(used_at=timezone.now())
            _revoke_sso(request, target)
            target.groups.clear()
            target.deleted_at = timezone.now()
            target.deleted_by = request.user
            target.is_active = False
            target.save(
                update_fields=[
                    "deleted_at",
                    "deleted_by",
                    "is_active",
                ]
            )
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.USER_SOFT_DELETED,
                actor=request.user,
                target_user=target,
                message=target.username,
                ip_address=_client_ip(request),
            )

        if freed_positions:
            lines = "\n".join(f"  • {p}" for p in freed_positions)
            messages.warning(
                request,
                _("User soft-deleted. Free positions:\n%(lines)s\nReassign as needed.")
                % {"lines": lines},
            )
        else:
            messages.success(request, _("User soft-deleted."))
        return HttpResponseRedirect(reverse("accounts:user_list") + "?show=deleted")


class UserRestoreView(AreaPermissionMixin, View):
    """Restore a soft-deleted user.

    POST-only. 404 if the user is not soft-deleted. Pre-commit conflict
    checks for email + username (case-insensitive) against any active
    user — between soft-delete and restore another account could have
    grabbed the identifier. Topology assignments, SSO grants, group
    memberships and account tokens are NOT restored — they were
    revoked at soft-delete time and admin re-assigns manually.
    """

    area = "users"
    verb = "manage"

    http_method_names = ["post"]

    def post(self, request, pk):
        target = get_object_or_404(
            User,
            pk=pk,
            deleted_at__isnull=False,
        )
        # Email-conflict check: another active user grabbed the email?
        # Skip when target.email is empty — the DB unique constraint
        # explicitly excludes empty emails (~Q(email="")), so two users
        # with blank emails coexist legally. Without this guard, the
        # ProfileIdentityForm.clean_email check + restore would block
        # any restore on a no-email user whenever any other active user
        # also has a blank email (which is common for legacy rows).
        clashing_email = None
        # E-mail is only unique in provider mode (client mode: SSO owns identity).
        if target.email and not is_client_mode():
            clashing_email = (
                User.objects.active()
                .filter(email__iexact=target.email)
                .exclude(pk=target.pk)
                .first()
            )
        if clashing_email:
            messages.error(
                request,
                _(
                    "Cannot restore: another active user (%(other)s) is using "
                    "%(email)s. Either change %(other)s's email first, or update "
                    "%(name)s's email before restoring."
                )
                % {
                    "other": clashing_email.username,
                    "email": target.email,
                    "name": target.username,
                },
            )
            return redirect("accounts:user_detail", pk=pk)

        # Username-conflict check
        clashing_username = (
            User.objects.active()
            .filter(username__iexact=target.username)
            .exclude(pk=target.pk)
            .first()
        )
        if clashing_username:
            messages.error(
                request,
                _(
                    "Cannot restore: another active user is using callsign "
                    "%(name)s. Soft-delete or rename them first."
                )
                % {"name": target.username},
            )
            return redirect("accounts:user_detail", pk=pk)

        try:
            with transaction.atomic():
                target.deleted_at = None
                target.deleted_by = None
                fields = ["deleted_at", "deleted_by"]
                if not is_client_mode() or is_emergency_account(target):
                    # Client mode: the club app owns the active state; the next
                    # login or active push reactivates the account. The emergency
                    # account is never pushed, so it is reactivated here.
                    target.is_active = True
                    fields.append("is_active")
                target.save(update_fields=fields)
                restoring_emergency = is_client_mode() and is_emergency_account(target)
                AccountAuditLog.log(
                    event_type=AccountAuditLog.EventType.USER_RESTORED,
                    actor=request.user,
                    target_user=target,
                    message=(
                        f"{target.username} (emergency account)"
                        if restoring_emergency
                        else target.username
                    ),
                    ip_address=_client_ip(request),
                )
        except IntegrityError:
            # Race fallback: between our pre-checks above and the save(),
            # another admin may have created/restored a user with the
            # same callsign or email, tripping the conditional UNIQUE
            # constraints. Surface a user-facing error instead of 500ing.
            logger.warning(
                "Restore failed for user %s due to UNIQUE-conflict race",
                target.pk,
            )
            messages.error(
                request,
                _(
                    "Cannot restore %(name)s: a conflicting active user was "
                    "created in the meantime. Refresh the page to see the "
                    "current state."
                )
                % {"name": target.username},
            )
            return redirect("accounts:user_detail", pk=pk)
        if restoring_emergency:
            from apps.accounts.oidc.emergency import send_emergency_restore_alert

            send_emergency_restore_alert(target, request.user)
        messages.success(
            request,
            _(
                "User %(name)s restored. Topology assignments were revoked at "
                "delete-time and need to be re-assigned."
            )
            % {"name": target.username},
        )
        if is_client_mode() and not is_emergency_account(target):
            messages.info(
                request,
                _(
                    "The account stays inactive until the club app reports it as "
                    "active (next login or sync)."
                ),
            )
        return redirect("accounts:user_detail", pk=pk)


class UserHardPurgeView(AreaPermissionMixin, View):
    area = "users"
    verb = "manage"
    template_name = "accounts/user_confirm_hard_purge.html"

    def get_object(self):
        # Critical guard: only soft-deleted users are hard-purgeable.
        # Active user → 404. No UI path exposes this URL for active users.
        return get_object_or_404(
            User,
            pk=self.kwargs["pk"],
            deleted_at__isnull=False,
        )

    def get(self, request, pk):
        target = self.get_object()
        return render(
            request,
            self.template_name,
            {
                "target_user": target,
                "deleted_at": target.deleted_at,
                "deleted_by": target.deleted_by,
                "n_audit_as_actor": AccountAuditLog.objects.filter(actor=target).count(),
                "n_audit_as_target": AccountAuditLog.objects.filter(target_user=target).count(),
            },
        )

    def post(self, request, pk):
        with transaction.atomic():
            # Re-fetch under SELECT FOR UPDATE so a concurrent
            # UserRestoreView can't flip deleted_at back to NULL between
            # our get_object() pre-check and the delete. Re-assert the
            # guard at delete-time — if a restore committed since the
            # confirm-page rendered, we'd see deleted_at IS NULL and
            # must refuse rather than purge an active user.
            target = get_object_or_404(
                User.objects.select_for_update(),
                pk=pk,
                deleted_at__isnull=False,
            )

            # Capture identifiers before delete — target FK becomes NULL
            # via SET_NULL after .delete(), so the audit row's message keeps
            # the username for forensic continuity. Never the e-mail: audit
            # free text must not carry personal contact data (Datenschutz).
            username = target.username
            deleted_at = target.deleted_at
            target_pk = target.pk
            # Capture avatar storage + name BEFORE delete so we can
            # schedule cleanup via on_commit (target.avatar is no longer
            # addressable after target.delete()).
            avatar_storage = None
            avatar_name = None
            if target.avatar:
                avatar_storage = target.avatar.storage
                avatar_name = target.avatar.name

            # Audit + delete in one atomic block. If .delete() fails
            # partway through cascade/SET_NULL updates, the audit row is
            # rolled back too — no orphan "purged" entry for a still-
            # existing user.
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.USER_HARD_PURGED,
                actor=request.user,
                target_user=target,
                message=f"{username} (purged after soft-delete on {deleted_at:%Y-%m-%d})",
                ip_address=_client_ip(request),
            )
            target.delete()

            # Defer avatar-file delete until commit — storage cleanup
            # must not run if the transaction rolls back, otherwise we
            # could lose the file while the DB row still exists.
            if avatar_storage is not None and avatar_name:

                def _purge_avatar():
                    try:
                        avatar_storage.delete(avatar_name)
                    except Exception:
                        logger.exception(
                            "Avatar file delete failed for purged user %s",
                            target_pk,
                        )

                transaction.on_commit(_purge_avatar)

        messages.success(request, _("User permanently purged."))
        return HttpResponseRedirect(reverse("accounts:user_list") + "?show=deleted")


class UserDetailView(AreaPermissionMixin, DetailView):
    """Audience-aware detail page.

    Permission flows entirely through ``apps.accounts.visibility``:
      - Admin sees any user (incl. Applicants).
      - Self/Applicant sees own detail.
      - Member sees other Members (not Applicants), reduced fields when
        ``visibility.profile_hidden_from_members`` (hidden flag, or SSO
        client mode).
      - Everyone else gets 404 (no existence-leak).
    """

    area = "users"
    model = User
    template_name = "accounts/user_detail.html"
    context_object_name = "object"

    def get_area_verb(self):
        # Own page is the self-service profile area (Applicants included);
        # anyone else's page is the member directory.
        if self.kwargs["pk"] == self.request.user.pk:
            return "profile", "use"
        return "users", "view"

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        from .visibility import Audience, audience_for

        aud = audience_for(self.request.user, obj)
        if aud is None:
            raise Http404("User not found")

        # Soft-deleted users are admin-only. Non-admin audiences must not
        # be able to enumerate or view them via direct /accounts/users/<pk>/
        # URLs — the lifecycle filter on UserListView pins them to active,
        # and the detail page must enforce the same boundary.
        if obj.deleted_at is not None and aud != Audience.ADMIN:
            raise Http404("User not found")

        self._audience = aud
        return obj

    def get_context_data(self, **kwargs):
        from .visibility import Audience, directory_visible_fields, profile_hidden_from_members

        ctx = super().get_context_data(**kwargs)
        aud = self._audience
        ctx["audience"] = aud.value
        ctx["is_admin_view"] = aud == Audience.ADMIN
        ctx["is_self_view"] = aud in (Audience.SELF, Audience.APPLICANT)
        ctx["is_member_view"] = aud == Audience.MEMBER
        ctx["profile_hidden"] = ctx["is_member_view"] and profile_hidden_from_members(self.object)
        # An admin's own page resolves to ADMIN (not SELF): the template needs
        # this to offer "Edit profile" instead of identity edit / soft-delete.
        ctx["is_own_detail"] = self.request.user.pk == self.object.pk
        ctx["visible_fields"] = directory_visible_fields(self.request.user, self.object)
        # API tokens are strictly personal: only on your own page, also for admins
        # (whose own page resolves to the ADMIN audience, not SELF).
        # Applicants are excluded: api_tokens.use is Member.
        ctx["is_own_page"] = self.request.user.pk == self.object.pk and can(
            self.request.user, "api_tokens", "use"
        )
        if ctx["is_own_page"]:
            from apps.api.models import PersonalAccessToken

            ctx["api_tokens"] = PersonalAccessToken.objects.filter(user=self.object)

        if aud == Audience.ADMIN:
            ctx.update(self._admin_context_data())
        elif aud in (Audience.SELF, Audience.APPLICANT):
            ctx.update(self._self_context_data())

        # Assignment-Pills für Topology-Tab (alle Audiences, sofern Felder visible).
        # The Admin context already populates `existing_*_assignments` (used by
        # the management cards). For Self/Member the same list also feeds the
        # readonly-mode cards in the Topology tab — without it the cards
        # render their empty-state ("No assignments yet") even when
        # assignments exist. Reuse Admin's already-loaded list when present,
        # otherwise query once and share it with both consumers.
        if "region_assignments" in ctx["visible_fields"]:
            region_pills = ctx.get("existing_region_assignments")
            if region_pills is None:
                region_pills = list(self.object.region_assignments.select_related("region"))
                ctx["existing_region_assignments"] = region_pills
            ctx["region_assignment_pills"] = region_pills
        if "station_assignments" in ctx["visible_fields"]:
            station_pills = ctx.get("existing_station_assignments")
            if station_pills is None:
                station_pills = list(self.object.station_assignments.select_related("station"))
                ctx["existing_station_assignments"] = station_pills
            ctx["station_assignment_pills"] = station_pills

        # Audit-Tab nur für Self + Admin.
        if aud in (Audience.ADMIN, Audience.SELF, Audience.APPLICANT):
            ctx["user_audit_entries"] = self._build_user_audit(self.object)

        return ctx

    def _admin_context_data(self):
        """Admin sees the full management context — equivalent of the
        old UserUpdateView.get_context_data (which itself moves to a
        slim form-only context in a later task).
        """
        from django.contrib.auth.models import Group

        from apps.sso.views import _active_sessions_for, _build_grants_for_user
        from apps.stations.models import Region, Station

        ctx = {
            "app_grants_list": _build_grants_for_user(self.object),
            "user_sessions": _active_sessions_for(self.object),
            "membership_level_choices": User.MembershipLevel.choices,
            "membership_role_choices": [
                ("", _("None")),
                (User.MembershipLevel.STAFF.value, User.MembershipLevel.STAFF.label),
                (User.MembershipLevel.ADMIN.value, User.MembershipLevel.ADMIN.label),
            ],
            "membership_role_current": (
                self.object.membership_level
                if self.object.membership_level
                in (User.MembershipLevel.STAFF, User.MembershipLevel.ADMIN)
                else ""
            ),
        }
        member_ids = set(self.object.groups.values_list("pk", flat=True))
        ctx["tag_entries"] = [
            {"group": g, "is_member": g.pk in member_ids} for g in Group.objects.order_by("name")
        ]

        existing_ra = list(self.object.region_assignments.select_related("region"))
        ctx["existing_region_assignments"] = existing_ra
        assigned_region_ids = {ra.region_id for ra in existing_ra}
        ctx["available_regions"] = Region.objects.exclude(pk__in=assigned_region_ids).order_by(
            "name"
        )
        ctx["existing_station_assignments"] = list(
            self.object.station_assignments.select_related("station")
        )
        ctx["all_stations"] = Station.objects.order_by("name")
        return ctx

    def _self_context_data(self):
        """Self only needs own SSO sessions (so the template can show
        the Self-Sessions card with revoke-own).
        """
        from apps.sso.views import _active_sessions_for

        return {"user_sessions": _active_sessions_for(self.object)}

    def _build_user_audit(self, target_user):
        """Merge AccountAuditLog (target_user=...) + SsoAuditLog
        (target_user OR actor matches) into a (category, entry)
        list sorted by created_at desc, capped at the top 50.
        """
        from django.db.models import Q

        from apps.accounts.models import AccountAuditLog
        from apps.sso.models import SsoAuditLog

        MAX_PER_SOURCE = 500  # noqa: N806 — intentional UPPER_CASE inline constant

        account_qs = (
            AccountAuditLog.objects.filter(target_user=target_user)
            .select_related("actor", "region")
            .order_by("-created_at")[:MAX_PER_SOURCE]
        )
        sso_qs = (
            SsoAuditLog.objects.filter(Q(target_user=target_user) | Q(actor=target_user))
            .select_related("actor", "target_user", "application")
            .order_by("-created_at")[:MAX_PER_SOURCE]
        )
        merged = [("account", e) for e in account_qs] + [("sso", e) for e in sso_qs]
        merged.sort(key=lambda pair: pair[1].created_at, reverse=True)
        return merged[:50]
