"""terminate_user_sessions: epoch bump, audit, and closing open browser sockets."""

import asyncio

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.db import transaction

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.sessions import terminate_user_sessions
from config.asgi import application

PATH = "/ws/stations/status/"


def _user(name):
    return User.objects.create(username=name, membership_level="applicant")


def _terminate(user, capture, **kw):
    with capture(execute=True):
        with transaction.atomic():
            terminate_user_sessions(user, reason="test", **kw)


@pytest.mark.django_db
def test_terminate_bumps_epoch_and_audits(django_capture_on_commit_callbacks):
    user = _user("oe0ses")
    before = user.session_epoch
    old_hash = user._get_session_auth_hash()
    _terminate(user, django_capture_on_commit_callbacks)
    user.refresh_from_db()
    assert user.session_epoch == before + 1
    assert user._get_session_auth_hash() != old_hash
    log = AccountAuditLog.objects.get(event_type="sessions_terminated")
    assert log.target_user == user
    assert "test" in log.message


def _comm(user):
    comm = WebsocketCommunicator(application, PATH)
    comm.scope["user"] = user
    return comm


@pytest.mark.django_db(transaction=True)
def test_terminate_closes_open_websocket(django_capture_on_commit_callbacks):
    user = _user("oe0ws1")

    async def scenario():
        comm = _comm(user)
        assert (await comm.connect())[0] is True
        await sync_to_async(_terminate)(user, django_capture_on_commit_callbacks)
        out = await comm.receive_output(timeout=2)
        while out.get("type") != "websocket.close":  # skip feed frames
            out = await comm.receive_output(timeout=2)
        assert out == {"type": "websocket.close", "code": 4401}
        await comm.disconnect()

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
def test_other_users_socket_stays_open(django_capture_on_commit_callbacks):
    victim, other = _user("oe0ws2"), _user("oe0ws3")

    async def scenario():
        comm = _comm(other)
        assert (await comm.connect())[0] is True
        await sync_to_async(_terminate)(victim, django_capture_on_commit_callbacks)
        await asyncio.sleep(0.2)
        while not await comm.receive_nothing(timeout=0.2):
            out = await comm.receive_output(timeout=1)
            assert out.get("type") != "websocket.close"
        await comm.disconnect()

    asyncio.run(scenario())


def _bump(user):
    User.objects.filter(pk=user.pk).update(session_epoch=user.session_epoch + 1)


@pytest.mark.django_db(transaction=True)
def test_terminate_between_scope_auth_and_connect_closes_4401():
    user = _user("oe0ws4")

    async def scenario():
        comm = _comm(user)  # scope user carries the old epoch
        await sync_to_async(_bump)(user)
        connected, code = await comm.connect()
        assert connected is False
        assert code == 4401

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
def test_epoch_check_without_group_message_closes_4401(monkeypatch):
    from apps.accounts import permissions

    monkeypatch.setattr(permissions, "PERIODIC_RECHECK_SECONDS", 0.05)
    user = _user("oe0ws5")

    async def scenario():
        comm = _comm(user)
        assert (await comm.connect())[0] is True
        layer = comm.application  # noqa: F841
        from channels.layers import get_channel_layer

        # Simulate group expiry: drop all group memberships, then bump.
        get_channel_layer().groups.clear()
        await sync_to_async(_bump)(user)
        out = await comm.receive_output(timeout=2)
        while out.get("type") != "websocket.close":
            out = await comm.receive_output(timeout=2)
        assert out == {"type": "websocket.close", "code": 4401}
        await comm.disconnect()

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
def test_anonymous_socket_never_joins_group_nor_gets_4401():
    from channels.layers import get_channel_layer
    from django.contrib.auth.models import AnonymousUser

    async def scenario():
        comm = _comm(AnonymousUser())
        await comm.connect()  # consumer closes 4401 itself (unauthenticated)
        assert not any(k.startswith("user-") for k in get_channel_layer().groups)
        await comm.disconnect()

    asyncio.run(scenario())


@pytest.mark.django_db
def test_notify_failure_is_swallowed(django_capture_on_commit_callbacks, monkeypatch):
    from apps.accounts.oidc import sessions

    class Boom:
        async def group_send(self, *a, **k):
            raise RuntimeError("redis down")

    monkeypatch.setattr(sessions, "get_channel_layer", lambda: Boom())
    user = _user("oe0ws6")
    _terminate(user, django_capture_on_commit_callbacks)
    user.refresh_from_db()
    assert user.session_epoch == 1
