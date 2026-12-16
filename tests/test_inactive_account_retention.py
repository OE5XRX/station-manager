"""Storage limitation for deactivated accounts (plan 2026-12-16 "Speicherbegrenzung").

Lifecycle: ``User.save()`` starts the clock (``deactivated_at``), drops push
subscriptions and resets ``notify_channel``; reactivation clears the markers.
Retention step ``inactive_accounts_purged`` clears the personal data after
``RETENTION_INACTIVE_ACCOUNT_DAYS``; an SSO push never refills a purged account
unless it reactivates it.
"""

import time
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone
from faker import Faker

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.sync import apply_identity
from apps.accounts.purge import PROFILE_FIELDS, clear_personal_data
from apps.audit import retention
from apps.audit.retention import RetentionConfig, run_retention
from apps.webpush.models import PushSubscription

fake = Faker("de_AT")
fake.seed_instance(245)  # reproducible data (module-level, not the pytest fixture)
NOW = timezone.now()
pytestmark = pytest.mark.django_db


def _cfg(enforce=True, now=NOW, batch_size=1000, inactive_days=365):
    return RetentionConfig(
        now=now,
        audit_days=365,
        ip_days=90,
        enforce=enforce,
        batch_size=batch_size,
        inactive_account_days=inactive_days,
    )


def _person(**over):
    """A user with a realistic, fully filled profile."""
    data = {
        "username": fake.unique.bothify("OE#???").upper(),
        "first_name": fake.first_name(),
        "last_name": fake.last_name(),
        "email": fake.unique.email(),
        "bio": fake.sentence(),
        "qth_name": fake.city(),
        "qrz_url": f"https://www.qrz.com/db/{fake.unique.bothify('OE#???')}",
        "address": fake.address(),
        "phone": fake.phone_number()[:32],
        "latitude": Decimal(str(fake.latitude())).quantize(Decimal("0.000001")),
        "longitude": Decimal(str(fake.longitude())).quantize(Decimal("0.000001")),
        "locator": "JN78DH",
        "oidc_groups": ["member", "vorstand"],
    }
    data.update(over)
    return User.objects.create(**data)


def _subscribe(user, n=2):
    return [
        PushSubscription.objects.create(
            user=user,
            endpoint=f"https://push.example.org/{fake.uuid4()}",
            p256dh=fake.sha256(),
            auth=fake.md5(),
            label=fake.user_agent()[:120],
        )
        for _ in range(n)
    ]


def _personal_values(user):
    return [
        v
        for v in (
            user.username,
            user.first_name,
            user.last_name,
            user.email,
            user.bio,
            user.qth_name,
            user.address,
            user.phone,
        )
        if v
    ]


def _deactivated(days_ago, **over):
    user = _person(notify_channel=User.NotifyChannel.BOTH, **over)
    user.is_active = False
    user.save()
    User.objects.filter(pk=user.pk).update(deactivated_at=NOW - timedelta(days=days_ago))
    user.refresh_from_db()
    return user


# --- lifecycle in User.save() --------------------------------------------------------


def test_deactivation_starts_clock_drops_push_and_resets_channel():
    user = _person(notify_channel=User.NotifyChannel.PUSH)
    _subscribe(user)
    assert user.deactivated_at is None

    before = timezone.now()
    user.is_active = False
    user.save()
    user.refresh_from_db()

    assert user.deactivated_at is not None and user.deactivated_at >= before
    assert user.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=user).exists()


def test_deactivation_via_update_fields_persists_markers():
    user = _person(notify_channel=User.NotifyChannel.BOTH)
    _subscribe(user)
    user.is_active = False
    user.save(update_fields=["is_active"])
    user.refresh_from_db()
    assert user.deactivated_at is not None
    assert user.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=user).exists()


