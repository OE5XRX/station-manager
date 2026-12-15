"""Membership-level set (promote/demote) view.

POST /accounts/users/<pk>/membership/  data: {"level": "<value>"}

Returns 200 on success (HTMX-friendly), 400 on validation error
(invalid level, self-promote/demote, demote-to-applicant blocked by
existing assignments), 403 on permission denied.

Emits AccountAuditLog MEMBERSHIP_PROMOTED / _DEMOTED with the actor
(request.user) — this is the reason promote/demote lives in a view
and not in a model signal: signals don't know who initiated the
change. Same level → no audit entry.
"""

from django.contrib.auth import get_user_model
from django.http import (
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from django.views import View

from apps.accounts.models import AccountAuditLog
from apps.accounts.oidc.mode import is_client_mode
from apps.accounts.oidc.sync import membership_level_for
from apps.accounts.permissions import AreaPermissionMixin

User = get_user_model()


def _get_client_ip(request):
    """Trusted client IP (``CLIENT_IP_HEADER``, see apps.accounts.client_ip)."""
    from apps.accounts.client_ip import client_ip

    return client_ip(request)


# Sequential ordering of membership levels. Index defines "up" (promote)
# vs "down" (demote). Sourced from the TextChoices order in
# apps/accounts/models.py so a single edit-point governs both.
MEMBERSHIP_ORDER = [
    User.MembershipLevel.APPLICANT,
    User.MembershipLevel.MEMBER,
    User.MembershipLevel.STAFF,
    User.MembershipLevel.ADMIN,
]


class MembershipSetView(AreaPermissionMixin, View):
    area = "users"
    verb = "manage"

    def post(self, request, pk):
        # 2b: soft-deleted users are off-limits to mutation endpoints.
        # The UI disables the membership card for them, but a hand-rolled
        # POST would otherwise bypass the lifecycle invariant.
        target = get_object_or_404(User, pk=pk, deleted_at__isnull=True)
        if target.pk == request.user.pk:
            return HttpResponseBadRequest(_("Cannot change your own membership level."))

        new_level = request.POST.get("level", "").strip()
        if is_client_mode():
            # Only the technical role is local; "" clears it and falls back to
            # the club membership (member/applicant).
            if new_level not in ("", User.MembershipLevel.STAFF, User.MembershipLevel.ADMIN):
                return HttpResponseBadRequest(_("Invalid level: %s") % new_level)
            if new_level == "":
                role_cleared = User(
                    membership_level=User.MembershipLevel.MEMBER,
                    is_club_member=target.is_club_member,
                )
                new_level = membership_level_for(role_cleared)
        valid_levels = {x.value for x in User.MembershipLevel}
        if new_level not in valid_levels:
            return HttpResponseBadRequest(_("Invalid level: %s") % new_level)

        old_level = target.membership_level
        if new_level == old_level:
            return JsonResponse({"success": True, "unchanged": True})

        # Demote-to-applicant block when assignments exist.
        # _ApplicantForbiddenMixin would otherwise let the demote
        # silently break the existing assignment invariant (only
        # newly-saved assignments check membership_level).
        if new_level == User.MembershipLevel.APPLICANT:
            n_station = target.station_assignments.count()
            n_region = target.region_assignments.count()
            if n_station or n_region:
                return HttpResponseBadRequest(
                    _(
                        "Cannot demote to Applicant: user has %(s)d "
                        "station + %(r)d region assignment(s). "
                        "Remove them first."
                    )
                    % {"s": n_station, "r": n_region}
                )

        target.membership_level = new_level
        target.save(update_fields=["membership_level"])

        new_index = MEMBERSHIP_ORDER.index(User.MembershipLevel(new_level))
        old_index = MEMBERSHIP_ORDER.index(User.MembershipLevel(old_level))
        is_promote = new_index > old_index
        event = (
            AccountAuditLog.EventType.MEMBERSHIP_PROMOTED
            if is_promote
            else AccountAuditLog.EventType.MEMBERSHIP_DEMOTED
        )
        AccountAuditLog.log(
            event_type=event,
            actor=request.user,
            target_user=target,
            message=f"{old_level} → {new_level}",
            ip_address=_get_client_ip(request),
        )

        return JsonResponse({"success": True})
