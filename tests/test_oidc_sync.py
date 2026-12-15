"""apply_identity / find_user_by_sub: shared upsert for push and JIT."""

import uuid

import pytest
from django.utils import timezone

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.sync import apply_identity, find_user_by_sub


def claims(sub, **over):
    base = {
        "sub": sub,
        "preferred_username": "OE0TST",
        "given_name": "Test",
        "family_name": "Funker",
        "name": "Test Funker",
        "email": "oe0tst@example.org",
        "email_verified": True,
        "locale": "de",
        "groups": ["member", "tag:foo"],
        "state": "active",
    }
    base.update(over)
    return base


@pytest.mark.django_db
def test_existing_user_linked_by_pk_sub():
    u = User.objects.create(pk=17, username="old", membership_level="applicant")
    user, created = apply_identity(claims("17"), state="active", source="push")
    assert not created and user.pk == u.pk
    assert user.oidc_sub == "17" and user.username == "OE0TST"
    assert user.membership_level == "member" and user.language == "de"


@pytest.mark.django_db
def test_uuid_sub_never_matches_pk():
    User.objects.create(pk=17, username="old")
    assert find_user_by_sub(str(uuid.uuid4())) is None


@pytest.mark.django_db
def test_unknown_active_sub_creates_user():
    sub = str(uuid.uuid4())
    user, created = apply_identity(claims(sub), state="active", source="login")
    assert created and not user.has_usable_password()
    assert user.membership_level == "member" and user.is_active
    assert AccountAuditLog.objects.filter(event_type="sso_provisioned", target_user=user).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["locked", "inactive"])
def test_unknown_locked_sub_creates_nothing(state):
    user, created = apply_identity(claims(str(uuid.uuid4())), state=state, source="push")
    assert (user, created) == (None, False)
    assert User.objects.count() == 0


@pytest.mark.django_db
def test_staff_role_kept_when_member():
    User.objects.create(pk=9, username="adm", membership_level="admin")
    user, _ = apply_identity(claims("9"), state="active", source="push")
    assert user.membership_level == "admin" and user.is_superuser


@pytest.mark.django_db
def test_lock_deactivates_and_terminates():
    sub = str(uuid.uuid4())
    user, _ = apply_identity(claims(sub), state="active", source="push")
    epoch = user.session_epoch
    user, _ = apply_identity(claims(sub, state="locked"), state="locked", source="push")
    user.refresh_from_db()
    assert not user.is_active and user.session_epoch == epoch + 1
    assert AccountAuditLog.objects.filter(event_type="user_deactivated").exists()
    # repeated push does not terminate again
    apply_identity(claims(sub, state="locked"), state="locked", source="push")
    user.refresh_from_db()
    assert user.session_epoch == epoch + 1


@pytest.mark.django_db
def test_push_never_resurrects_soft_deleted():
    u = User.objects.create(pk=21, username="gone", is_active=False, deleted_at=timezone.now())
    user, _ = apply_identity(claims("21"), state="active", source="push")
    assert user.pk == u.pk and not user.is_active and user.deleted_at


@pytest.mark.django_db
def test_username_collision_gets_sub_suffix():
    User.objects.create(username="OE0TST")
    sub = str(uuid.uuid4())
    user, _ = apply_identity(claims(sub), state="active", source="login")
    assert user.username == f"OE0TST-{sub}"[:150]


@pytest.mark.django_db
def test_emergency_account_never_matched(settings):
    emergency = User.objects.create(pk=5, username="notfall", email="n@example.org")
    settings.EMERGENCY_ADMIN_USERNAME = "notfall"
    user, created = apply_identity(claims("5"), state="active", source="push")
    assert created and user.pk != 5
    emergency.refresh_from_db()
    assert emergency.oidc_sub is None and emergency.username == "notfall"


@pytest.mark.django_db
def test_anonymize_clears_personal_fields():
    u = User.objects.create(
        pk=30, username="OE0ANO", email="a@example.org", first_name="A", bio="hi", phone="1"
    )
    anon = {"sub": "30", "groups": [], "email_verified": False, "state": "inactive"}
    user, _ = apply_identity(anon, state="inactive", source="push")
    assert user.username == f"anon-{u.pk}"
    assert (user.email, user.first_name, user.bio, user.phone) == ("", "", "", "")
    assert not user.is_active and user.oidc_groups == []


@pytest.mark.django_db
def test_locale_outside_de_en_ignored():
    sub = str(uuid.uuid4())
    user, _ = apply_identity(claims(sub, locale="fr"), state="active", source="login")
    assert user.language == "en"
