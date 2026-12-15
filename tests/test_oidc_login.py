"""SSO client mode: OIDC login/logout against the club app + mode middleware."""

import time
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.accounts.models import AccountAuditLog
from apps.accounts.oidc import mfa
from tests.oidc_helpers import (
    CLIENT_ID,
    client_mode,
    login_via_callback,
    member_claims,
    start_login,
)
from tests.test_oidc_backchannel import real_jwks as _real_jwks

real_jwks = pytest.fixture(
    _real_jwks.__wrapped__ if hasattr(_real_jwks, "__wrapped__") else _real_jwks
)

User = get_user_model()

ISSUER = settings.SSO_ISSUER

pytestmark = pytest.mark.django_db


@pytest.fixture
def client_settings(settings):
    return client_mode(settings)


def _query(location):
    return parse_qs(urlsplit(location).query)


# --- Provider mode stays untouched -------------------------------------------


@pytest.mark.parametrize("path", ["/oidc/authenticate/", "/oidc/callback/", "/oidc/logged-out/"])
def test_provider_mode_oidc_urls_404(client, path):
    assert client.get(path).status_code == 404


def test_provider_mode_password_login_page_unchanged(client):
    response = client.get("/en/accounts/login/")
    assert response.status_code == 200
    assert b'name="password"' in response.content


def test_provider_mode_backend_ignores_callbacks(client, settings, member_user):
    settings.OIDC_RP_CLIENT_ID = CLIENT_ID
    from django.test import RequestFactory

    from apps.accounts.oidc.backends import OidcBackend

    request = RequestFactory().get("/oidc/callback/", {"code": "x", "state": "y"})
    assert OidcBackend().authenticate(request, nonce="n") is None


# --- Login -------------------------------------------------------------------


def test_client_login_redirects_to_authorize_with_pkce(client, client_settings):
    response = client.get("/en/accounts/login/?next=/en/stations/")
    assert response.status_code == 302
    assert response["Location"] == "/oidc/authenticate/?next=%2Fen%2Fstations%2F"

    response, _, _ = start_login(client, "next=/en/stations/")
    location = response["Location"]
    assert location.startswith(client_settings.OIDC_OP_AUTHORIZATION_ENDPOINT)
    assert "code_challenge_method=S256" in location
    assert "scope=openid+profile+email+groups" in location
    params = _query(location)
    assert params["client_id"] == [CLIENT_ID]
    assert params["redirect_uri"] == ["http://testserver/oidc/callback/"]
    assert "acr_values" not in params
    assert client.session["oidc_login_next"] == "/en/stations/"


def test_client_login_without_client_id_fails_early(client, settings, caplog):
    settings.SSO_MODE = "client"
    settings.OIDC_RP_CLIENT_ID = ""
    with caplog.at_level("ERROR"):
        response = client.get("/oidc/authenticate/")
    assert response.status_code == 302
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "OIDC_RP_CLIENT_ID" in caplog.text


def test_callback_without_client_id_does_not_log_in(client, client_settings):
    _, state, _ = start_login(client)
    client_settings.OIDC_RP_CLIENT_ID = ""
    response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session


def test_callback_logs_in_existing_user_by_pk_sub(client, client_settings, member_user):
    response = login_via_callback(client, member_claims(member_user.pk))
    assert response.status_code == 302
    # Language follows the user (locale claim "de"): cookie + URL prefix.
    assert response["Location"] == "/de/"
    assert response.cookies[client_settings.LANGUAGE_COOKIE_NAME].value == "de"
    assert client.session["_auth_user_id"] == str(member_user.pk)
    assert client.session["_auth_user_backend"] == "apps.accounts.oidc.backends.OidcBackend"
    assert client.session["oidc_id_token"]
    member_user.refresh_from_db()
    assert member_user.oidc_sub == str(member_user.pk)
    assert member_user.username == "OE0TST"
    login = AccountAuditLog.objects.get(event_type=AccountAuditLog.EventType.SSO_LOGIN)
    assert login.target_user == member_user
    assert "example.org" not in login.message
    # The session works for the next request.
    assert client.get("/de/").status_code == 200


