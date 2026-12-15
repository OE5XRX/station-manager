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


def test_insert_integrity_error_is_treated_as_duplicate_200(client, monkeypatch):
    def racing(**kw):
        # A concurrent request committed the same event between check and insert.
        raise IntegrityError("duplicate key")

    monkeypatch.setattr(ProvisioningEvent.objects, "create", racing)
    assert push(client, push_payload("1004")).status_code == 200
    assert not User.objects.filter(oidc_sub="1004").exists()


def test_replayed_event_provisions_only_once(client):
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


def test_unknown_sub_older_active_after_locked_is_stale(client):
    assert push(client, push_payload("2001", seq=5, state="locked")).status_code == 200
    assert push(client, push_payload("2001", seq=3, state="active")).status_code == 200
    assert not User.objects.filter(oidc_sub="2001").exists()
    assert ProvisioningEvent.objects.filter(sub="2001", outcome="stale").count() == 1
    # a newer active push still creates the account
    assert push(client, push_payload("2001", seq=6, state="active")).status_code == 200
    assert User.objects.get(oidc_sub="2001").oidc_seq == 6


def test_concurrent_create_never_lowers_seq(client, monkeypatch):
    import apps.accounts.oidc.sync as sync

    real = sync.find_user_by_sub
    calls = []

    def racing(s):
        calls.append(s)
        if len(calls) == 1:
            User.objects.create(username="other", oidc_sub=s, oidc_seq=10, first_name="Winner")
            return None
        return real(s)

    monkeypatch.setattr(sync, "find_user_by_sub", racing)
    assert push(client, push_payload("2002", seq=4, given_name="Loser")).status_code == 200
    user = User.objects.get(oidc_sub="2002")
    assert user.oidc_seq == 10
    assert user.first_name == "Winner"
    assert ProvisioningEvent.objects.get().outcome == "stale"


def test_overlong_fields_truncated_and_lock_still_applies(client):
    assert push(client, push_payload("2003", seq=1)).status_code == 200
    long = "x" * 500
    payload = push_payload(
        "2003",
        seq=2,
        state="locked",
        preferred_username=long,
        given_name=long,
        family_name=long,
        email=long + "@example.org",
        locale=["de"],
    )
    assert push(client, payload).status_code == 200
    user = User.objects.get(oidc_sub="2003")
    assert not user.is_active
    assert len(user.username) <= 150 and len(user.first_name) <= 150
    assert len(user.last_name) <= 150


def test_overlong_fields_create_active_user(client):
    long = "y" * 300
    payload = push_payload("2004", preferred_username=long, given_name=long, email=long)
    assert push(client, payload).status_code == 200
    user = User.objects.get(oidc_sub="2004")
    assert len(user.username) == 150 and len(user.first_name) == 150
    assert user.email == ""


@pytest.mark.parametrize("groups", ["member", [1, 2], {"a": 1}, None])
def test_bad_groups_400(client, groups):
    assert push(client, push_payload("2005", groups=groups)).status_code == 400


def test_non_string_names_do_not_500(client):
    payload = push_payload("2006", given_name=5, family_name=["x"], email=7)
    assert push(client, payload).status_code == 200
    assert User.objects.get(oidc_sub="2006").first_name == ""


def test_rejected_push_logs_warning_without_pii(client, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="apps.accounts.oidc.push"):
        push(client, push_payload(), secret="wrong")
    msgs = [r.getMessage() for r in caplog.records]
    assert any("401" in m for m in msgs)
    assert not any("example.org" in m for m in msgs)


def test_verify_push_skew_boundary():
    import hashlib
    import hmac

    from apps.accounts.oidc.push import verify_push

    body = json.dumps({"version": 1, "event_id": "e"}).encode()
    ts = 1_000_000

    def headers():
        sig = hmac.new(SECRET.encode(), str(ts).encode() + b"." + body, hashlib.sha256)
        return {
            "X-Verein-Timestamp": str(ts),
            "X-Verein-Event": "e",
            "X-Verein-Signature": f"sha256={sig.hexdigest()}",
        }

    assert verify_push(body, headers(), SECRET, now=ts + 300)[0] == 200
    assert verify_push(body, headers(), SECRET, now=ts - 300)[0] == 200
    assert verify_push(body, headers(), SECRET, now=ts + 301)[0] == 408
    assert verify_push(body, headers(), SECRET, now=ts - 301)[0] == 408


def test_oversize_body_413_without_content_length(rf, settings):
    from apps.accounts.oidc.push import ProvisioningPushView

    request = rf.post("/oidc/provisioning/", data=b"x" * 70000, content_type="application/json")
    request.META.pop("CONTENT_LENGTH", None)
    assert ProvisioningPushView.as_view()(request).status_code == 413


@pytest.mark.parametrize("seq", [0, -1])
def test_seq_below_one_400(client, seq, caplog):
    with caplog.at_level("WARNING"):
        assert push(client, push_payload(seq=seq)).status_code == 400
    assert not User.objects.filter(oidc_sub="1001").exists()
    assert not ProvisioningEvent.objects.exists()