def test_save_without_is_active_in_update_fields_does_not_touch_markers():
    user = _person()
    User.objects.filter(pk=user.pk).update(is_active=False)
    user.refresh_from_db()
    user.first_name = fake.first_name()
    user.save(update_fields=["first_name"])
    user.refresh_from_db()
    assert user.deactivated_at is None


def test_second_save_of_inactive_user_keeps_original_timestamp():
    user = _deactivated(10)
    stamp = user.deactivated_at
    user.bio = fake.sentence()
    user.save()
    user.refresh_from_db()
    assert user.deactivated_at == stamp


def test_reactivation_clears_markers():
    user = _deactivated(400)
    User.objects.filter(pk=user.pk).update(personal_data_purged_at=NOW)
    user.refresh_from_db()
    user.is_active = True
    user.save(update_fields=["is_active"])
    user.refresh_from_db()
    assert user.deactivated_at is None and user.personal_data_purged_at is None


def test_user_created_inactive_starts_clock():
    user = User.objects.create(username=fake.unique.user_name(), is_active=False)
    assert User.objects.get(pk=user.pk).deactivated_at is not None


def test_active_save_leaves_push_alone():
    user = _person(notify_channel=User.NotifyChannel.PUSH)
    _subscribe(user)
    user.bio = fake.sentence()
    user.save()
    assert PushSubscription.objects.filter(user=user).count() == 2
    assert User.objects.get(pk=user.pk).notify_channel == User.NotifyChannel.PUSH


def test_soft_delete_view_starts_clock(client):
    admin = User.objects.create_user(
        username="OE5ADM", password="x", membership_level=User.MembershipLevel.ADMIN
    )
    member = _person(notify_channel=User.NotifyChannel.PUSH)
    _subscribe(member)
    client.force_login(admin)
    client.post(reverse("accounts:user_soft_delete", kwargs={"pk": member.pk}))
    member.refresh_from_db()
    assert member.deleted_at is not None and not member.is_active
    assert member.deactivated_at is not None
    assert member.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=member).exists()


# --- SSO push ------------------------------------------------------------------------


def _claims(user, **over):
    data = {
        "sub": str(user.pk),
        "preferred_username": user.username,
        "given_name": fake.first_name(),
        "family_name": fake.last_name(),
        "email": fake.unique.email(),
        "locale": "de",
        "groups": ["member"],
    }
    data.update(over)
    return data


def test_sso_inactive_push_starts_clock_and_drops_push():
    user = _person(notify_channel=User.NotifyChannel.BOTH)
    _subscribe(user)
    apply_identity(_claims(user), state="inactive", source="push")
    user.refresh_from_db()
    assert not user.is_active and user.deactivated_at is not None
    assert user.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=user).exists()


def test_sso_anonymise_push_uses_helper(django_capture_on_commit_callbacks):
    user = _person(notify_channel=User.NotifyChannel.PUSH)
    user.avatar.save("a.jpg", ContentFile(b"jpeg"), save=True)
    avatar = user.avatar.name
    _subscribe(user)
    anon = {"sub": str(user.pk), "groups": []}
    with django_capture_on_commit_callbacks(execute=True):
        apply_identity(anon, state="inactive", source="push")
    user.refresh_from_db()
    assert user.username == f"anon-{user.pk}"
    assert (user.first_name, user.last_name, user.email) == ("", "", "")
    for name, value in PROFILE_FIELDS.items():
        assert getattr(user, name) in (value, None), name
    assert not default_storage.exists(avatar)
    assert user.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=user).exists()


@pytest.mark.parametrize("state", ["inactive", "locked"])
def test_non_active_push_after_purge_does_not_refill(state):
    user = _deactivated(400)
    run_retention(_cfg())
    user.refresh_from_db()
    assert user.personal_data_purged_at is not None

    claims = _claims(user, preferred_username=fake.unique.bothify("OE#???").upper())
    apply_identity(claims, state=state, source="push")
    user.refresh_from_db()
    assert user.username == f"anon-{user.pk}"
    assert (user.first_name, user.last_name, user.email) == ("", "", "")
    assert user.oidc_groups == []
    assert user.personal_data_purged_at is not None
    # A lock means "still a member": the clock stops, but nothing is refilled.
    assert (user.deactivated_at is None) == (state == "locked")
    for value in (claims["preferred_username"], claims["email"], claims["given_name"]):
        assert value not in str(list(AccountAuditLog.objects.values("message", "details")))