def test_callback_provisions_unknown_member(client, client_settings):
    response = login_via_callback(client, member_claims("club-4711"))
    assert response.status_code == 302
    user = User.objects.get(oidc_sub="club-4711")
    assert client.session["_auth_user_id"] == str(user.pk)
    assert user.is_club_member


def test_callback_redirects_to_next(client, client_settings, member_user):
    response = login_via_callback(
        client, member_claims(member_user.pk, locale="en"), query="next=/en/stations/"
    )
    assert response["Location"] == "/en/stations/"


def test_callback_reactivates_locally_inactive_user(client, client_settings, member_user):
    member_user.is_active = False
    member_user.save(update_fields=["is_active"])
    response = login_via_callback(client, member_claims(member_user.pk))
    assert response.status_code == 302
    member_user.refresh_from_db()
    assert member_user.is_active
    assert client.session["_auth_user_id"] == str(member_user.pk)


def test_callback_stores_mfa_from_id_token(client, client_settings, member_user):
    mfa_time = int(time.time()) - 60
    login_via_callback(
        client,
        member_claims(
            member_user.pk,
            acr="urn:oe5xrx:mfa",
            amr=["email", "mfa", "otp"],
            mfa_time=mfa_time,
        ),
    )
    session = client.session
    assert session["oidc_acr"] == "urn:oe5xrx:mfa"
    assert session["oidc_amr"] == ["email", "mfa", "otp"]
    assert session["sso_mfa_at"] == mfa_time
    assert mfa.mfa_fresh(session)


def test_callback_basic_acr_not_fresh(client, client_settings, member_user):
    login_via_callback(
        client,
        member_claims(member_user.pk, acr="urn:oe5xrx:basic", mfa_time=int(time.time())),
    )
    session = client.session
    assert session["_auth_user_id"] == str(member_user.pk)
    assert session["sso_mfa_at"] is None
    assert not mfa.mfa_fresh(session)


def test_callback_rejects_soft_deleted_user(client, client_settings, member_user):
    member_user.deleted_at = timezone.now()
    member_user.is_active = False
    member_user.save(update_fields=["deleted_at", "is_active"])
    response = login_via_callback(client, member_claims(member_user.pk))
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session
    member_user.refresh_from_db()
    assert not member_user.is_active


def test_callback_rejects_wrong_audience(client, client_settings, member_user):
    response = login_via_callback(client, member_claims(member_user.pk, aud="some-other-client"))
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session


def test_callback_rejects_wrong_issuer(client, client_settings, member_user):
    response = login_via_callback(
        client, member_claims(member_user.pk, iss="https://evil.example.org/sso")
    )
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_callback_rejects_expired_token(client, client_settings, member_user):
    past = int(time.time()) - 3600
    response = login_via_callback(client, member_claims(member_user.pk, iat=past, exp=past))
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_callback_rejects_foreign_signature(client, client_settings, member_user):
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    response = login_via_callback(
        client, member_claims(member_user.pk), token_kwargs={"key": other}
    )
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_callback_rejects_wrong_nonce(client, client_settings, member_user):
    from tests.oidc_helpers import build_id_token, idp

    _, state, _ = start_login(client)
    with idp(lambda n: build_id_token(member_claims(member_user.pk), nonce="forged")) as post:
        post.holder["nonce"] = "ignored"
        response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_callback_token_endpoint_error_fails_cleanly(client, client_settings):
    from unittest import mock

    import requests

    _, state, _ = start_login(client)
    with mock.patch(
        "mozilla_django_oidc.auth.requests.post", side_effect=requests.ConnectionError("down")
    ):
        response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_get_user_rejects_inactive(client, client_settings, member_user):
    login_via_callback(client, member_claims(member_user.pk, locale="en"))
    assert client.get("/en/").status_code == 200
    User.objects.filter(pk=member_user.pk).update(is_active=False)
    response = client.get("/en/")
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


def test_get_user_rejects_soft_deleted(client, client_settings, member_user):
    login_via_callback(client, member_claims(member_user.pk, locale="en"))
    User.objects.filter(pk=member_user.pk).update(deleted_at=timezone.now())
    response = client.get("/en/")
    assert response.status_code == 302


