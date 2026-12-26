# tests/test_api_write_users.py
"""Tests for the User write endpoint.

Authorization model (unified permissions; email changes go only through the
self-service verification flow):
  - Every write requires ``users.manage`` (Admin) → 403 with
    ``required == "users.manage"`` otherwise, before any lookup/validation.
  - email is read-only (cross-user set = account takeover) — ignored silently.
  - self-change of membership_level → 400 (admins); demote-to-applicant with
    assignments → 400.
  - soft-deleted users are off-limits → 404.
  - Promote/demote direction: MEMBERSHIP_ORDER index (APPLICANT<MEMBER<STAFF<ADMIN).
"""

import pytest
from django.urls import reverse

from apps.accounts.models import User
from tests.oidc_helpers import client_mode
from tests.test_api_read_fixtures import session

pytestmark = pytest.mark.django_db


def _user_with_level(username, level):
    return User.objects.create_user(username=username, password="x", membership_level=level)


# ---------------------------------------------------------------------------
# Auth / role gates
# ---------------------------------------------------------------------------


def test_anon_gets_401(api_topology, anon_client):
    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    assert anon_client.patch(url, {"bio": "x"}, format="json").status_code == 401


def test_applicant_gets_403(api_topology, bearer):
    t = api_topology
    url = reverse("api:user-detail", args=[t["applicant"].pk])
    assert session(t["applicant"]).patch(url, {"bio": "x"}, format="json").status_code == 403


def test_member_cannot_self_elevate(api_topology, bearer):
    """Non-internal user PATCHes own membership → 403; DB unchanged."""
    from apps.accounts.models import User

    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["station_user"]).patch(url, {"membership_level": "admin"}, format="json")
    assert r.status_code == 403
    t["station_user"].refresh_from_db()
    assert t["station_user"].membership_level == User.MembershipLevel.MEMBER


def test_member_cannot_patch_other_user(api_topology, bearer):
    """A Member lacks ``users.manage`` → 403 (area gate runs before the lookup)."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["admin"].pk])
    r = bearer(t["station_user"]).patch(url, {"bio": "hi"}, format="json")
    assert r.status_code == 403
    assert r.data["required"] == "users.manage"


# ---------------------------------------------------------------------------
# Write-method restrictions (no POST / no DELETE)
# ---------------------------------------------------------------------------


def test_user_create_405(api_topology, bearer):
    """POST to user-list → 405 (update-only, no create)."""
    t = api_topology
    url = reverse("api:user-list")
    r = bearer(t["admin"]).post(
        url, {"username": "new", "membership_level": "member"}, format="json"
    )
    assert r.status_code == 405


def test_user_delete_405(api_topology, bearer):
    """DELETE on user-detail → 405 (no destroy mixin)."""
    t = api_topology
    r = bearer(t["admin"]).delete(reverse("api:user-detail", args=[t["station_user"].pk]))
    assert r.status_code == 405


# ---------------------------------------------------------------------------
# Privileged flags silently ignored
# ---------------------------------------------------------------------------


def test_privileged_flags_not_writable(api_topology, bearer):
    """is_superuser / is_staff absent from serializer → ignored; stay False."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    bearer(t["admin"]).patch(url, {"is_superuser": True, "is_staff": True}, format="json")
    t["station_user"].refresh_from_db()
    assert t["station_user"].is_superuser is False
    assert t["station_user"].is_staff is False


# ---------------------------------------------------------------------------
# Successful updates (profile fields)
# ---------------------------------------------------------------------------


def test_staff_cannot_update_profile_field(api_topology, bearer):
    """Staff lacks ``users.manage`` → 403; DB unchanged."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["staff"]).patch(url, {"bio": "New bio"}, format="json")
    assert r.status_code == 403
    assert r.data["required"] == "users.manage"
    t["station_user"].refresh_from_db()
    assert t["station_user"].bio == ""


def test_admin_updates_profile_field(api_topology, bearer):
    """Admin can update profile fields on another user."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"qth_name": "Vienna"}, format="json")
    assert r.status_code == 200
    t["station_user"].refresh_from_db()
    assert t["station_user"].qth_name == "Vienna"


# ---------------------------------------------------------------------------
# Membership changes + audit
# ---------------------------------------------------------------------------