def test_active_push_after_purge_refills_and_clears_markers():
    user = _deactivated(400)
    run_retention(_cfg())
    callsign = fake.unique.bothify("OE#???").upper()
    claims = _claims(user, preferred_username=callsign)
    apply_identity(claims, state="active", source="push")
    user.refresh_from_db()
    assert user.is_active and user.username == callsign
    assert user.email == claims["email"] and user.first_name == claims["given_name"]
    assert user.deactivated_at is None and user.personal_data_purged_at is None


def test_active_push_does_not_refill_purged_soft_deleted_account():
    user = _deactivated(400)
    user.deleted_at = NOW - timedelta(days=400)
    user.save()
    run_retention(_cfg())
    user.refresh_from_db()
    assert user.personal_data_purged_at is not None

    claims = _claims(user, preferred_username=fake.unique.bothify("OE#???").upper())
    apply_identity(claims, state="active", source="push")
    user.refresh_from_db()
    assert not user.is_active  # soft-deleted stays inactive
    assert user.username.startswith(f"anon-{user.pk}")
    assert (user.first_name, user.last_name, user.email) == ("", "", "")
    assert user.personal_data_purged_at is not None


# --- lock (Sperre) is not a deactivation ------------------------------------------------


def _locked(**over):
    user = _person(notify_channel=User.NotifyChannel.BOTH, **over)
    _subscribe(user)
    apply_identity(_claims(user), state="locked", source="push")
    user.refresh_from_db()
    return user


def test_locked_push_ends_sessions_but_keeps_push_and_clock():
    user = _person(notify_channel=User.NotifyChannel.BOTH)
    _subscribe(user)
    epoch = user.session_epoch
    apply_identity(_claims(user), state="locked", source="push")
    user.refresh_from_db()
    assert not user.is_active and user.sso_locked
    assert user.session_epoch != epoch
    assert user.deactivated_at is None
    assert user.notify_channel == User.NotifyChannel.BOTH
    assert PushSubscription.objects.filter(user=user).count() == 2


def test_locked_account_is_never_purged():
    _locked()
    result = run_retention(_cfg(now=timezone.now() + timedelta(days=800)))
    assert result.counts["inactive_accounts_purged"] == 0
    assert not User.objects.filter(personal_data_purged_at__isnull=False).exists()


def test_inactive_push_after_lock_starts_clock_and_is_audited():
    user = _locked()
    apply_identity(_claims(user), state="inactive", source="push")
    user.refresh_from_db()
    assert not user.sso_locked and user.deactivated_at is not None
    assert user.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=user).exists()
    # The lock backfill (0033) reads the latest audit entry carrying a state.
    last = (
        AccountAuditLog.objects.filter(target_user=user, details__has_key="state")
        .order_by("-created_at", "-pk")
        .first()
    )
    assert last.details["state"] == "inactive"


def test_lock_after_deactivation_stops_clock():
    user = _person()
    apply_identity(_claims(user), state="inactive", source="push")
    apply_identity(_claims(user), state="locked", source="push")
    user.refresh_from_db()
    assert user.sso_locked and not user.is_active and user.deactivated_at is None
    last = (
        AccountAuditLog.objects.filter(target_user=user, details__has_key="state")
        .order_by("-created_at", "-pk")
        .first()
    )
    assert last.details["state"] == "locked"


def test_unlock_clears_lock_flag():
    user = _locked()
    apply_identity(_claims(user), state="active", source="push")
    user.refresh_from_db()
    assert user.is_active and not user.sso_locked and user.deactivated_at is None
    assert PushSubscription.objects.filter(user=user).count() == 2


