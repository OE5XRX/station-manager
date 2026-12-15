"""SSO client mode: admin functions need a second factor from the last 12 h.

``test_stepup_callback_without_mfa_shows_failed_page`` is covered by
``tests/test_oidc_login.py::test_stepup_without_fresh_mfa_goes_to_failed_page``.
"""

import asyncio
import time
from importlib import import_module

import pytest
from channels.testing import WebsocketCommunicator
from django.conf import settings as dj_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.api.models import PersonalAccessToken
from apps.stations.models import Station
from config.asgi import application
from tests.oidc_helpers import client_mode

DEPLOY_URL = "/en/deployments/create/"
NEXT = "%2Fen%2Fdeployments%2Fcreate%2F"


@pytest.fixture
def client_settings(settings):
    return client_mode(settings)


def _set_mfa(client, age=0):
    session = client.session
    session["sso_mfa_at"] = time.time() - age
    session.save()


def test_provider_mode_never_requires_mfa(client, staff_user):
    client.force_login(staff_user)
    response = client.get(DEPLOY_URL)
    assert response.status_code == 200


def test_admin_without_mfa_redirected_on_deploy_post(client, client_settings, staff_user):
    client.force_login(staff_user)
    response = client.post(DEPLOY_URL, {}, HTTP_REFERER="http://testserver/en/deployments/")
    assert response.status_code == 302
    assert response["Location"] == ("/oidc/authenticate/?stepup=1&next=%2Fen%2Fdeployments%2F")


def test_get_steps_up_to_the_full_path(client, client_settings, staff_user):
    client.force_login(staff_user)
    response = client.get(DEPLOY_URL)
    assert response["Location"] == f"/oidc/authenticate/?stepup=1&next={NEXT}"


def test_post_without_referer_goes_to_dashboard(client, client_settings, staff_user):
    client.force_login(staff_user)
    response = client.post(DEPLOY_URL, {}, HTTP_REFERER="http://evil.example.org/x")
    assert response["Location"] == "/oidc/authenticate/?stepup=1&next=%2Fen%2F"


def test_admin_with_fresh_mfa_passes(client, client_settings, staff_user):
    client.force_login(staff_user)
    _set_mfa(client)
    assert client.get(DEPLOY_URL).status_code == 200


def test_mfa_older_than_12h_redirects(client, client_settings, staff_user):
    client.force_login(staff_user)
    _set_mfa(client, age=dj_settings.SSO_MFA_MAX_AGE + 1)
    assert client.get(DEPLOY_URL).status_code == 302


def test_member_radio_use_needs_no_mfa(client, client_settings, member_user, station):
    from apps.accounts.oidc.stepup import mfa_required

    assert mfa_required(member_user, "control", "use") is False
    client.force_login(member_user)
    assert client.get("/en/stations/").status_code == 200


def test_denied_user_gets_normal_denial_not_stepup(client, client_settings, member_user):
    client.force_login(member_user)
    assert client.get(DEPLOY_URL).status_code == 403