def test_admin_sets_membership_and_audits(api_topology, bearer):
    """Admin PATCHes another user's membership_level → 200; DB updated;
    MEMBERSHIP_PROMOTED AccountAuditLog row with target_user + 'via API token'.

    Membership changes require ``users.manage`` (Admin).
    """
    from apps.accounts.models import AccountAuditLog, User

    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "staff"}, format="json")
    assert r.status_code == 200
    t["station_user"].refresh_from_db()
    assert t["station_user"].membership_level == User.MembershipLevel.STAFF
    log = AccountAuditLog.objects.filter(
        target_user=t["station_user"],
        event_type=AccountAuditLog.EventType.MEMBERSHIP_PROMOTED,
    )
    assert log.exists()
    assert "via API token" in log.first().message


def test_staff_cannot_change_others_membership(api_topology, bearer):
    """A STAFF actor lacks ``users.manage`` → 403; DB unchanged."""
    from apps.accounts.models import User

    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["staff"]).patch(url, {"membership_level": "staff"}, format="json")
    assert r.status_code == 403
    t["station_user"].refresh_from_db()
    assert t["station_user"].membership_level == User.MembershipLevel.MEMBER


def test_demotion_audits_membership_demoted(api_topology, bearer):
    """Demoting a user's membership_level creates a MEMBERSHIP_DEMOTED audit row."""
    from apps.accounts.models import AccountAuditLog, User

    t = api_topology
    # Promote first
    t["station_user"].membership_level = User.MembershipLevel.STAFF
    t["station_user"].save(update_fields=["membership_level"])

    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "member"}, format="json")
    assert r.status_code == 200
    t["station_user"].refresh_from_db()
    assert t["station_user"].membership_level == User.MembershipLevel.MEMBER
    assert AccountAuditLog.objects.filter(
        target_user=t["station_user"],
        event_type=AccountAuditLog.EventType.MEMBERSHIP_DEMOTED,
    ).exists()


def test_unchanged_membership_audits_user_updated(api_topology, bearer):
    """Updating a non-membership field creates USER_UPDATED (not promoted/demoted)."""
    from apps.accounts.models import AccountAuditLog

    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"bio": "just a bio"}, format="json")
    assert r.status_code == 200
    assert AccountAuditLog.objects.filter(
        target_user=t["station_user"],
        event_type=AccountAuditLog.EventType.USER_UPDATED,
    ).exists()


# ---------------------------------------------------------------------------
# UI-mirrored self-change guard
# ---------------------------------------------------------------------------


def test_staff_cannot_change_own_membership(api_topology, bearer):
    """Staff cannot change their own membership_level → 403.

    The ``users.manage`` area gate fires before the self-change guard (which
    still applies to admins — see test_admin_cannot_change_own_membership).
    """
    t = api_topology
    url = reverse("api:user-detail", args=[t["staff"].pk])
    r = bearer(t["staff"]).patch(url, {"membership_level": "admin"}, format="json")
    assert r.status_code == 403


def test_admin_cannot_change_own_membership(api_topology, bearer):
    """Admin cannot change their own membership_level → 400.
    Mirrors MembershipSetView self-change guard.
    """
    t = api_topology
    url = reverse("api:user-detail", args=[t["admin"].pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "member"}, format="json")
    assert r.status_code == 400


def test_staff_cannot_edit_own_profile_via_admin_api(api_topology, bearer):
    """This is the ADMIN-management endpoint (``users.manage``), not the
    self-service profile flow → 403 for staff, even on themselves. Self
    profile editing lives in the dedicated ProfileForm UI flow, not here.
    """
    t = api_topology
    url = reverse("api:user-detail", args=[t["staff"].pk])
    r = bearer(t["staff"]).patch(url, {"bio": "my own bio"}, format="json")
    assert r.status_code == 403


def test_admin_can_edit_own_profile_fields(api_topology, bearer):
    """An admin (``users.manage``) may edit their own non-membership profile
    fields. The self-change guard only blocks membership_level changes.
    """
    t = api_topology
    url = reverse("api:user-detail", args=[t["admin"].pk])
    r = bearer(t["admin"]).patch(url, {"bio": "admin own bio"}, format="json")
    assert r.status_code == 200
    t["admin"].refresh_from_db()
    assert t["admin"].bio == "admin own bio"


# ---------------------------------------------------------------------------
# UI-mirrored demote-to-applicant guard
# ---------------------------------------------------------------------------


def test_demote_to_applicant_blocked_when_assignments_exist(api_topology, bearer):
    """Cannot demote to applicant when the user has assignments.
    Mirrors MembershipSetView's assignment-check guard → 400.
    """
    t = api_topology
    # station_user already has a StationAssignment in api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "applicant"}, format="json")
    assert r.status_code == 400