def test_soft_deleting_a_locked_account_starts_clock():
    user = _locked()
    user.deleted_at = timezone.now()
    user.save(update_fields=["deleted_at"])
    user.refresh_from_db()
    assert user.deactivated_at is not None
    assert not PushSubscription.objects.filter(user=user).exists()


def test_restoring_a_soft_deleted_locked_account_keeps_clock():
    user = _locked()
    user.deleted_at = timezone.now()
    user.save(update_fields=["deleted_at"])
    started = User.objects.get(pk=user.pk).deactivated_at
    user.refresh_from_db()
    assert not user.sso_locked
    user.deleted_at = None
    user.save(update_fields=["deleted_at"])  # client-mode restore: stays inactive
    user.refresh_from_db()
    assert not user.is_active and user.deactivated_at == started


def test_client_mode_soft_delete_and_restore_views_keep_clock_of_locked_account(settings):
    from django.test import Client

    from tests.oidc_helpers import client_mode

    client_mode(settings)
    admin = _person(membership_level=User.MembershipLevel.ADMIN)
    user = _locked()
    browser = Client()
    browser.force_login(admin)
    session = browser.session
    session["sso_mfa_at"] = time.time()
    session.save()

    browser.post(reverse("accounts:user_soft_delete", kwargs={"pk": user.pk}))
    user.refresh_from_db()
    assert user.deleted_at is not None and not user.sso_locked
    started = user.deactivated_at
    assert started is not None
    assert not PushSubscription.objects.filter(user=user).exists()

    browser.post(reverse("accounts:user_restore", kwargs={"pk": user.pk}))
    user.refresh_from_db()
    assert user.deleted_at is None and not user.is_active
    assert user.deactivated_at == started


def test_locked_push_on_soft_deleted_account_keeps_clock():
    user = _deactivated(10, deleted_at=NOW - timedelta(days=10))
    apply_identity(_claims(user), state="locked", source="push")
    user.refresh_from_db()
    assert user.deactivated_at == NOW - timedelta(days=10)


def test_local_activation_clears_lock_flag():
    user = _locked()
    user.is_active = True
    user.save(update_fields=["is_active"])
    user.refresh_from_db()
    assert not user.sso_locked


# --- clear_personal_data ---------------------------------------------------------------


def test_clear_personal_data_does_not_save():
    user = _person()
    original = user.first_name
    clear_personal_data(user)
    assert user.first_name == "" and user.username == f"anon-{user.pk}"
    assert User.objects.get(pk=user.pk).first_name == original


# --- retention step -------------------------------------------------------------------


def test_config_reads_setting_and_clamps(settings):
    settings.RETENTION_INACTIVE_ACCOUNT_DAYS = 0
    cfg = RetentionConfig.from_settings(now=NOW)
    assert cfg.inactive_account_days == 1
    assert cfg.inactive_account_cutoff == NOW - timedelta(days=1)
    settings.RETENTION_INACTIVE_ACCOUNT_DAYS = 10**9
    assert RetentionConfig.from_settings(now=NOW).inactive_account_days == (
        retention.INACTIVE_ACCOUNT_MAX_DAYS
    )


def test_setting_default_is_365():
    from django.conf import settings

    assert settings.RETENTION_INACTIVE_ACCOUNT_DAYS == 365


def test_dry_run_counts_only():
    user = _deactivated(400)
    values = _personal_values(user)
    result = run_retention(_cfg(enforce=False))
    assert result.counts["inactive_accounts_purged"] == 1
    user.refresh_from_db()
    assert user.personal_data_purged_at is None
    assert _personal_values(user) == values