def test_htmx_gets_hx_redirect(client, client_settings, staff_user):
    client.force_login(staff_user)
    response = client.get(DEPLOY_URL, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert response["HX-Redirect"] == f"/oidc/authenticate/?stepup=1&next={NEXT}"


@pytest.fixture
def archive_url(image_release):
    return f"/api/v1/images/{image_release.pk}/archive/"


def test_api_session_auth_mfa_required_403(client, client_settings, admin_user, archive_url):
    client.force_login(admin_user)
    response = client.post(archive_url)
    assert response.status_code == 403
    body = response.json()
    assert body["code"] == "mfa_required"
    assert body["stepup_url"] == "/oidc/authenticate/?stepup=1"


def test_api_emergency_session_stepup_url_is_emergency_login(
    client, client_settings, admin_user, archive_url
):
    client.force_login(admin_user)
    session = client.session
    session["sso_emergency"] = True
    session.save()
    body = client.post(archive_url).json()
    assert body["code"] == "mfa_required"
    assert body["stepup_url"] == "/emergency-login/"


def test_api_session_auth_with_fresh_mfa_passes(client, client_settings, admin_user, archive_url):
    client.force_login(admin_user)
    _set_mfa(client)
    assert client.post(archive_url).status_code != 403


def _bearer_post(url, raw):
    return APIClient().post(url, HTTP_AUTHORIZATION=f"Bearer {raw}")


def test_api_token_without_mfa_verified_is_stepped_up(client_settings, admin_user, archive_url):
    token, raw = PersonalAccessToken.issue(admin_user, name="ci")
    assert token.mfa_verified is False
    response = _bearer_post(archive_url, raw)
    assert response.status_code == 403
    body = response.json()
    assert body["code"] == "mfa_required"
    assert "stepup_url" not in body


def test_api_token_with_mfa_verified_passes(client_settings, admin_user, archive_url):
    _, raw = PersonalAccessToken.issue(admin_user, name="ci", mfa_verified=True)
    assert _bearer_post(archive_url, raw).status_code != 403


def test_member_api_token_on_unguarded_area_passes(client_settings, member_user):
    _, raw = PersonalAccessToken.issue(member_user, name="ci")
    response = APIClient().get("/api/v1/stations/", HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert response.status_code == 200


def test_provider_mode_api_token_unchanged(admin_user, archive_url):
    _, raw = PersonalAccessToken.issue(admin_user, name="ci")
    assert _bearer_post(archive_url, raw).status_code != 403


def test_token_created_in_fresh_mfa_session_is_verified(client, client_settings, staff_user):
    client.force_login(staff_user)
    _set_mfa(client)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200
    assert PersonalAccessToken.objects.get(user=staff_user).mfa_verified is True


def test_member_token_created_without_mfa_is_unverified(client, client_settings, member_user):
    client.force_login(member_user)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200
    assert PersonalAccessToken.objects.get(user=member_user).mfa_verified is False


def test_staff_api_token_creation_requires_mfa(client, client_settings, staff_user):
    client.force_login(staff_user)
    response = client.post("/en/accounts/api-tokens/", {"name": "x"})
    assert response.status_code == 302
    assert response["Location"].startswith("/oidc/authenticate/?stepup=1")
    assert not PersonalAccessToken.objects.filter(user=staff_user).exists()
    _set_mfa(client)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200


def test_member_api_token_creation_no_mfa(client, client_settings, member_user):
    client.force_login(member_user)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200


def test_mfa_required_is_off_in_provider_mode(admin_user):
    from apps.accounts.oidc.stepup import mfa_required

    assert mfa_required(admin_user, "users", "manage") is False


@pytest.mark.django_db(transaction=True)
def test_terminal_ws_emergency_session_stepup_url(settings):
    client_mode(settings)
    station = Station.objects.create(name="s-mfa-em", status="offline")
    user = User.objects.create(username="u_adm_em", membership_level=User.MembershipLevel.ADMIN)
    store = import_module(settings.SESSION_ENGINE).SessionStore()
    store["sso_emergency"] = True
    store.create()
    cookie = f"{settings.SESSION_COOKIE_NAME}={store.session_key}".encode()

    async def scenario():
        comm = WebsocketCommunicator(
            application, f"/ws/terminal/{station.id}/", headers=[(b"cookie", cookie)]
        )
        comm.scope["user"] = user
        connected, _ = await comm.connect()
        assert connected is True
        msg = await comm.receive_json_from()
        assert msg["code"] == "mfa_required"
        assert msg["stepup_url"] == f"/emergency-login/?next=%2Fen%2Fstations%2F{station.id}%2F"
        await comm.disconnect()

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fresh", [False, True])
def test_terminal_ws_without_mfa_closed_4403(settings, fresh):
    client_mode(settings)
    station = Station.objects.create(name="s-mfa", status="offline")
    user = User.objects.create(username="u_adm_mfa", membership_level=User.MembershipLevel.ADMIN)

    store = import_module(settings.SESSION_ENGINE).SessionStore()
    if fresh:
        store["sso_mfa_at"] = time.time()
    store.create()
    cookie = f"{settings.SESSION_COOKIE_NAME}={store.session_key}".encode()

    async def scenario():
        comm = WebsocketCommunicator(
            application, f"/ws/terminal/{station.id}/", headers=[(b"cookie", cookie)]
        )
        comm.scope["user"] = user
        connected, _ = await comm.connect()
        assert connected is True
        msg = await comm.receive_json_from()
        if fresh:
            assert msg["code"] != "mfa_required"  # got past the gate (offline station)
        else:
            assert msg["type"] == "error"
            assert msg["code"] == "mfa_required"
            assert msg["stepup_url"] == (
                f"/oidc/authenticate/?stepup=1&next=%2Fen%2Fstations%2F{station.id}%2F"
            )
            out = await comm.receive_output()
            assert out == {"type": "websocket.close", "code": 4403}
        await comm.disconnect()

    asyncio.run(scenario())


def test_member_token_with_fresh_mfa_is_unverified_until_promoted(
    client, client_settings, member_user, archive_url
):
    client.force_login(member_user)
    _set_mfa(client)
    assert client.post("/en/accounts/api-tokens/", {"name": "x"}).status_code == 200
    token = PersonalAccessToken.objects.get(user=member_user)
    assert token.mfa_verified is False


def test_promoted_member_token_minted_with_mfa_does_not_pass_guarded_api(
    client, client_settings, member_user, archive_url
):
    client.force_login(member_user)
    _set_mfa(client)
    raw = client.post("/en/accounts/api-tokens/", {"name": "x"}).context["raw_token"]
    member_user.membership_level = User.MembershipLevel.ADMIN
    member_user.save()
    response = _bearer_post(archive_url, raw)
    assert response.status_code == 403
    assert response.json()["code"] == "mfa_required"


def test_emergency_session_stepup_goes_to_emergency_login(client, client_settings, staff_user):
    client.force_login(staff_user)
    session = client.session
    session["sso_emergency"] = True
    session.save()
    response = client.get(DEPLOY_URL)
    assert response.status_code == 302
    assert response["Location"] == f"/emergency-login/?next={NEXT}"


@pytest.mark.django_db(transaction=True)
def test_connect_loads_the_user_once(settings, monkeypatch):
    from apps.accounts import permissions

    client_mode(settings)
    station = Station.objects.create(name="s-once", status="offline")
    user = User.objects.create(username="u_once", membership_level=User.MembershipLevel.ADMIN)
    calls = []
    real = permissions._load_fresh_user
    monkeypatch.setattr(permissions, "_load_fresh_user", lambda pk: calls.append(pk) or real(pk))

    async def scenario():
        comm = WebsocketCommunicator(application, f"/ws/terminal/{station.id}/")
        comm.scope["user"] = user
        connected, _ = await comm.connect()
        assert connected is True
        await comm.receive_json_from()
        await comm.disconnect()

    asyncio.run(scenario())
    assert len(calls) == 1
