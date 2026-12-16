"""Migration 0029 keeps existing provider-mode sessions alive after the backend swap."""

import pytest
from django.contrib.sessions.backends.db import SessionStore

OLD = "django.contrib.auth.backends.ModelBackend"
NEW = "apps.accounts.oidc.backends.EmergencyModelBackend"


def _user(state):
    """Create a user through the historical model: the real ``User`` has columns
    from later migrations that do not exist yet at this migration state."""
    from django.contrib.auth.hashers import make_password

    model = state.apps.get_model("accounts", "User")
    return model.objects.create(username="OE0TST", password=make_password("pw-123456-abc"))


def _stored(user, backend):
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY

    from apps.accounts.models import User

    store = SessionStore()
    store[SESSION_KEY] = str(user.pk)
    store[BACKEND_SESSION_KEY] = backend
    # Unsaved real instance: the hash only depends on password (+ epoch 0).
    store[HASH_SESSION_KEY] = User(password=user.password).get_session_auth_hash()
    store.save()
    return store.session_key


@pytest.mark.django_db(transaction=True)
def test_0029_rewrites_backend_path_and_session_stays_authenticated(migrator):
    state = migrator.apply_initial_migration([("accounts", "0028_provisioningevent")])
    user = _user(state)
    key = _stored(user, OLD)
    garbage = "garbage-session-key"
    from django.contrib.sessions.models import Session
    from django.utils import timezone

    Session.objects.create(
        session_key=garbage, session_data="not-decodable", expire_date=timezone.now()
    )

    migrator.apply_tested_migration([("accounts", "0029_session_backend_path")])

    assert SessionStore(key).load()["_auth_user_backend"] == NEW
    assert Session.objects.get(session_key=garbage).session_data == "not-decodable"
    from django.contrib.auth import get_user
    from django.core.management import call_command

    call_command("migrate", verbosity=0)  # the real User model needs the full schema
    from django.test import RequestFactory

    request = RequestFactory().get("/")
    request.session = SessionStore(key)
    assert get_user(request).pk == user.pk


@pytest.mark.django_db(transaction=True)
def test_0029_reverse_restores_old_path(migrator):
    state = migrator.apply_initial_migration([("accounts", "0029_session_backend_path")])
    user = _user(state)
    key = _stored(user, NEW)
    migrator.apply_tested_migration([("accounts", "0028_provisioningevent")])
    assert SessionStore(key).load()["_auth_user_backend"] == OLD


@pytest.mark.django_db(transaction=True)
def test_0029_skips_expired_sessions(migrator):
    state = migrator.apply_initial_migration([("accounts", "0028_provisioningevent")])
    from datetime import timedelta

    from django.contrib.sessions.models import Session
    from django.utils import timezone

    user = _user(state)
    live = _stored(user, OLD)
    dead = _stored(user, OLD)
    Session.objects.filter(session_key=dead).update(expire_date=timezone.now() - timedelta(days=1))

    migrator.apply_tested_migration([("accounts", "0029_session_backend_path")])

    assert SessionStore(live).load()["_auth_user_backend"] == NEW
    row = Session.objects.get(session_key=dead)
    assert SessionStore().decode(row.session_data)["_auth_user_backend"] == OLD