def test_enforce_purges_only_past_cutoff(django_capture_on_commit_callbacks):
    old = _deactivated(400)
    old.avatar.save("a.jpg", ContentFile(b"jpeg"), save=True)
    avatar = old.avatar.name
    _subscribe(old)  # e.g. re-subscribed while inactive (should not happen, but cleared)
    recent = _deactivated(100)
    active = _person()
    active_values = _personal_values(active)
    recent_values = _personal_values(recent)
    old_values = _personal_values(old)
    marker = AccountAuditLog.log(
        event_type=AccountAuditLog.EventType.USER_UPDATED, target_user=old, message="x"
    )

    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg())
    assert result.errors == []
    assert result.counts["inactive_accounts_purged"] == 1

    old.refresh_from_db()
    assert old.personal_data_purged_at == NOW
    assert not old.is_active and old.deactivated_at is not None
    assert old.username == f"anon-{old.pk}"
    assert (old.first_name, old.last_name, old.email) == ("", "", "")
    assert (old.bio, old.address, old.phone, old.qth_name, old.qrz_url, old.locator) == (
        "",
        "",
        "",
        "",
        "",
        "",
    )
    assert old.latitude is None and old.longitude is None
    assert not old.avatar
    assert not default_storage.exists(avatar)
    assert old.oidc_groups == []
    assert old.notify_channel == User.NotifyChannel.EMAIL
    assert not PushSubscription.objects.filter(user=old).exists()
    # FKs survive: the audit trail still points at the (now anonymous) account.
    marker.refresh_from_db()
    assert marker.target_user_id == old.pk

    log = AccountAuditLog.objects.get(
        event_type=AccountAuditLog.EventType.USER_PERSONAL_DATA_PURGED
    )
    assert log.target_user_id == old.pk and log.actor_id is None
    assert log.details == {"days": 365}
    dump = log.message + str(log.details)
    for value in old_values:
        assert value not in dump

    recent.refresh_from_db()
    active.refresh_from_db()
    assert _personal_values(recent) == recent_values and recent.personal_data_purged_at is None
    assert _personal_values(active) == active_values


def test_enforce_is_idempotent():
    _deactivated(400)
    _deactivated(500)
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 2
    second = run_retention(_cfg())
    assert second.counts["inactive_accounts_purged"] == 0
    assert (
        AccountAuditLog.objects.filter(
            event_type=AccountAuditLog.EventType.USER_PERSONAL_DATA_PURGED
        ).count()
        == 2
    )


def test_batching_covers_all():
    users = [_deactivated(400) for _ in range(5)]
    assert run_retention(_cfg(batch_size=2)).counts["inactive_accounts_purged"] == 5
    assert all(User.objects.get(pk=u.pk).personal_data_purged_at for u in users)


def test_held_users_are_skipped(monkeypatch):
    held = _deactivated(400)
    other = _deactivated(400)
    values = _personal_values(held)
    monkeypatch.setattr(retention, "held_user_ids", lambda: frozenset({held.pk}))
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 1
    held.refresh_from_db()
    assert _personal_values(held) == values and held.personal_data_purged_at is None
    assert User.objects.get(pk=other.pk).personal_data_purged_at is not None


def test_emergency_account_is_skipped(settings):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    emergency = _deactivated(400, username="notfall")
    other = _deactivated(400)
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 1
    emergency.refresh_from_db()
    assert emergency.username == "notfall" and emergency.personal_data_purged_at is None
    assert User.objects.get(pk=other.pk).personal_data_purged_at is not None


def test_sso_user_named_like_emergency_account_is_purged(settings):
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    linked = _deactivated(400, username="notfall", oidc_sub=fake.uuid4())
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 1
    assert User.objects.get(pk=linked.pk).username == f"anon-{linked.pk}"


def test_username_clash_falls_back_to_suffixed_anon_name(django_capture_on_commit_callbacks):
    clash = _deactivated(400)
    _person(username=f"anon-{clash.pk}")  # an active user already holds the name
    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg())
    assert result.errors == []
    assert result.counts["inactive_accounts_purged"] == 1
    purged = User.objects.get(pk=clash.pk)
    assert purged.personal_data_purged_at is not None
    assert purged.username.startswith(f"anon-{clash.pk}-")