def test_stepup_param_adds_acr_values_and_max_age(client, client_settings):
    response, _, _ = start_login(client, "stepup=1&next=/en/admin/")
    params = _query(response["Location"])
    assert params["acr_values"] == ["urn:oe5xrx:mfa"]
    assert params["max_age"] == ["42900"]
    assert client.session["sso_stepup_pending"] is True


def test_stepup_without_fresh_mfa_goes_to_failed_page(client, client_settings, member_user):
    response = login_via_callback(
        client, member_claims(member_user.pk, locale="en"), query="stepup=1&next=/en/admin/"
    )
    assert response["Location"] == "/en/accounts/stepup-failed/"
    assert "sso_stepup_pending" not in client.session
    assert client.get(response["Location"]).status_code == 200


def test_stepup_with_fresh_mfa_continues(client, client_settings, member_user):
    response = login_via_callback(
        client,
        member_claims(
            member_user.pk,
            locale="en",
            acr="urn:oe5xrx:mfa",
            amr=["mfa", "otp", "pwd"],
            mfa_time=int(time.time()) - 5,
        ),
        query="stepup=1&next=/en/stations/",
    )
    assert response["Location"] == "/en/stations/"
    assert "sso_stepup_pending" not in client.session


def test_login_page_failed_and_logged_out_render(client, client_settings):
    for flag in ("failed", "logged_out"):
        response = client.get(f"/en/accounts/login/?{flag}=1")
        assert response.status_code == 200
        assert b"/oidc/authenticate/" in response.content
        assert b'name="password"' not in response.content


def test_password_login_post_405_in_client_mode(client, client_settings, member_user):
    response = client.post(
        "/en/accounts/login/", {"username": "member", "password": "testpass123"}
    )
    assert response.status_code == 405
    assert "_auth_user_id" not in client.session


# --- Logout ------------------------------------------------------------------


def test_client_logout_redirects_to_end_session_with_hint(client, client_settings, member_user):
    login_via_callback(client, member_claims(member_user.pk, locale="en"))
    id_token = client.session["oidc_id_token"]
    response = client.post("/en/accounts/logout/")
    assert response.status_code == 302
    location = response["Location"]
    assert location.startswith(client_settings.OIDC_OP_LOGOUT_ENDPOINT + "?")
    params = _query(location)
    assert params["id_token_hint"] == [id_token]
    assert params["client_id"] == [CLIENT_ID]
    assert params["post_logout_redirect_uri"] == ["http://testserver/oidc/logged-out/"]
    assert "_auth_user_id" not in client.session


def test_logged_out_landing_redirects_in_language(client, client_settings):
    response = client.get("/oidc/logged-out/", HTTP_ACCEPT_LANGUAGE="de")
    assert response.status_code == 302
    assert response["Location"] == "/de/accounts/login/?logged_out=1"
    client.cookies["django_language"] = "en"
    response = client.get("/oidc/logged-out/")
    assert response["Location"] == "/en/accounts/login/?logged_out=1"


def test_logged_out_landing_404_in_provider_mode(client):
    assert client.get("/oidc/logged-out/").status_code == 404


def test_client_logout_without_oidc_session_is_local(client, client_settings, member_user):
    client.force_login(member_user)
    response = client.post("/en/accounts/logout/")
    assert response["Location"] == "/en/accounts/login/?logged_out=1"
    assert "_auth_user_id" not in client.session


def test_provider_logout_unchanged(client, member_user):
    client.force_login(member_user)
    response = client.post("/en/accounts/logout/")
    assert response.status_code == 302
    assert "logged_out" not in response["Location"]


# --- Mode middleware ---------------------------------------------------------


def test_password_reset_404_in_client_mode(client, client_settings):
    assert client.get("/en/accounts/password-reset/").status_code == 404
    assert client.get("/de/accounts/password-reset/").status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/en/accounts/set-password/abc/",
        "/en/accounts/verify-email/abc/",
        "/en/accounts/profile/password/",
        "/en/accounts/users/1/welcome/",
        "/en/sso-admin/",
        "/sso/authorize/",
        "/sso/token/",
    ],
)
def test_provider_only_paths_404_in_client_mode(client, client_settings, admin_user, path):
    assert client.get(path).status_code == 404
    client.force_login(admin_user)
    assert client.get(path).status_code == 404