def test_demote_to_applicant_allowed_when_no_assignments(api_topology, bearer):
    """Demote to applicant succeeds when the user has no assignments."""
    from apps.accounts.models import User

    t = api_topology
    # region_mgr has a RegionAssignment — use admin who has none
    # Create a fresh user with no assignments
    fresh = _user_with_level("fresh_member", User.MembershipLevel.MEMBER)

    url = reverse("api:user-detail", args=[fresh.pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "applicant"}, format="json")
    assert r.status_code == 200
    fresh.refresh_from_db()
    assert fresh.membership_level == User.MembershipLevel.APPLICANT


# ---------------------------------------------------------------------------
# Membership change takes effect on the permission registry
# ---------------------------------------------------------------------------


def test_membership_change_grants_new_level_rights(api_topology, bearer):
    """After promoting to staff the target gets the Staff rights of the
    registry (``can`` reads the level straight from the row — no role cache).
    """
    from apps.accounts.permissions import can

    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"membership_level": "staff"}, format="json")
    assert r.status_code == 200
    target = User.objects.get(pk=t["station_user"].pk)
    assert can(target, "stations", "manage") is True
    assert can(target, "users", "manage") is False


# ---------------------------------------------------------------------------
# CRITICAL 1 — email is read-only (account-takeover prevention)
# ---------------------------------------------------------------------------


def test_email_not_writable(api_topology, bearer):
    """Setting another user's email is an account-takeover vector; email is
    read-only → the attempted value is ignored, DB email unchanged.
    """
    t = api_topology
    original = t["station_user"].email
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"email": "x@evil.com"}, format="json")
    assert r.status_code == 200
    t["station_user"].refresh_from_db()
    assert t["station_user"].email == original
    assert t["station_user"].email != "x@evil.com"


# ---------------------------------------------------------------------------
# IMPORTANT 3 — soft-deleted users off-limits
# ---------------------------------------------------------------------------


def test_patch_soft_deleted_user_404(api_topology, bearer):
    """A soft-deleted user is outside the directory queryset → PATCH → 404."""
    from django.utils import timezone

    t = api_topology
    t["station_user"].deleted_at = timezone.now()
    t["station_user"].save(update_fields=["deleted_at"])

    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"bio": "ghost"}, format="json")
    assert r.status_code == 404


def test_admin_can_patch_deactivated_user(api_topology, bearer):
    """Deactivated (not deleted) users stay in the admin's directory → 200."""
    t = api_topology
    t["station_user"].is_active = False
    t["station_user"].save(update_fields=["is_active"])
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["admin"]).patch(url, {"bio": "dormant"}, format="json")
    assert r.status_code == 200
    t["station_user"].refresh_from_db()
    assert t["station_user"].bio == "dormant"


# ---------------------------------------------------------------------------
# Target level does not matter — only the actor's users.manage
# ---------------------------------------------------------------------------


def test_staff_cannot_edit_another_staff(api_topology, bearer):
    """A staff actor lacks ``users.manage`` → 403 on any target."""
    t = api_topology
    peer = _user_with_level("api_staff2", User.MembershipLevel.STAFF)
    url = reverse("api:user-detail", args=[peer.pk])
    r = bearer(t["staff"]).patch(url, {"bio": "nope"}, format="json")
    assert r.status_code == 403
    peer.refresh_from_db()
    assert peer.bio == ""


def test_staff_cannot_edit_a_member(api_topology, bearer):
    """Old rule let staff edit non-internal targets; now ``users.manage`` → 403."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["station_user"].pk])
    r = bearer(t["staff"]).patch(url, {"bio": "ok member"}, format="json")
    assert r.status_code == 403
    t["station_user"].refresh_from_db()
    assert t["station_user"].bio == ""


def test_admin_can_edit_a_staff(api_topology, bearer):
    """An admin (``users.manage``) MAY edit a staff target's profile → 200."""
    t = api_topology
    url = reverse("api:user-detail", args=[t["staff"].pk])
    r = bearer(t["admin"]).patch(url, {"bio": "admin edits staff"}, format="json")
    assert r.status_code == 200
    t["staff"].refresh_from_db()
    assert t["staff"].bio == "admin edits staff"


# ---------------------------------------------------------------------------
# SSO client mode — club-owned fields are read-only, only the role is local
# ---------------------------------------------------------------------------


@pytest.fixture
def client_mode_patch(api_topology, bearer, settings):
    """PATCH a user as admin in SSO client mode (token created with fresh MFA)."""
    from apps.api.models import PersonalAccessToken

    client = bearer(api_topology["admin"])
    client_mode(settings)
    PersonalAccessToken.objects.filter(user=api_topology["admin"]).update(mfa_verified=True)

    def patch(user, **data):
        return client.patch(reverse("api:user-detail", args=[user.pk]), data, format="json")

    patch.api = client
    return patch