def test_failing_account_is_isolated_and_surfaces_in_errors(
    monkeypatch, django_capture_on_commit_callbacks
):
    from django.db import IntegrityError

    bad = _deactivated(400)
    bad.avatar.save("a.jpg", ContentFile(b"jpeg"), save=True)
    avatar = bad.avatar.name
    ok = _deactivated(400)
    real = retention._purge_account

    def flaky(cfg, pk):
        if pk == bad.pk:
            from django.db import transaction

            with transaction.atomic():
                user = User.objects.get(pk=pk)
                clear_personal_data(user)
                user.save()
                raise IntegrityError("boom")
        return real(cfg, pk)

    monkeypatch.setattr(retention, "_purge_account", flaky)
    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg())
    assert "inactive_accounts_purged" in result.errors
    kept = User.objects.get(pk=bad.pk)
    assert kept.personal_data_purged_at is None and kept.avatar.name == avatar
    assert default_storage.exists(avatar)  # rolled back: file not deleted
    assert User.objects.get(pk=ok.pk).personal_data_purged_at is not None


def test_avatar_delete_error_does_not_break_the_step(
    monkeypatch, django_capture_on_commit_callbacks
):
    first = _deactivated(400)
    first.avatar.save("a.jpg", ContentFile(b"jpeg"), save=True)
    second = _deactivated(400)

    calls = []

    def broken(name):
        calls.append(name)
        raise OSError("storage down")

    storage = first.avatar.storage
    storage.exists("x")  # resolve the lazy default storage
    monkeypatch.setattr(getattr(storage, "_wrapped", storage), "delete", broken)
    with django_capture_on_commit_callbacks(execute=True):
        result = run_retention(_cfg())
    assert result.errors == []
    assert result.counts["inactive_accounts_purged"] == 2
    assert calls  # the failing delete really ran
    assert User.objects.get(pk=second.pk).personal_data_purged_at is not None


def test_purge_makes_password_unusable():
    user = _deactivated(400)
    user.set_password("old-secret-123")
    user.save()
    run_retention(_cfg())
    user.refresh_from_db()
    assert not user.has_usable_password()


def test_soft_deleted_inactive_account_is_purged():
    user = _deactivated(400)
    User.objects.filter(pk=user.pk).update(deleted_at=NOW - timedelta(days=400))
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 1
    assert User.objects.get(pk=user.pk).username == f"anon-{user.pk}"


def test_reactivated_after_check_is_not_purged(monkeypatch):
    """The select_for_update re-check skips a user reactivated after the pk scan."""
    user = _deactivated(400)
    real = retention._inactive_accounts_qs

    def racing(cfg, held):
        qs = real(cfg, held)
        pks = list(qs.values_list("pk", flat=True))
        User.objects.filter(pk=user.pk).update(is_active=True, deactivated_at=None)
        return User.objects.filter(pk__in=pks)

    monkeypatch.setattr(retention, "_inactive_accounts_qs", racing)
    assert run_retention(_cfg()).counts["inactive_accounts_purged"] == 0
    assert User.objects.get(pk=user.pk).personal_data_purged_at is None


