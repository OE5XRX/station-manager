"""Privacy-policy footer link, and no acknowledgement gate any more.

The club app records who has seen the privacy policy. This app only links it;
a leftover ``PRIVACY_POLICY_VERSION`` in the deployment env has no effect.
"""

import importlib

import pytest
from django.urls import NoReverseMatch, reverse

from apps.accounts.models import AccountAuditLog
from config.settings import base

POLICY_HREF = 'href="https://oe5xrx.org/docs/datenschutz.html"'


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["accounts:login", "accounts:password_reset_request"])
def test_footer_on_anonymous_pages(client, name):
    r = client.get(reverse(name))
    assert r.status_code == 200
    assert POLICY_HREF in r.text
    assert "Privacy" in r.text


@pytest.mark.django_db
def test_user_without_acknowledgement_is_not_gated(client, member_user):
    assert member_user.privacy_ack_version == 0
    client.force_login(member_user)
    r = client.get(reverse("dashboard:index"))
    assert r.status_code == 200
    assert POLICY_HREF in r.text


@pytest.mark.django_db
def test_footer_hidden_without_url(client, settings):
    settings.PRIVACY_POLICY_URL = ""
    r = client.get(reverse("accounts:login"))
    assert r.status_code == 200
    assert "site-footer" not in r.text


@pytest.mark.django_db
def test_ack_page_is_gone(client, member_user):
    with pytest.raises(NoReverseMatch):
        reverse("accounts:privacy_ack")
    client.force_login(member_user)
    assert client.get("/en/accounts/privacy/ack/").status_code == 404


def test_leftover_version_env_is_ignored(monkeypatch):
    """Production still sets PRIVACY_POLICY_VERSION; settings must load without it mattering."""
    monkeypatch.setenv("PRIVACY_POLICY_VERSION", "6")
    importlib.reload(base)
    assert not hasattr(base, "PRIVACY_POLICY_VERSION")
    assert not any("PrivacyAck" in name for name in base.MIDDLEWARE)


def test_context_processor_registered(settings):
    procs = settings.TEMPLATES[0]["OPTIONS"]["context_processors"]
    assert "apps.accounts.context_processors.privacy" in procs


def test_acknowledged_event_type_kept_for_old_audit_rows():
    assert AccountAuditLog.EventType.PRIVACY_ACKNOWLEDGED == "privacy_acknowledged"


def test_privacy_and_retention_defaults(settings):
    assert settings.RETENTION_AUDIT_DAYS == 365
    assert settings.RETENTION_IP_DAYS == 90
    assert settings.RETENTION_BATCH_SIZE == 1000
    assert settings.RETENTION_ENFORCE is False
    assert settings.PRIVACY_POLICY_URL == "https://oe5xrx.org/docs/datenschutz.html"