def test_sso_provider_404_in_client_mode(client, client_settings):
    assert client.get("/sso/.well-known/openid-configuration").status_code == 404
    assert client.get("/sso/.well-known/openid-configuration/").status_code == 404


def test_sso_provider_unchanged_in_provider_mode(client):
    assert client.get("/sso/.well-known/openid-configuration").status_code == 200
    assert client.get("/en/accounts/password-reset/").status_code == 200


def test_admin_requires_stepup_in_client_mode(client, client_settings, admin_user):
    client.force_login(admin_user)
    response = client.get("/en/admin/")
    assert response.status_code == 302
    assert response["Location"] == "/oidc/authenticate/?stepup=1&next=%2Fen%2Fadmin%2F"


def test_admin_with_fresh_mfa_passes_middleware(client, client_settings, admin_user):
    client.force_login(admin_user)
    session = client.session
    mfa.mark_emergency_mfa(session)
    session.save()
    assert client.get("/en/admin/").status_code == 200


def test_admin_not_stepped_up_in_provider_mode(client, admin_user):
    client.force_login(admin_user)
    assert client.get("/en/admin/").status_code == 200


# --- mfa helpers -------------------------------------------------------------


def test_store_login_claims_requires_mfa_in_amr():
    session = {}
    mfa.store_login_claims(
        session, {"acr": "urn:oe5xrx:mfa", "amr": ["pwd"], "mfa_time": 1, "auth_time": 2}
    )
    assert session["sso_mfa_at"] is None
    assert session["oidc_auth_time"] == 2


def test_mfa_fresh_window():
    now = 1_000_000.0
    assert mfa.mfa_fresh({"sso_mfa_at": now - 12 * 3600}, now=now)
    assert not mfa.mfa_fresh({"sso_mfa_at": now - 12 * 3600 - 1}, now=now)
    assert mfa.mfa_fresh({"sso_mfa_at": now + 60}, now=now)
    assert not mfa.mfa_fresh({"sso_mfa_at": now + 61}, now=now)


@pytest.mark.parametrize("value", [None, "", "abc", "123", [1], {}, True, float("nan")])
def test_mfa_fresh_tolerates_garbage(value):
    assert mfa.mfa_fresh({"sso_mfa_at": value}) is False
    assert mfa.mfa_fresh({}) is False


def test_mark_emergency_mfa_is_fresh():
    session = {}
    mfa.mark_emergency_mfa(session)
    assert mfa.mfa_fresh(session)


def test_callback_switching_user_keeps_new_login_state(client, client_settings, member_user):
    """auth.login flushes the session of a previously logged-in other user;
    the new login's ID token and MFA claims must survive that."""
    other = User.objects.create_user(username="OE0OLD", password="x")
    client.force_login(other)
    mfa_time = int(time.time()) - 30
    response = login_via_callback(
        client,
        member_claims(
            member_user.pk,
            locale="en",
            acr="urn:oe5xrx:mfa",
            amr=["mfa", "otp"],
            mfa_time=mfa_time,
        ),
        query="next=/en/stations/",
    )
    assert response["Location"] == "/en/stations/"
    session = client.session
    assert session["_auth_user_id"] == str(member_user.pk)
    assert session["oidc_id_token"]
    assert session["sso_mfa_at"] == mfa_time


def test_callback_after_terminated_session_keeps_new_login_state(
    client, client_settings, member_user
):
    """Old session invalidated by an epoch bump (lazy user evaluation flushes it)."""
    from django.db.models import F

    client.force_login(member_user)
    User.objects.filter(pk=member_user.pk).update(session_epoch=F("session_epoch") + 1)
    login_via_callback(
        client,
        member_claims(
            member_user.pk,
            locale="en",
            acr="urn:oe5xrx:mfa",
            amr=["mfa", "otp"],
            mfa_time=int(time.time()),
        ),
    )
    session = client.session
    assert session["_auth_user_id"] == str(member_user.pk)
    assert session["oidc_id_token"]
    assert mfa.mfa_fresh(session)


