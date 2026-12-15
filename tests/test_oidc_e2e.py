"""End-to-end SSO client flow across push, login, step-up, sockets and logout.

One scenario through the real views, middleware and consumers; only the IdP
(token endpoint, JWKS) is faked, exactly like in the per-feature tests.
"""

import asyncio
import time
import uuid

import jwt
import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.cache import cache
from django.test import Client

from apps.accounts.models import User
from apps.stations.models import Station
from config.asgi import application
from tests.oidc_helpers import (
    KID,
    client_mode,
    login_via_callback,
    member_claims,
    push_payload,
    signed_push,
    signing_key,
)
from tests.test_oidc_backchannel import EVENT

SECRET = "e2e-push-secret"
SUB = "4711"
DEPLOY_URL = "/en/deployments/create/"


def _push(client, **kw):
    return signed_push(client, push_payload(SUB, **kw), secret=SECRET)


def _claims(**extra):
    return member_claims(SUB, **extra)


def _logout_token(settings):
    now = int(time.time())
    claims = {
        "iss": settings.SSO_ISSUER,
        "aud": settings.OIDC_RP_CLIENT_ID,
        "iat": now,
        "exp": now + 120,
        "jti": str(uuid.uuid4()),
        "sub": SUB,
        "events": {EVENT: {}},
    }
    return jwt.encode(
        claims, signing_key(), algorithm="RS256", headers={"kid": KID, "typ": "logout+jwt"}
    )


@pytest.mark.django_db(transaction=True)
def test_sso_client_end_to_end(settings):
    from unittest import mock

    client_mode(settings)
    settings.SSO_PROVISIONING_SECRET = SECRET
    cache.clear()
    station = Station.objects.create(name="s-e2e", status="online")
    client = Client()

    # 1. push create provisions the user
    resp = _push(client, seq=1, action="create")
    assert resp.status_code == 200
    user = User.objects.get(oidc_sub=SUB)
    assert user.is_active and user.oidc_seq == 1
    # technical roles stay local: the club never grants admin
    User.objects.filter(pk=user.pk).update(membership_level=User.MembershipLevel.ADMIN)

    # 2. callback login with a basic (single-factor) ID token
    resp = login_via_callback(client, _claims(acr="urn:oe5xrx:basic"))
    assert resp.status_code == 302
    assert "_auth_user_id" in client.session

    # 3. dashboard works, 4. guarded POST needs step-up
    assert client.get("/en/").status_code == 200
    resp = client.post(DEPLOY_URL, {}, HTTP_REFERER="http://testserver/en/deployments/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("/oidc/authenticate/?stepup=1")

    # 5. second callback with an MFA ID token, 6. POST now passes the gate
    resp = login_via_callback(
        client,
        _claims(
            acr="urn:oe5xrx:mfa",
            amr=["pwd", "mfa", "otp"],
            mfa_time=int(time.time()),
        ),
        query="stepup=1",
    )
    assert resp.status_code == 302
    resp = client.post(DEPLOY_URL, {}, HTTP_REFERER="http://testserver/en/deployments/")
    assert resp.status_code != 302 or not resp["Location"].startswith("/oidc/")
    assert resp.status_code != 403
    assert client.get(DEPLOY_URL).status_code == 200

    cookie = f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"

    async def sockets():
        # 7. terminal WebSocket opens for the stepped-up session
        comm = WebsocketCommunicator(
            application, f"/ws/terminal/{station.id}/", headers=[(b"cookie", cookie.encode())]
        )
        connected, _ = await comm.connect()
        assert connected is True
        assert await comm.receive_nothing(timeout=0.5)  # no error/close frame: session is live

        # 8. push lock terminates the live socket with 4401
        resp = await sync_to_async(_push)(Client(), seq=2, state="locked", action="lock")
        assert resp.status_code == 200
        out = await comm.receive_output(timeout=3)
        while out.get("type") != "websocket.close":
            out = await comm.receive_output(timeout=3)
        assert out["code"] == 4401
        await comm.disconnect()

    asyncio.run(sockets())

    # 9. the next HTTP request bounces to login
    resp = client.get("/en/")
    assert resp.status_code == 302
    assert "login" in resp["Location"] or "/oidc/" in resp["Location"]
    user.refresh_from_db()
    assert user.is_active is False

    # 10. unlock with a higher seq, then login works again
    assert _push(client, seq=3, state="active", action="unlock").status_code == 200
    user.refresh_from_db()
    assert user.is_active and user.oidc_seq == 3
    client = Client()
    resp = login_via_callback(client, _claims(acr="urn:oe5xrx:basic"))
    assert resp.status_code == 302
    assert client.get("/en/").status_code == 200

    # 11. back-channel logout kills the session
    with mock.patch(
        "apps.accounts.oidc.backchannel.jwks_client",
        return_value=mock.Mock(
            get_signing_key_from_jwt=mock.Mock(
                return_value=mock.Mock(key=signing_key().public_key())
            )
        ),
    ):
        resp = Client().post(
            "/oidc/backchannel-logout/", {"logout_token": _logout_token(settings)}
        )
    assert resp.status_code == 200
    resp = client.get("/en/")
    assert resp.status_code == 302
    assert "_auth_user_id" not in client.session
