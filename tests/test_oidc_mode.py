"""SSO client-mode foundation: mode switch, user fields, session epoch, e-mail rules."""

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils.crypto import salted_hmac

from apps.accounts.checks import check_sso_client_config
from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.mode import is_client_mode

KEY_SALT = "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash"


def make_user(username="OE0TST", email="x@example.org", **kw):
    return User.objects.create_user(username=username, email=email, password="pw-Secret-123", **kw)


def test_default_mode_is_provider(settings):
    assert settings.SSO_MODE == "provider"
    assert is_client_mode() is False


def test_client_mode_runtime_switch(settings):
    settings.SSO_MODE = "client"
    assert is_client_mode() is True


def test_invalid_mode_raises(monkeypatch):
    import importlib

    from config.settings import base

    monkeypatch.setenv("SSO_MODE", "bogus")
    try:
        with pytest.raises(ImproperlyConfigured):
            importlib.reload(base)
    finally:
        monkeypatch.delenv("SSO_MODE")
        importlib.reload(base)


def test_settings_defaults(settings):
    assert settings.SSO_ISSUER == "https://sso.oe5xrx.org/sso"
    assert settings.OIDC_OP_AUTHORIZATION_ENDPOINT == f"{settings.SSO_ISSUER}/authorize/"
    assert settings.OIDC_OP_JWKS_ENDPOINT == f"{settings.SSO_ISSUER}/.well-known/jwks.json"
    assert settings.OIDC_RP_SCOPES == "openid profile email groups"
    assert settings.SSO_MFA_MAX_AGE == 12 * 3600
    assert isinstance(settings.EMERGENCY_ALERT_EMAILS, list)


@pytest.mark.django_db
def test_new_user_field_defaults():
    user = make_user()
    assert user.oidc_sub is None
    assert user.oidc_seq == 0
    assert user.is_club_member is False
    assert user.oidc_groups == []
    assert user.session_epoch == 0


@pytest.mark.django_db
def test_session_hash_unchanged_at_epoch_zero():
    user = make_user()
    expected = salted_hmac(KEY_SALT, user.password, algorithm="sha256").hexdigest()
    assert user.get_session_auth_hash() == expected


@pytest.mark.django_db
def test_session_hash_changes_with_epoch():
    user = make_user()
    base = user.get_session_auth_hash()
    user.session_epoch = 1
    expected = salted_hmac(KEY_SALT, f"{user.password}:1", algorithm="sha256").hexdigest()
    assert user.get_session_auth_hash() == expected != base


@pytest.mark.django_db
def test_epoch_bump_invalidates_session(client):
    user = make_user()
    client.force_login(user)
    assert client.get("/en/").status_code == 200
    User.objects.filter(pk=user.pk).update(session_epoch=F("session_epoch") + 1)
    assert client.get("/en/").status_code == 302


@pytest.mark.django_db
def test_duplicate_email_allowed():
    make_user(username="OE0TST", email="x@example.org")
    make_user(username="OE0TSU", email="X@example.org")


@pytest.mark.django_db
def test_oidc_sub_unique():
    make_user(username="OE0TST", email="a@example.org", oidc_sub="17")
    with pytest.raises(IntegrityError), transaction.atomic():
        make_user(username="OE0TSU", email="b@example.org", oidc_sub="17")


@pytest.mark.django_db
def test_null_oidc_sub_not_unique():
    make_user(username="OE0TST", email="a@example.org")
    make_user(username="OE0TSU", email="b@example.org")


def test_new_audit_event_types():
    for name in (
        "SSO_LOGIN",
        "SSO_PROVISIONED",
        "SSO_SYNCED",
        "SESSIONS_TERMINATED",
        "EMERGENCY_LOGIN",
    ):
        assert hasattr(AccountAuditLog.EventType, name)


def test_checks_silent_in_provider_mode(settings):
    settings.SSO_MODE = "provider"
    assert check_sso_client_config(None) == []


def test_client_mode_check_requires_secrets(settings):
    settings.SSO_MODE = "client"
    settings.OIDC_RP_CLIENT_ID = ""
    settings.OIDC_RP_CLIENT_SECRET = "s"
    settings.SSO_PROVISIONING_SECRET = ""
    settings.EMERGENCY_ADMIN_USERNAME = ""
    ids = {m.id for m in check_sso_client_config(None)}
    assert ids == {"accounts.E101", "accounts.E102", "accounts.W103"}


def test_client_mode_check_clean(settings):
    settings.SSO_MODE = "client"
    settings.OIDC_RP_CLIENT_ID = "id"
    settings.OIDC_RP_CLIENT_SECRET = "s"
    settings.SSO_PROVISIONING_SECRET = "p"
    settings.EMERGENCY_ADMIN_USERNAME = "OE0TST"
    assert check_sso_client_config(None) == []


@pytest.mark.django_db
def test_fallback_key_session_invalid_after_epoch_bump(settings):
    settings.SECRET_KEY_FALLBACKS = ["old-fallback-key"]
    user = make_user()
    old_hash = salted_hmac(KEY_SALT, user.password, secret="old-fallback-key", algorithm="sha256")
    assert old_hash.hexdigest() in set(user.get_session_auth_fallback_hash())
    user.session_epoch = 1
    assert old_hash.hexdigest() not in set(user.get_session_auth_fallback_hash())