def test_backend_ignores_password_credentials(client_settings, member_user):
    """Django's ``authenticate`` hands password attempts to every backend; the
    OIDC backend must never run a code exchange for them, even with a
    ``code``/``state`` in the query string."""
    from unittest import mock

    from django.test import RequestFactory

    from apps.accounts.oidc.backends import OidcBackend

    request = RequestFactory().get("/api/v1/x/", {"code": "x", "state": "y"})
    with mock.patch("mozilla_django_oidc.auth.requests.post") as post:
        assert (
            OidcBackend().authenticate(request, username="member", password="testpass123") is None
        )
    post.assert_not_called()


# --- Review fix round 1 -------------------------------------------------------


def _failed_callback(client):
    from unittest import mock

    import requests

    _, state, _ = start_login(client)
    with mock.patch(
        "mozilla_django_oidc.auth.requests.post", side_effect=requests.ConnectionError("down")
    ):
        return client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})


def test_failed_callbacks_never_lock_out_oidc_logins(client, client_settings, member_user):
    """Failed callbacks carry no username: axes must neither count nor block them."""
    from axes.models import AccessAttempt

    for _ in range(client_settings.AXES_FAILURE_LIMIT + 1):
        response = _failed_callback(client)
        assert response["Location"] == "/en/accounts/login/?failed=1"
    assert not AccessAttempt.objects.exists()
    response = login_via_callback(client, member_claims(member_user.pk, locale="en"))
    assert response.status_code == 302
    assert client.session["_auth_user_id"] == str(member_user.pk)


def test_password_login_lockout_still_works_in_provider_mode(client, settings, member_user):
    settings.AXES_FAILURE_LIMIT = 3
    url = "/en/accounts/login/"
    for _ in range(3):
        client.post(url, {"username": member_user.username, "password": "wrong"})
    response = client.post(url, {"username": member_user.username, "password": "wrong"})
    assert response.status_code == 429


def test_axes_whitelist_only_for_the_oidc_callback(rf):
    from apps.accounts.axes import is_oidc_callback_request

    assert is_oidc_callback_request(rf.get("/oidc/callback/"), None)
    assert is_oidc_callback_request(rf.get("/oidc//callback"), {"username": None})
    assert not is_oidc_callback_request(rf.post("/en/accounts/login/"), {"username": "X"})
    assert not is_oidc_callback_request(rf.get("/oidc/callback/x/"), None)


def test_stepup_by_same_user_rotates_session_key(client, client_settings, member_user):
    client.force_login(member_user)
    old_key = client.session.session_key
    response = login_via_callback(
        client,
        member_claims(
            member_user.pk,
            locale="en",
            acr="urn:oe5xrx:mfa",
            amr=["mfa", "otp"],
            mfa_time=int(time.time()) - 10,
        ),
        query="stepup=1&next=/en/admin/",
    )
    assert response["Location"] == "/en/admin/"
    assert client.session.session_key != old_key
    assert client.session["_auth_user_id"] == str(member_user.pk)
    assert client.session["sso_mfa_at"]


def test_callback_reload_after_state_consumed_ends_at_failure_url(
    client, client_settings, member_user
):
    _, state, nonce = start_login(client)
    from tests.oidc_helpers import build_id_token, idp

    with idp(
        lambda n: build_id_token(member_claims(member_user.pk, locale="en"), nonce=n)
    ) as post:
        post.holder["nonce"] = nonce
        first = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
        assert first.status_code == 302
        again = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert again.status_code == 302
    assert again["Location"] == "/en/accounts/login/?failed=1"


