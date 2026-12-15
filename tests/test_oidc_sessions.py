"""terminate_user_sessions: epoch bump, audit, and closing open browser sockets."""

import asyncio

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.db import transaction

from apps.accounts.models import AccountAuditLog, User
from apps.accounts.oidc.sessions import terminate_user_sessions, user_group_name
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
    assert user_group_name(user.pk) == f"user-{user.pk}"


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
