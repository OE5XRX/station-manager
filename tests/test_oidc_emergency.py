"""SSO client mode: the emergency admin (local password, audited, mailed)."""

import time
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.mfa import mark_emergency_mfa, mfa_fresh
from tests.oidc_helpers import client_mode

PASSWORD = "correct-horse-battery-staple-42"
URL = "/emergency-login/"


@pytest.fixture
def emergency(settings, db):
    client_mode(settings)
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    settings.EMERGENCY_ALERT_EMAILS = ["vorstand-list@example.org"]
    user = User.objects.create_user(username="notfall", password=PASSWORD)
    user.membership_level = User.MembershipLevel.ADMIN
    user.save()
    return user


def _login(client, username="notfall", password=PASSWORD):
    return client.post(URL, {"username": username, "password": password})


def test_emergency_login_success_audits_and_mails(client, emergency, mailoutbox):
    board = User.objects.create_user(username="oe0brd", password="x", email="chair@example.org")
    board.oidc_groups = ["vorstand"]
    board.save()
    other = User.objects.create_user(username="oe0oth", password="x", email="other@example.org")
    other.oidc_groups = ["members"]
    other.save()
    response = client.post(
        URL, {"username": "notfall", "password": PASSWORD}, REMOTE_ADDR="203.0.113.7"
    )
    assert response.status_code == 302
    assert client.session["sso_emergency"] is True
    assert mfa_fresh(client.session)
    row = AccountAuditLog.objects.get(event_type=AccountAuditLog.EventType.EMERGENCY_LOGIN)
    assert row.ip_address == "203.0.113.7"
    assert "203.0.113.7" not in row.message and "@" not in row.message
    recipients = {r for m in mailoutbox for r in m.to}
    assert recipients == {"vorstand-list@example.org", "chair@example.org"}
    assert all(m.subject == "Emergency login to station-manager" for m in mailoutbox)


def test_mail_subject_german_for_german_recipient(client, emergency, mailoutbox):
    board = User.objects.create_user(username="oe0brd", password="x", email="chair@example.org")
    board.oidc_groups = ["vorstand"]
    board.language = "de"
    board.save()
    _login(client)
    subjects = {tuple(m.to): m.subject for m in mailoutbox}
    assert subjects[("chair@example.org",)] == "Notfall-Login im station-manager"


def test_mail_failure_does_not_block_login(client, emergency, monkeypatch):
    def boom(*a, **k):
        raise OSError("smtp down")

    monkeypatch.setattr("apps.accounts.oidc.emergency.send_mail", boom)
    assert _login(client).status_code == 302
    assert "_auth_user_id" in client.session


def test_wrong_password_rejected(client, emergency):
    response = _login(client, password="nope")
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session
    assert not AccountAuditLog.objects.filter(
        event_type=AccountAuditLog.EventType.EMERGENCY_LOGIN
    ).exists()


def test_other_user_password_rejected_in_client_mode(client, emergency, admin_user):
    response = _login(client, username="admin", password="testpass123")
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


def test_sso_linked_namesake_rejected(client, emergency):
    emergency.oidc_sub = "42"
    emergency.save()
    assert _login(client).status_code == 200
    assert "_auth_user_id" not in client.session


def test_admin_login_only_emergency_in_client_mode(client, emergency, admin_user):
    response = client.post("/en/admin/login/", {"username": "admin", "password": "testpass123"})
    assert "_auth_user_id" not in client.session
    assert response.status_code == 302


def test_backend_refuses_normal_admin_password(emergency, admin_user, rf):
    from django.contrib.auth import authenticate

    request = rf.post("/x/")
    assert authenticate(request, username="admin", password="testpass123") is None


def test_admin_login_redirects_to_emergency_login(client, emergency):
    response = client.get("/en/admin/login/?next=/en/admin/")
    assert response.status_code == 302
    assert response["Location"] == "/emergency-login/?next=%2Fen%2Fadmin%2F"


def test_admin_login_redirect_drops_unsafe_next(client, emergency):
    response = client.get("/de/admin/login/?next=https://evil.example.com/")
    assert response["Location"] == "/emergency-login/"


def test_admin_login_untouched_in_provider_mode(client, settings, db):
    assert client.get("/en/admin/login/").status_code == 200