def test_callback_unknown_state_ends_at_failure_url(client, client_settings):
    start_login(client)
    response = client.get("/oidc/callback/", {"code": "c", "state": "never-issued", "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_token_request_uses_pkce_verifier_and_basic_auth(client, client_settings, member_user):
    posts = []
    login_via_callback(client, member_claims(member_user.pk, locale="en"), token_post=posts)
    (post,) = posts
    kwargs = post.call_args.kwargs
    assert kwargs["data"]["code_verifier"]
    assert kwargs["data"]["grant_type"] == "authorization_code"
    auth = kwargs["auth"]
    assert (auth.username, auth.password) == (CLIENT_ID, "test-client-secret")


def test_admin_post_without_mfa_steps_up_and_returns_to_the_dashboard(
    client, client_settings, admin_user
):
    client.force_login(admin_user)
    response = client.post("/en/admin/login/?next=/en/admin/", {"a": "b"})
    assert response.status_code == 302
    assert response["Location"] == "/oidc/authenticate/?stepup=1&next=%2Fen%2F"


@pytest.mark.parametrize("exc", [KeyError("kid"), ValueError("no keys")])
def test_jwk_lookup_errors_are_failed_logins(client, client_settings, member_user, exc):
    from unittest import mock

    from tests.oidc_helpers import build_id_token

    _, state, nonce = start_login(client)
    token = build_id_token(member_claims(member_user.pk), nonce=nonce)
    with (
        mock.patch("mozilla_django_oidc.auth.requests.post") as post,
        mock.patch(
            "apps.accounts.oidc.backends.OidcBackend.retrieve_matching_jwk", side_effect=exc
        ),
    ):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"access_token": "a", "id_token": token}
        response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response.status_code == 302
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session


def test_anonymous_init_session_is_short_lived(client, client_settings):
    start_login(client)
    assert 0 < client.session.get_expiry_age() <= 600


def test_login_resets_session_to_default_age(client, client_settings, member_user):
    login_via_callback(client, member_claims(member_user.pk))
    assert client.session.get_expiry_age() > 600
    assert abs(client.session.get_expiry_age() - client_settings.SESSION_COOKIE_AGE) < 60


# --- Callback hardening (review round 2) -------------------------------------


def test_error_callback_with_unknown_state_does_not_log_out(client, client_settings, member_user):
    client.force_login(member_user)
    response = client.get(
        "/oidc/callback/", {"error": "access_denied", "state": "bogus", "iss": ISSUER}
    )
    assert response.status_code == 302
    assert response["Location"] != "/en/accounts/login/?failed=1"
    assert client.session["_auth_user_id"] == str(member_user.pk)


def test_error_callback_without_state_does_not_log_out(client, client_settings, member_user):
    client.force_login(member_user)
    client.get("/oidc/callback/", {"error": "access_denied", "iss": ISSUER})
    assert client.session["_auth_user_id"] == str(member_user.pk)


def test_error_callback_anonymous_goes_to_failure(client, client_settings):
    _, state, _ = start_login(client)
    response = client.get(
        "/oidc/callback/", {"error": "access_denied", "state": state, "iss": ISSUER}
    )
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert state not in client.session.get("oidc_states", {})


def test_cancelled_stepup_keeps_session_and_shows_failed_page(client, client_settings, admin_user):
    client.force_login(admin_user)
    _, state, _ = start_login(client, "stepup=1")
    response = client.get(
        "/oidc/callback/", {"error": "access_denied", "state": state, "iss": ISSUER}
    )
    assert response["Location"] == "/en/accounts/stepup-failed/"
    assert client.session["_auth_user_id"] == str(admin_user.pk)
    assert "sso_stepup_pending" not in client.session
    assert state not in client.session.get("oidc_states", {})


def test_known_error_state_for_logged_in_user_redirects_to_dashboard(
    client, client_settings, member_user
):
    client.force_login(member_user)
    _, state, _ = start_login(client)
    response = client.get(
        "/oidc/callback/", {"error": "access_denied", "state": state, "iss": ISSUER}
    )
    assert response.status_code == 302
    assert "failed" not in response["Location"]
    assert client.session["_auth_user_id"] == str(member_user.pk)


@pytest.mark.parametrize("iss", [None, "https://evil.example.org/sso"])
def test_callback_requires_matching_iss(client, client_settings, member_user, iss, caplog):
    posts = []
    response = login_via_callback(client, member_claims(member_user.pk), iss=iss, token_post=posts)
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session
    posts[0].assert_not_called()
    assert "iss" in caplog.text


def test_error_callback_with_wrong_iss_is_ignored(client, client_settings, member_user):
    client.force_login(member_user)
    _, state, _ = start_login(client)
    client.get("/oidc/callback/", {"error": "x", "state": state, "iss": "https://evil/"})
    assert client.session["_auth_user_id"] == str(member_user.pk)
    assert state in client.session["oidc_states"]  # untouched


def test_free_failures_never_throttle_a_valid_login(client, client_settings, member_user):
    """Bad iss / unknown state / error responses cost nothing and block nothing."""
    from apps.accounts.oidc.views import CALLBACK_LIMIT

    for i in range(CALLBACK_LIMIT + 5):
        client.get("/oidc/callback/", {"code": "c", "state": "x", "iss": ISSUER})
        client.get("/oidc/callback/", {"code": "c", "state": "x", "iss": "https://evil/"})
        client.get("/oidc/callback/", {"error": "x", "state": "x", "iss": ISSUER})
    response = login_via_callback(client, member_claims(member_user.pk))
    assert response["Location"] != "/en/accounts/login/?failed=1"
    assert client.session["_auth_user_id"] == str(member_user.pk)


def test_token_exchanges_are_throttled_before_contacting_the_idp(client, client_settings):
    from unittest import mock

    import requests

    from apps.accounts.oidc.views import CALLBACK_LIMIT

    with mock.patch(
        "mozilla_django_oidc.auth.requests.post", side_effect=requests.ConnectionError("down")
    ) as post:
        for _i in range(CALLBACK_LIMIT + 1):
            _, state, _n = start_login(client)
            response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
            assert response["Location"] == "/en/accounts/login/?failed=1"
        assert post.call_count == CALLBACK_LIMIT


def test_successful_logins_never_count_towards_throttle(client, client_settings, member_user):
    from apps.accounts.oidc.views import CALLBACK_LIMIT

    for _ in range(CALLBACK_LIMIT + 5):
        response = login_via_callback(client, member_claims(member_user.pk))
        assert response["Location"] != "/en/accounts/login/?failed=1"
        client.logout()


def test_exchange_throttle_is_shared_within_an_ipv6_64(client, client_settings, settings, caplog):
    from unittest import mock

    import requests

    from apps.accounts.oidc.views import CALLBACK_LIMIT

    settings.CLIENT_IP_HEADER = "X-Real-IP"
    with mock.patch(
        "mozilla_django_oidc.auth.requests.post", side_effect=requests.ConnectionError("down")
    ) as post:
        for i in range(CALLBACK_LIMIT + 1):
            _, state, _n = start_login(client)
            client.get(
                "/oidc/callback/",
                {"code": "c", "state": state, "iss": ISSUER},
                headers={"X-Real-IP": f"2001:db8:1:2::{i + 1:x}"},
            )
        assert post.call_count == CALLBACK_LIMIT
    assert "throttled" in caplog.text


def test_stepup_login_failure_on_code_path_goes_to_login_failed(
    client, client_settings, member_user
):
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    response = login_via_callback(
        client,
        member_claims(member_user.pk),
        query="stepup=1&next=/en/admin/",
        token_kwargs={"key": other},
    )
    # Login itself failed: not a "set up a second factor" situation.
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "sso_stepup_pending" not in client.session


def test_login_cleans_overlong_names_and_bad_groups(client, client_settings, member_user):
    claims = member_claims(
        member_user.pk,
        given_name="G" * 400,
        family_name="F" * 400,
        email="e" * 300 + "@example.org",
        groups="member",  # not a list of strings: treated as no groups on login
    )
    response = login_via_callback(client, claims)
    assert response.status_code == 302
    assert response["Location"] != "/en/accounts/login/?failed=1"
    member_user.refresh_from_db()
    assert member_user.first_name == "G" * 150
    assert member_user.last_name == "F" * 150
    assert member_user.email == ""
    assert member_user.oidc_groups == []
    assert client.session["_auth_user_id"] == str(member_user.pk)


RETRY_URL = "/en/accounts/stepup-failed/?retry=1"
GUARDED_NEXT = "/en/deployments/create/"


def _fail_token_endpoint(client, state):
    from unittest import mock

    import requests

    with mock.patch(
        "mozilla_django_oidc.auth.requests.post", side_effect=requests.ConnectionError("down")
    ):
        return client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})


