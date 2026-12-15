"""Provisioning push receiver (contract §2)."""

import json
import time
import uuid

import pytest
from django.db import IntegrityError

from apps.accounts.models import AccountAuditLog, ProvisioningEvent, User
from tests.oidc_helpers import PUSH_URL, client_mode, push_payload, signed_push

SECRET = "push-secret"
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _client_mode(settings):
    client_mode(settings)
    settings.SSO_PROVISIONING_SECRET = SECRET


def push(client, payload, **kw):
    return signed_push(client, payload, secret=kw.pop("secret", SECRET), **kw)


def test_valid_push_creates_user_200(client):
    resp = push(client, push_payload("1001", seq=5))
    assert resp.status_code == 200
    user = User.objects.get(oidc_sub="1001")
    assert user.is_active and user.oidc_seq == 5
    assert user.first_name == "Tëst"
    assert ProvisioningEvent.objects.get().outcome == "applied"


def test_bad_signature_401(client):
    assert push(client, push_payload(), secret="wrong").status_code == 401
    assert not User.objects.filter(oidc_sub="1001").exists()


def test_skew_over_300s_408(client):
    assert push(client, push_payload(), timestamp=int(time.time()) - 301).status_code == 408
    assert push(client, push_payload(), timestamp=int(time.time()) + 301).status_code == 408


def test_skew_300s_ok(client):
    assert push(client, push_payload(), timestamp=int(time.time()) - 290).status_code == 200


def test_event_header_mismatch_400(client):
    assert push(client, push_payload(), event=str(uuid.uuid4())).status_code == 400


def test_version_2_400(client):
    payload = push_payload()
    payload["version"] = 2
    assert push(client, payload).status_code == 400


def test_signature_over_received_bytes(client):
    payload = push_payload("1002")
    body = json.dumps(payload, indent=2, ensure_ascii=True).encode()
    assert push(client, payload, raw_body=body).status_code == 200
    assert User.objects.get(oidc_sub="1002").first_name == "Tëst"


def test_malformed_timestamp_400_after_valid_signature(client):
    assert push(client, push_payload(), timestamp="abc").status_code == 400


@pytest.mark.parametrize("raw", [b"not json", b"[1]", b'"x"', b"null"])
def test_garbage_body_400(client, raw):
    assert push(client, {}, raw_body=raw, event="x").status_code == 400


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("seq"),
        lambda p: p.__setitem__("seq", "5"),
        lambda p: p.__setitem__("seq", True),
        lambda p: p.__setitem__("user", "x"),
        lambda p: p["user"].pop("sub"),
        lambda p: p["user"].__setitem__("sub", 5),
        lambda p: p["user"].__setitem__("state", "weird"),
        lambda p: p.__setitem__("event_id", "not-a-uuid"),
    ],
)
def test_invalid_fields_400(client, mutate):
    payload = push_payload()
    mutate(payload)
    assert push(client, payload).status_code == 400
    assert not User.objects.filter(oidc_sub="1001").exists()


def test_duplicate_event_id_200_no_change(client):
    payload = push_payload("1003")
    assert push(client, payload).status_code == 200
    User.objects.filter(oidc_sub="1003").update(first_name="Local")
    assert push(client, payload).status_code == 200
    assert User.objects.get(oidc_sub="1003").first_name == "Local"
    assert ProvisioningEvent.objects.count() == 1


def test_duplicate_event_id_race_is_200(client, monkeypatch):
    def racing(**kw):
        # A concurrent request committed the same event between check and insert.
        raise IntegrityError("duplicate key")

    monkeypatch.setattr(ProvisioningEvent.objects, "create", racing)
    assert push(client, push_payload("1004")).status_code == 200
    assert not User.objects.filter(oidc_sub="1004").exists()


def test_race_with_real_apply_single_provisioned_audit(client):
    payload = push_payload("1005")
    assert push(client, payload).status_code == 200
    assert push(client, payload).status_code == 200
    assert (
        AccountAuditLog.objects.filter(
            event_type=AccountAuditLog.EventType.SSO_PROVISIONED
        ).count()
        == 1
    )


def test_stale_seq_ignored(client):
    assert push(client, push_payload("1006", seq=10, given_name="New")).status_code == 200
    resp = push(client, push_payload("1006", seq=10, given_name="Old"))
    assert resp.status_code == 200
    resp = push(client, push_payload("1006", seq=9, given_name="Older"))
    assert resp.status_code == 200
    assert User.objects.get(oidc_sub="1006").first_name == "New"
    assert ProvisioningEvent.objects.filter(outcome="stale").count() == 2
    assert push(client, push_payload("1006", seq=12, given_name="Newer")).status_code == 200
    user = User.objects.get(oidc_sub="1006")
    assert user.first_name == "Newer" and user.oidc_seq == 12


def test_lock_state_deactivates_and_kills_sessions(client):
    assert push(client, push_payload("1007", seq=1)).status_code == 200
    user = User.objects.get(oidc_sub="1007")
    epoch = user.session_epoch
    resp = push(client, push_payload("1007", seq=2, state="locked", action="lock"))
    assert resp.status_code == 200
    user.refresh_from_db()
    assert not user.is_active
    assert user.session_epoch > epoch
    assert user.oidc_seq == 2


def test_state_wins_over_action(client):
    payload = push_payload("1008", action="lock", state="active")
    assert push(client, payload).status_code == 200
    assert User.objects.get(oidc_sub="1008").is_active


@pytest.mark.parametrize("state", ["locked", "inactive"])
def test_unknown_inactive_sub_200_nothing_created(client, state):
    assert push(client, push_payload("1009", state=state)).status_code == 200
    assert not User.objects.filter(oidc_sub="1009").exists()
    assert ProvisioningEvent.objects.get().outcome == "ignored"


def test_old_events_are_purged(client):
    from datetime import timedelta

    from django.utils import timezone

    old = ProvisioningEvent.objects.create(
        event_id=uuid.uuid4(), sub="1", seq=1, action="update", outcome="applied"
    )
    ProvisioningEvent.objects.filter(pk=old.pk).update(
        received_at=timezone.now() - timedelta(days=8)
    )
    fresh = ProvisioningEvent.objects.create(
        event_id=uuid.uuid4(), sub="1", seq=1, action="update", outcome="applied"
    )
    assert push(client, push_payload("1010")).status_code == 200
    assert not ProvisioningEvent.objects.filter(pk=old.pk).exists()
    assert ProvisioningEvent.objects.filter(pk=fresh.pk).exists()


def test_unexpected_error_is_500_and_event_not_stored(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr("apps.accounts.oidc.push.apply_identity", boom)
    client.raise_request_exception = False
    resp = push(client, push_payload("1011"))
    assert resp.status_code == 500
    assert ProvisioningEvent.objects.count() == 0


def test_oversize_body_413(client):
    payload = push_payload(groups=["x" * 70000])
    assert push(client, payload).status_code == 413


def test_provider_mode_404(client, settings):
    settings.SSO_MODE = "provider"
    assert push(client, push_payload()).status_code == 404


def test_missing_secret_503(client, settings):
    settings.SSO_PROVISIONING_SECRET = ""
    assert push(client, push_payload()).status_code == 503


def test_get_405(client):
    assert client.get(PUSH_URL).status_code == 405
