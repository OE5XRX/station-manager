"""Emergency admin: the one local password login for when the club app is down.

Every use is audited and mailed to the board (Vorstand).
"""

import logging

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.views import LoginView
from django.core.mail import send_mail
from django.http import Http404, HttpResponseRedirect
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.decorators import method_decorator

from apps.accounts.client_ip import client_ip
from apps.accounts.forms import LoginForm
from apps.accounts.language import group_by_language
from apps.accounts.oidc.mfa import mark_emergency_mfa
from apps.accounts.oidc.mode import is_client_mode
from apps.accounts.oidc.sync import is_emergency_account

logger = logging.getLogger(__name__)

BOARD_GROUP = "vorstand"


def alert_recipients():
    """``[(email, user_or_None)]``: configured addresses plus all active board members."""
    from apps.accounts.models import User

    seen = {}
    for email in settings.EMERGENCY_ALERT_EMAILS:
        seen.setdefault(email.lower(), (email, None))
    board = User.objects.filter(is_active=True, deleted_at__isnull=True).exclude(email="")
    for user in board:
        if BOARD_GROUP in (user.oidc_groups or []):
            seen[user.email.lower()] = (user.email, user)
    return list(seen.values())


def send_emergency_alert(user, ip):
    """Mail the board about an emergency login; failures are logged, never raised."""
    _send_safely("emergency_login", {"username": user.username, "ip": ip})


def send_emergency_restore_alert(user, actor):
    """Mail the board that an admin restored the emergency account; never raises."""
    _send_safely("emergency_restored", {"username": user.username, "actor": actor.username})


def _send_safely(template: str, ctx: dict) -> None:
    try:
        _send_alert(template, {**ctx, "when": timezone.now()})
    except Exception:
        logger.exception("emergency alert (%s) failed", template)


def _send_alert(template, ctx):
    recipients = alert_recipients()
    if not recipients:
        logger.warning("emergency alert: no recipients configured")
        return
    for language, group in group_by_language(recipients, key=lambda r: r[1]).items():
        try:
            with translation.override(language):
                subject = render_to_string(f"accounts/emails/{template}.subject.txt", ctx)
                body = render_to_string(f"accounts/emails/{template}.body.txt", ctx)
            send_mail(
                subject=subject.strip(),
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email for email, _user in group],
                fail_silently=False,
            )
        except Exception:
            logger.exception("emergency alert (%s): mail (%s) failed", template, language)


@method_decorator(login_not_required, name="dispatch")
class EmergencyLoginView(LoginView):
    permission_exempt = "emergency login"
    template_name = "accounts/emergency_login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = False

    def dispatch(self, request, *args, **kwargs):
        if not is_client_mode() or not settings.EMERGENCY_ADMIN_USERNAME:
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        user = form.get_user()
        # Defence in depth: authenticate() already refuses everyone else.
        if not is_emergency_account(user):
            form.add_error(None, form.error_messages["invalid_login"] % {"username": "user"})
            return self.form_invalid(form)
        # Audit, board mail and MFA marker happen in the ``user_logged_in``
        # receiver, so every password login of this account is covered.
        login(self.request, user)  # backend path was set by authenticate()
        return HttpResponseRedirect(self.get_success_url())


def on_user_logged_in(sender, request, user, **kwargs):
    """Every login of the emergency account: MFA marker, audit row, board mail."""
    if not is_client_mode() or not is_emergency_account(user):
        return
    from apps.accounts.models import AccountAuditLog

    if request is not None and getattr(request, "session", None) is not None:
        mark_emergency_mfa(request.session)
        # Drop the 600 s anonymous expiry the SSO init view may have left behind.
        request.session.set_expiry(None)
        request.session["sso_emergency"] = True
    ip = client_ip(request)
    try:
        AccountAuditLog.log(
            event_type=AccountAuditLog.EventType.EMERGENCY_LOGIN,
            actor=user,
            target_user=user,
            message="Emergency admin signed in",
            ip_address=ip,
        )
    except Exception:
        logger.exception("emergency login: audit row failed")
    send_emergency_alert(user, ip)