def test_stepup_token_endpoint_failure_shows_retry_page_not_guarded_next(
    client, client_settings, admin_user
):
    client.force_login(admin_user)
    _, state, _n = start_login(client, f"stepup=1&next={GUARDED_NEXT}")
    response = _fail_token_endpoint(client, state)
    # Never back to the guarded page (it would step up again: redirect loop).
    assert response["Location"] == RETRY_URL
    assert client.session["_auth_user_id"] == str(admin_user.pk)
    assert "sso_stepup_pending" not in client.session
    page = client.get(RETRY_URL, follow=True)
    assert len(page.redirect_chain) == 0
    html = page.content.decode()
    assert "Confirming your second factor failed" in html
    assert "Try again" in html
    assert "/oidc/authenticate/?stepup=1&amp;next=%2Fen%2Fdeployments%2Fcreate%2F" in html


def test_stepup_error_other_than_access_denied_shows_retry_page(
    client, client_settings, admin_user
):
    client.force_login(admin_user)
    _, state, _ = start_login(client, f"stepup=1&next={GUARDED_NEXT}")
    response = client.get(
        "/oidc/callback/", {"error": "server_error", "state": state, "iss": ISSUER}
    )
    assert response["Location"] == RETRY_URL
    assert "sso_stepup_pending" not in client.session
    html = client.get(RETRY_URL).content.decode()
    assert "Confirming your second factor failed" in html
    assert "Set it up in the club app" not in html