def _set_member(user, *, level, club):
    user.membership_level = level
    user.is_club_member = club
    user.save(update_fields=["membership_level", "is_club_member"])


def test_client_mode_club_owned_fields_read_only(api_topology, client_mode_patch):
    """The provisioning push would overwrite these → ignored, DB unchanged."""
    user = api_topology["station_user"]
    User.objects.filter(pk=user.pk).update(first_name="Old", last_name="Name", language="de")
    r = client_mode_patch(user, first_name="New", last_name="New", language="en")
    assert r.status_code == 200
    user.refresh_from_db()
    assert (user.first_name, user.last_name, user.language) == ("Old", "Name", "de")
    assert r.data["first_name"] == "Old"  # still echoed back


def test_provider_mode_identity_fields_stay_writable(api_topology, bearer):
    user = api_topology["station_user"]
    url = reverse("api:user-detail", args=[user.pk])
    r = bearer(api_topology["admin"]).patch(
        url, {"first_name": "New", "last_name": "Name", "language": "en"}, format="json"
    )
    assert r.status_code == 200
    user.refresh_from_db()
    assert (user.first_name, user.last_name, user.language) == ("New", "Name", "en")


def test_client_mode_notify_channel_stays_writable(api_topology, client_mode_patch):
    user = api_topology["station_user"]
    assert client_mode_patch(user, notify_channel="push").status_code == 200
    user.refresh_from_db()
    assert user.notify_channel == "push"


@pytest.mark.parametrize("level", ["staff", "admin"])
@pytest.mark.parametrize("club", [True, False])
def test_client_mode_technical_role_can_be_set(api_topology, client_mode_patch, level, club):
    user = api_topology["station_user"]
    _set_member(user, level="member" if club else "applicant", club=club)
    assert client_mode_patch(user, membership_level=level).status_code == 200
    user.refresh_from_db()
    assert user.membership_level == level


@pytest.mark.parametrize(
    ("club", "level", "status"),
    [
        (True, "member", 200),
        (True, "applicant", 400),
        (False, "applicant", 200),
        (False, "member", 400),
    ],
)
def test_client_mode_clearing_role_must_match_club_membership(
    api_topology, client_mode_patch, club, level, status
):
    user = _user_with_level("role_holder", User.MembershipLevel.STAFF)
    _set_member(user, level="staff", club=club)
    r = client_mode_patch(user, membership_level=level)
    assert r.status_code == status
    user.refresh_from_db()
    assert user.membership_level == (level if status == 200 else "staff")


def test_client_mode_applicant_cannot_be_made_member(api_topology, client_mode_patch):
    user = _user_with_level("not_in_club", User.MembershipLevel.APPLICANT)
    r = client_mode_patch(user, membership_level="member")
    assert r.status_code == 400
    assert "membership_level" in r.data
    user.refresh_from_db()
    assert user.membership_level == User.MembershipLevel.APPLICANT


def test_client_mode_ignored_fields_are_not_audited(api_topology, client_mode_patch):
    from apps.accounts.models import AccountAuditLog

    user = api_topology["station_user"]
    assert client_mode_patch(user, first_name="New").status_code == 200
    assert not AccountAuditLog.objects.filter(
        target_user=user, event_type=AccountAuditLog.EventType.USER_UPDATED
    ).exists()


def test_client_mode_clearing_role_blocked_by_assignments(api_topology, client_mode_patch):
    user = api_topology["station_user"]  # holds a StationAssignment
    _set_member(user, level="staff", club=False)
    r = client_mode_patch(user, membership_level="applicant")
    assert r.status_code == 400
    assert "assignment" in str(r.data["membership_level"])
    user.refresh_from_db()
    assert user.membership_level == "staff"


def test_client_mode_own_membership_level_blocked(api_topology, client_mode_patch):
    admin = api_topology["admin"]
    r = client_mode_patch(admin, membership_level="staff")
    assert r.status_code == 400
    admin.refresh_from_db()
    assert admin.membership_level == "admin"


def test_client_mode_put_round_trip(api_topology, client_mode_patch):
    """GET → change notify_channel → PUT works; club-owned values stay as stored."""
    user = api_topology["station_user"]
    User.objects.filter(pk=user.pk).update(first_name="Old", last_name="Name")
    url = reverse("api:user-detail", args=[user.pk])
    body = dict(client_mode_patch.api.get(url).data)
    body.update(notify_channel="both", first_name="New")
    r = client_mode_patch.api.put(url, body, format="json")
    assert r.status_code == 200, r.data
    user.refresh_from_db()
    assert (user.first_name, user.last_name, user.notify_channel) == ("Old", "Name", "both")