def test_direct_login_audits_and_mails_once(emergency, mailoutbox, rf):
    from importlib import import_module

    from django.conf import settings as dj
    from django.contrib.auth import authenticate, login

    request = rf.post("/x/", REMOTE_ADDR="203.0.113.9")
    request.session = import_module(dj.SESSION_ENGINE).SessionStore()
    user = authenticate(request, username="notfall", password=PASSWORD)
    login(request, user)
    rows = AccountAuditLog.objects.filter(event_type=AccountAuditLog.EventType.EMERGENCY_LOGIN)
    assert rows.count() == 1 and rows.get().ip_address == "203.0.113.9"
    assert len(mailoutbox) == 1
    assert request.session["sso_emergency"] is True
    assert mfa_fresh(request.session)


def test_view_login_audits_and_mails_exactly_once(client, emergency, mailoutbox):
    _login(client)
    assert (
        AccountAuditLog.objects.filter(
            event_type=AccountAuditLog.EventType.EMERGENCY_LOGIN
        ).count()
        == 1
    )
    assert len(mailoutbox) == 1


def test_recipient_lookup_failure_does_not_break_login(client, emergency, monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr("apps.accounts.oidc.emergency.alert_recipients", boom)
    assert _login(client).status_code == 302
    assert "_auth_user_id" in client.session


def test_normal_login_does_not_trigger_alert(client, settings, admin_user, mailoutbox):
    client_mode(settings)
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    client.force_login(admin_user)
    assert not mailoutbox


def test_provider_mode_password_login_unchanged(client, settings, admin_user):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    client.post("/en/admin/login/", {"username": "admin", "password": "testpass123"})
    assert client.session["_auth_user_id"] == str(admin_user.pk)


def test_emergency_view_404_in_provider_mode(client, settings, db):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    assert client.get(URL).status_code == 404


def test_emergency_view_404_without_configured_name(client, settings, db):
    client_mode(settings)
    settings.EMERGENCY_ADMIN_USERNAME = ""
    assert client.get(URL).status_code == 404


def test_emergency_view_reverse_has_no_locale_prefix():
    assert reverse("emergency_login") == URL


def test_axes_locks_after_five_wrong_passwords(client, emergency):
    for _ in range(5):
        _login(client, password="wrong")
    response = _login(client)  # correct password, but locked out
    assert "_auth_user_id" not in client.session
    assert response.status_code == 429


def test_emergency_session_passes_stepup(client, emergency):
    _login(client)
    assert client.get("/en/deployments/create/").status_code == 200
    assert client.get("/en/admin/").status_code == 200


def test_emergency_mfa_expires_after_12h(client, emergency):
    _login(client)
    session = client.session
    session["sso_mfa_at"] = time.time() - 13 * 3600
    session.save()
    response = client.post(
        "/en/deployments/create/", {}, HTTP_REFERER="http://testserver/en/deployments/"
    )
    assert response["Location"].startswith("/emergency-login/?next=")


def test_emergency_logout_is_local(client, emergency):
    _login(client)
    response = client.post("/en/accounts/logout/")
    assert response.status_code == 302
    assert response["Location"].endswith("?logged_out=1")


def _run(*args, stdin=None, monkeypatch=None):
    out = StringIO()
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", StringIO(stdin))
    call_command("emergency_admin", *args, stdout=out)
    return out.getvalue()


def test_command_creates_and_resets(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    _run(
        "--username", "notfall", "--password-stdin", stdin=PASSWORD + "\n", monkeypatch=monkeypatch
    )
    user = User.objects.get(username="notfall")
    assert user.membership_level == "admin" and user.oidc_sub is None
    assert user.check_password(PASSWORD)
    new = "another-long-password-0123456789"
    _run("--username", "notfall", "--password-stdin", stdin=new + "\n", monkeypatch=monkeypatch)
    user.refresh_from_db()
    assert user.check_password(new)


def test_command_interactive_prompts_twice(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda *a: next(answers))
    _run("--username", "notfall")
    assert User.objects.get(username="notfall").check_password(PASSWORD)


def test_command_refuses_other_username(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    with pytest.raises(CommandError):
        _run("--username", "other", "--password-stdin", stdin=PASSWORD, monkeypatch=monkeypatch)
    assert not User.objects.filter(username="other").exists()


def test_command_short_password_refused(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    with pytest.raises(CommandError):
        _run("--username", "notfall", "--password-stdin", stdin="short\n", monkeypatch=monkeypatch)


def test_command_refuses_sso_linked_account(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    User.objects.create_user(username="notfall", password="x", oidc_sub="7")
    with pytest.raises(CommandError):
        _run("--username", "notfall", "--password-stdin", stdin=PASSWORD, monkeypatch=monkeypatch)


def test_command_writes_audit_row_without_secret(settings, db, monkeypatch):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    _run(
        "--username", "notfall", "--password-stdin", stdin=PASSWORD + "\n", monkeypatch=monkeypatch
    )
    row = AccountAuditLog.objects.get(target_user__username="notfall")
    assert PASSWORD not in row.message and PASSWORD not in str(row.details)


def test_command_refuses_soft_deleted_namesake(settings, db, monkeypatch):
    from django.utils import timezone

    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    User.objects.create_user(username="notfall", password="x", deleted_at=timezone.now())
    with pytest.raises(CommandError, match="soft-deleted"):
        _run("--username", "notfall", "--password-stdin", stdin=PASSWORD, monkeypatch=monkeypatch)


def test_client_mode_drops_pre_cutover_password_sessions(client, settings, emergency, admin_user):
    settings.SSO_MODE = "provider"
    legacy = "apps.accounts.oidc.backends.EmergencyModelBackend"
    client.force_login(admin_user, backend=legacy)
    assert client.get("/en/stations/").status_code == 200
    emergency_client = type(client)()
    emergency_client.force_login(emergency, backend=legacy)

    settings.SSO_MODE = "client"
    response = client.get("/en/stations/")
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]
    assert emergency_client.get("/en/stations/").status_code == 200


def test_emergency_login_drops_short_anonymous_expiry(client, emergency):
    # The SSO init view gives anonymous sessions a 600 s expiry.
    session = client.session
    session.set_expiry(600)
    session.save()
    _login(client)
    assert client.session.get_expiry_age() > 600


def test_emergency_account_cannot_create_api_tokens(client, emergency):
    from apps.api.models import PersonalAccessToken

    client.post(URL, {"username": "notfall", "password": PASSWORD})
    session = client.session
    mark_emergency_mfa(session)
    session.save()
    response = client.post("/en/accounts/api-tokens/", {"name": "x"})
    assert response.status_code == 403
    assert not PersonalAccessToken.objects.filter(user=emergency).exists()


def test_api_tokens_unchanged_for_admin_in_provider_mode(client, admin_user):
    from apps.api.models import PersonalAccessToken

    client.force_login(admin_user)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200
    assert PersonalAccessToken.objects.filter(user=admin_user).exists()


def test_non_admin_path_never_evaluates_request_user(settings):
    from django.test import RequestFactory

    from config.middleware import SsoModeMiddleware as M

    class Boom:
        @property
        def is_authenticated(self):
            raise AssertionError("request.user touched")

    request = RequestFactory().get("/en/stations/")
    request.user = Boom()
    assert M._is_admin_login(request) is False


def test_emergency_reauth_round_trip(client, emergency, settings):
    settings.SSO_MFA_MAX_AGE = 12 * 3600
    assert _login(client).status_code == 302
    session = client.session
    session["sso_mfa_at"] = time.time() - 13 * 3600
    session.save()
    assert not mfa_fresh(client.session)

    guarded = client.get("/en/admin/")
    assert guarded.status_code == 302
    assert guarded["Location"].startswith(URL + "?next=")
    assert "admin" in guarded["Location"]

    assert client.get(guarded["Location"]).status_code == 200
    response = client.post(guarded["Location"], {"username": "notfall", "password": PASSWORD})
    assert response.status_code == 302
    assert response["Location"] == "/en/admin/"
    assert mfa_fresh(client.session)


def test_emergency_reauth_ignores_foreign_next(client, emergency):
    response = client.post(
        URL + "?next=https://evil.example/",
        {"username": "notfall", "password": PASSWORD, "next": "https://evil.example/"},
    )
    assert response.status_code == 302
    assert "evil.example" not in response["Location"]
