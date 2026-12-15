"""Back-channel logout receiver (contract §3)."""

import time
import uuid
from unittest import mock

import jwt
import pytest
from django.core.cache import cache

from apps.accounts.models import User
from tests.oidc_helpers import KID, client_mode, signing_key

URL = "/oidc/backchannel-logout/"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _setup(settings):
    client_mode(settings)
    cache.clear()
    with mock.patch(
        "apps.accounts.oidc.backchannel.jwks_client",
        return_value=mock.Mock(
            get_signing_key_from_jwt=mock.Mock(
                return_value=mock.Mock(key=signing_key().public_key())
            )
        ),
    ) as patched:
        yield patched


@pytest.fixture
def user(db):
    return User.objects.create_user(username="OE0TST", password="x", oidc_sub="1001")


def token(settings, key=None, algorithm="RS256", headers=None, **overrides):
    now = int(time.time())
    claims = {
        "iss": settings.SSO_ISSUER,
        "aud": settings.OIDC_RP_CLIENT_ID,
        "iat": now,
        "exp": now + 120,
        "jti": str(uuid.uuid4()),
        "sub": "1001",
        "events": {EVENT: {}},
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    hdr = {"kid": KID, "typ": "logout+jwt", **(headers or {})}
    return jwt.encode(claims, key or signing_key(), algorithm=algorithm, headers=hdr)


def post(client, tok):
    return client.post(URL, {"logout_token": tok})


def assert_400(resp):
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_request"}
    assert resp["Cache-Control"] == "no-store"


def test_valid_token_terminates_sessions(client, settings, user):
    epoch = user.session_epoch
    resp = post(client, token(settings))
    assert resp.status_code == 200
    user.refresh_from_db()
    assert user.session_epoch != epoch


def test_wrong_aud_400(client, settings, user):
    assert_400(post(client, token(settings, aud="other")))


def test_wrong_iss_400(client, settings, user):
    assert_400(post(client, token(settings, iss="https://evil.example.org")))


def test_expired_400(client, settings, user):
    old = int(time.time()) - 600
    assert_400(post(client, token(settings, iat=old, exp=old + 120)))


def test_iat_in_future_400(client, settings, user):
    future = int(time.time()) + 600
    assert_400(post(client, token(settings, iat=future, exp=future + 120)))


def test_missing_events_400(client, settings, user):
    assert_400(post(client, token(settings, events=None)))


def test_wrong_event_key_400(client, settings, user):
    assert_400(post(client, token(settings, events={"x": {}})))


def test_nonce_present_400(client, settings, user):
    assert_400(post(client, token(settings, nonce="n")))


def test_replayed_jti_400(client, settings, user):
    tok = token(settings)
    assert post(client, tok).status_code == 200
    assert_400(post(client, tok))


def test_invalid_token_does_not_burn_jti(client, settings, user):
    jti = str(uuid.uuid4())
    assert_400(post(client, token(settings, jti=jti, aud="other")))
    assert post(client, token(settings, jti=jti)).status_code == 200


def test_hs256_rejected_400(client, settings, user):
    assert_400(post(client, token(settings, key="s" * 40, algorithm="HS256")))


def test_wrong_typ_400(client, settings, user):
    assert_400(post(client, token(settings, headers={"typ": "JWT"})))


def test_bad_signature_400(client, settings, user):
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert_400(post(client, token(settings, key=other)))


def test_unknown_kid_400(client, settings, user, _setup):
    _setup.return_value.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientError("no kid")
    assert_400(post(client, token(settings)))


def test_missing_or_garbage_token_400(client):
    assert_400(client.post(URL, {}))
    assert_400(post(client, "garbage"))


def test_unknown_sub_200(client, settings, db):
    assert post(client, token(settings, sub="9999")).status_code == 200


def test_jwks_unreachable_503(client, settings, user, _setup):
    _setup.return_value.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientConnectionError("x")
    tok = token(settings)
    assert post(client, tok).status_code == 503
    # the sender's retry must not be treated as a replay
    _setup.return_value.get_signing_key_from_jwt.side_effect = None
    assert post(client, tok).status_code == 200


def test_get_not_allowed(client):
    assert client.get(URL).status_code == 405


def test_provider_mode_404(client, settings):
    settings.SSO_MODE = "provider"
    assert client.post(URL, {"logout_token": "x"}).status_code == 404