def test_stepup_access_denied_keeps_setup_text(client, client_settings, admin_user):
    client.force_login(admin_user)
    _, state, _ = start_login(client, f"stepup=1&next={GUARDED_NEXT}")
    response = client.get(
        "/oidc/callback/", {"error": "access_denied", "state": state, "iss": ISSUER}
    )
    assert response["Location"] == "/en/accounts/stepup-failed/"
    html = client.get(response["Location"]).content.decode()
    assert "Set it up in the club app" in html
    assert "Confirming your second factor failed" not in html


def test_stepup_failure_for_anonymous_goes_to_login_failed(client, client_settings, member_user):
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    response = login_via_callback(
        client, member_claims(member_user.pk), query="stepup=1", token_kwargs={"key": other}
    )
    assert response["Location"] == "/en/accounts/login/?failed=1"


def test_stepup_failure_without_next_shows_retry_page(client, client_settings, member_user):
    client.force_login(member_user)
    _, state, _n = start_login(client, "stepup=1")
    response = _fail_token_endpoint(client, state)
    assert response["Location"] == RETRY_URL
    html = client.get(RETRY_URL).content.decode()
    assert "Confirming your second factor failed" in html


def test_two_logins_fetch_the_jwks_once(client, client_settings, member_user, real_jwks):
    from unittest import mock

    from tests.oidc_helpers import build_id_token

    for _ in range(2):
        _, state, nonce = start_login(client)
        token = build_id_token(member_claims(member_user.pk), nonce=nonce)
        with mock.patch("mozilla_django_oidc.auth.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"access_token": "a", "id_token": token}
            response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
        assert response.status_code == 302
        assert client.session["_auth_user_id"] == str(member_user.pk)
        client.logout()
    assert real_jwks["opener"].open.call_count == 1


def test_unknown_kid_is_a_failed_login(client, client_settings, member_user, real_jwks):
    from unittest import mock

    from tests.oidc_helpers import build_id_token

    _, state, nonce = start_login(client)
    token = build_id_token(member_claims(member_user.pk), nonce=nonce, kid="other")
    with mock.patch("mozilla_django_oidc.auth.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"access_token": "a", "id_token": token}
        response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session


def test_unreachable_jwks_is_a_failed_login(client, client_settings, member_user, real_jwks):
    from unittest import mock

    from tests.oidc_helpers import build_id_token

    real_jwks["error"] = OSError("down")
    _, state, nonce = start_login(client)
    token = build_id_token(member_claims(member_user.pk), nonce=nonce)
    with mock.patch("mozilla_django_oidc.auth.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"access_token": "a", "id_token": token}
        response = client.get("/oidc/callback/", {"code": "c", "state": state, "iss": ISSUER})
    assert response["Location"] == "/en/accounts/login/?failed=1"
    assert "_auth_user_id" not in client.session
