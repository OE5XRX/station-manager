"""UserRestoreView — restore soft-deleted user.

Sub-Spec 2b §5.
"""

import time

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import AccountAuditLog, User


@pytest.fixture
def admin(db):
    return User.objects.create_user(
        username="OE5ADMIN",
        password="x",
        membership_level=User.MembershipLevel.ADMIN,
    )


@pytest.fixture
def deleted_member(db):
    u = User.objects.create_user(
        username="OE5DEAD",
        email="dead@example.org",
        password="x",
    )
    u.deleted_at = timezone.now()
    u.is_active = False
    u.save()
    return u


@pytest.mark.django_db
class TestRestore:
    def test_restore_sets_deleted_at_null_and_is_active_true(
        self,
        client,
        admin,
        deleted_member,
    ):
        client.force_login(admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        deleted_member.refresh_from_db()
        assert deleted_member.deleted_at is None
        assert deleted_member.deleted_by is None
        assert deleted_member.is_active is True

    def test_active_user_returns_404(self, client, admin):
        active = User.objects.create_user(username="OE5LIVE", password="x")
        client.force_login(admin)
        resp = client.post(reverse("accounts:user_restore", kwargs={"pk": active.pk}))
        assert resp.status_code == 404

    def test_restore_blocked_when_email_conflicts_with_active_user(
        self,
        client,
        admin,
        deleted_member,
    ):
        User.objects.create_user(
            username="OE5NEW",
            email="dead@example.org",
            password="x",
        )
        client.force_login(admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        deleted_member.refresh_from_db()
        assert deleted_member.deleted_at is not None  # still soft-deleted

    def test_restore_allowed_when_email_matches_active_user(
        self,
        client,
        settings,
        admin,
        deleted_member,
    ):
        settings.SSO_MODE = "client"
        User.objects.create_user(
            username="OE5NEW",
            email="dead@example.org",
            password="x",
        )
        client.force_login(admin)
        session = client.session  # client mode: users.manage needs a fresh second factor
        session["sso_mfa_at"] = time.time()
        session.save()
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        deleted_member.refresh_from_db()
        assert deleted_member.deleted_at is None  # e-mail is no longer unique

    def test_emits_user_restored_audit(self, client, admin, deleted_member):
        client.force_login(admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        audit = AccountAuditLog.objects.filter(
            event_type=AccountAuditLog.EventType.USER_RESTORED,
            target_user=deleted_member,
        ).first()
        assert audit is not None
        assert audit.actor == admin
        assert "OE5DEAD" in audit.message

    def test_restore_with_empty_email_not_blocked_by_other_empty_email_user(
        self,
        client,
        admin,
    ):
        """The email-conflict guard must skip empty-email targets.

        DB uniqueness explicitly excludes empty emails via ~Q(email="").
        Without the empty-string short-circuit, a deleted user with no
        email would be blocked from restoration whenever any active
        user also has a blank email (common for legacy rows).
        """
        # Active user with no email
        User.objects.create_user(username="OE5NOMAIL_ACTIVE", password="x")
        # Soft-deleted user, also no email
        deleted = User.objects.create_user(username="OE5NOMAIL_DEAD", password="x")
        deleted.deleted_at = timezone.now()
        deleted.is_active = False
        deleted.save()

        client.force_login(admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted.pk}))
        deleted.refresh_from_db()
        assert deleted.deleted_at is None  # restore succeeded
        assert deleted.is_active is True


@pytest.mark.django_db
class TestRestoreClientMode:
    def _login(self, client, admin):
        client.force_login(admin)
        session = client.session
        session["sso_mfa_at"] = time.time()
        session.save()

    def test_client_mode_restore_keeps_user_inactive(
        self, client, settings, admin, deleted_member
    ):
        from tests.oidc_helpers import client_mode

        client_mode(settings)
        self._login(client, admin)
        resp = client.post(
            reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}), follow=True
        )
        deleted_member.refresh_from_db()
        assert deleted_member.deleted_at is None
        assert deleted_member.is_active is False
        assert "club app" in " ".join(str(m) for m in resp.context["messages"])

    def test_client_mode_restore_reactivates_emergency_account(
        self, client, settings, admin, deleted_member
    ):
        from tests.oidc_helpers import client_mode

        client_mode(settings)
        settings.EMERGENCY_ADMIN_USERNAME = deleted_member.username
        self._login(client, admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        deleted_member.refresh_from_db()
        assert deleted_member.deleted_at is None
        assert deleted_member.is_active is True

    def test_emergency_restore_audits_and_alerts_board(
        self, client, settings, admin, deleted_member, mailoutbox
    ):
        from tests.oidc_helpers import client_mode

        client_mode(settings)
        settings.EMERGENCY_ADMIN_USERNAME = deleted_member.username
        settings.EMERGENCY_ALERT_EMAILS = ["vorstand-list@example.org"]
        self._login(client, admin)
        resp = client.post(
            reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}), follow=True
        )
        row = AccountAuditLog.objects.get(event_type=AccountAuditLog.EventType.USER_RESTORED)
        assert "emergency account" in row.message and "@" not in row.message
        assert len(mailoutbox) == 1
        assert mailoutbox[0].to == ["vorstand-list@example.org"]
        assert admin.username in mailoutbox[0].body
        assert deleted_member.username in mailoutbox[0].body
        assert "club app" not in " ".join(str(m) for m in resp.context["messages"])

    def test_emergency_restore_survives_mail_failure(
        self, client, settings, admin, deleted_member, monkeypatch
    ):
        from tests.oidc_helpers import client_mode

        def boom(*a, **k):
            raise OSError("smtp down")

        monkeypatch.setattr("apps.accounts.oidc.emergency.send_mail", boom)
        client_mode(settings)
        settings.EMERGENCY_ADMIN_USERNAME = deleted_member.username
        settings.EMERGENCY_ALERT_EMAILS = ["vorstand-list@example.org"]
        self._login(client, admin)
        resp = client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        assert resp.status_code == 302
        deleted_member.refresh_from_db()
        assert deleted_member.is_active is True

    def test_regular_restore_sends_no_alert(
        self, client, settings, admin, deleted_member, mailoutbox
    ):
        from tests.oidc_helpers import client_mode

        client_mode(settings)
        settings.EMERGENCY_ALERT_EMAILS = ["vorstand-list@example.org"]
        self._login(client, admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        assert mailoutbox == []

    def test_client_mode_next_login_reactivates(self, client, settings, admin, deleted_member):
        from apps.accounts.oidc.sync import apply_identity
        from tests.oidc_helpers import client_mode

        client_mode(settings)
        deleted_member.oidc_sub = "777"
        deleted_member.save()
        self._login(client, admin)
        client.post(reverse("accounts:user_restore", kwargs={"pk": deleted_member.pk}))
        apply_identity({"sub": "777", "groups": ["member"]}, state="active", source="login")
        deleted_member.refresh_from_db()
        assert deleted_member.is_active is True