# --- data migration -------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_backfill_migration(migrator):
    old_state = migrator.apply_initial_migration(
        [("accounts", "0030_user_deactivated_at"), ("webpush", "0001_initial")]
    )
    old_user_model = old_state.apps.get_model("accounts", "User")
    sub_model = old_state.apps.get_model("webpush", "PushSubscription")
    inactive = old_user_model.objects.create(
        username=fake.unique.user_name(), is_active=False, notify_channel="push"
    )
    active = old_user_model.objects.create(
        username=fake.unique.user_name(), is_active=True, notify_channel="both"
    )
    for owner in (inactive, active):
        sub_model.objects.create(
            user=owner, endpoint=f"https://push.example.org/{fake.uuid4()}", p256dh="p", auth="a"
        )
    before = timezone.now()

    new_state = migrator.apply_tested_migration([("accounts", "0031_backfill_deactivated_at")])
    new_user_model = new_state.apps.get_model("accounts", "User")
    sub_model = new_state.apps.get_model("webpush", "PushSubscription")
    inactive = new_user_model.objects.get(pk=inactive.pk)
    active = new_user_model.objects.get(pk=active.pk)
    assert inactive.deactivated_at is not None and inactive.deactivated_at >= before
    assert inactive.personal_data_purged_at is None
    assert inactive.notify_channel == "email"
    assert not sub_model.objects.filter(user_id=inactive.pk).exists()
    assert active.deactivated_at is None and active.notify_channel == "both"
    assert sub_model.objects.filter(user_id=active.pk).count() == 1


@pytest.mark.django_db(transaction=True)
def test_lock_backfill_resets_clock_of_locked_accounts(migrator):
    old_state = migrator.apply_initial_migration([("accounts", "0032_user_sso_locked")])
    user_model = old_state.apps.get_model("accounts", "User")
    log_model = old_state.apps.get_model("accounts", "AccountAuditLog")
    stamp = timezone.now() - timedelta(days=3)

    def inactive_user(*states, **over):
        user = user_model.objects.create(
            username=fake.unique.user_name(), is_active=False, deactivated_at=stamp, **over
        )
        for state in states:
            log_model.objects.create(
                event_type="sso_synced",
                target_user=user,
                message="Account synced via SSO (push)",
                details={"source": "push", "state": state},
            )
        return user

    event_model = old_state.apps.get_model("accounts", "ProvisioningEvent")
    locked = user_model.objects.create(
        username=fake.unique.user_name(), is_active=False, deactivated_at=stamp, oidc_sub="17x"
    )
    # push.py records the (applied) event before apply_identity writes the audit row.
    event_model.objects.create(
        event_id=fake.uuid4(), sub="17x", seq=1, action="lock", outcome="applied"
    )
    for state in ("inactive", "locked"):
        log_model.objects.create(
            event_type="sso_synced",
            target_user=locked,
            message="Account synced via SSO (push)",
            details={"source": "push", "state": state},
        )
    left = inactive_user("locked", "inactive")
    local = inactive_user()
    deleted = inactive_user("locked", deleted_at=stamp)
    purged = inactive_user("locked", personal_data_purged_at=stamp)
    other_log = inactive_user("locked")
    log_model.objects.create(
        event_type="user_updated", target_user=other_log, message="Profile updated", details={}
    )
    # Old code logged nothing for a locked→inactive push without other changes;
    # a later applied push makes the "locked" row untrustworthy.
    pushed_later = inactive_user("locked", oidc_sub=fake.uuid4())
    restored = inactive_user("locked")
    log_model.objects.create(
        event_type="user_restored", target_user=restored, message="User restored", details={}
    )
    event_model.objects.create(
        event_id=fake.uuid4(),
        sub=pushed_later.oidc_sub,
        seq=9,
        action="deactivate",
        outcome="applied",
    )
    event_model.objects.create(
        event_id=fake.uuid4(), sub=str(locked.pk), seq=1, action="lock", outcome="stale"
    )

    new_state = migrator.apply_tested_migration([("accounts", "0033_backfill_sso_locked")])
    user_model = new_state.apps.get_model("accounts", "User")
    rows = {u.pk: u for u in user_model.objects.all()}
    assert rows[locked.pk].sso_locked and rows[locked.pk].deactivated_at is None
    assert rows[other_log.pk].sso_locked and rows[other_log.pk].deactivated_at is None
    for untouched in (left, local, deleted, purged, pushed_later, restored):
        assert not rows[untouched.pk].sso_locked
        assert rows[untouched.pk].deactivated_at == stamp
