"""Migration 0029 keeps existing provider-mode sessions alive after the backend swap."""

import pytest
from django.contrib.sessions.backends.db import SessionStore

OLD = "django.contrib.auth.backends.ModelBackend"
NEW = "apps.accounts.oidc.backends.EmergencyModelBackend"


def _stored(user_pk, backend):
    from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY

    from apps.accounts.models import User

    user = User.objects.get(pk=user_pk)
    store = SessionStore()
    store[SESSION_KEY] = str(user.pk)
    store[BACKEND_SESSION_KEY] = backend
    store[HASH_SESSION_KEY] = user.get_session_auth_hash()
    store.save()
    return store.session_key


@pytest.mark.django_db(transaction=True)
def test_0029_rewrites_backend_path_and_session_stays_authenticated(migrator):
    migrator.apply_initial_migration([("accounts", "0028_provisioningevent")])
    from apps.accounts.models import User

    user = User.objects.create_user(username="OE0TST", password="pw-123456-abc")
    key = _stored(user.pk, OLD)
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
    from django.test import RequestFactory

    request = RequestFactory().get("/")
    request.session = SessionStore(key)
    assert get_user(request).pk == user.pk


@pytest.mark.django_db(transaction=True)
def test_0029_reverse_restores_old_path(migrator):
    migrator.apply_initial_migration([("accounts", "0029_session_backend_path")])
    from apps.accounts.models import User

    user = User.objects.create_user(username="OE0TST", password="pw-123456-abc")
    key = _stored(user.pk, NEW)
    migrator.apply_tested_migration([("accounts", "0028_provisioningevent")])
    assert SessionStore(key).load()["_auth_user_backend"] == OLD


@pytest.mark.django_db(transaction=True)
def test_0029_skips_expired_sessions(migrator):
    migrator.apply_initial_migration([("accounts", "0028_provisioningevent")])
    from datetime import timedelta

    from django.contrib.sessions.models import Session
    from django.utils import timezone

    from apps.accounts.models import User

    user = User.objects.create_user(username="OE0TST", password="pw-123456-abc")
    live = _stored(user.pk, OLD)
    dead = _stored(user.pk, OLD)
    Session.objects.filter(session_key=dead).update(expire_date=timezone.now() - timedelta(days=1))

    migrator.apply_tested_migration([("accounts", "0029_session_backend_path")])

    assert SessionStore(live).load()["_auth_user_backend"] == NEW
    row = Session.objects.get(session_key=dead)
    assert SessionStore().decode(row.session_data)["_auth_user_backend"] == OLD
