"""Back-channel logout receiver (contract §3)."""

import time
import uuid
from unittest import mock

import jwt
import pytest
from django.core.cache import cache

from apps.accounts.models import AccountAuditLog, User
from tests.oidc_helpers import KID, client_mode, signing_key

URL = "/oidc/backchannel-logout/"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _setup(settings, request):
    client_mode(settings)
    cache.clear()
    if "real_jwks" in request.fixturenames:
        yield None
        return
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


def test_valid_token_writes_audit_reason(client, settings, user):
    post(client, token(settings))
    log = AccountAuditLog.objects.get(event_type=AccountAuditLog.EventType.SESSIONS_TERMINATED)
    assert log.details["reason"] == "sso:backchannel_logout"


def test_unknown_sub_no_termination_no_audit(client, settings, user):
    epoch = user.session_epoch
    assert post(client, token(settings, sub="9999")).status_code == 200
    user.refresh_from_db()
    assert user.session_epoch == epoch
    assert not AccountAuditLog.objects.filter(
        event_type=AccountAuditLog.EventType.SESSIONS_TERMINATED
    ).exists()


@pytest.mark.parametrize("claim", ["sub", "jti"])
def test_missing_sub_or_jti_400(client, settings, user, claim):
    assert_400(post(client, token(settings, **{claim: None})))


def test_non_string_sub_400(client, settings, user):
    assert_400(post(client, token(settings, sub=1001)))


def test_oversized_token_400(client):
    assert_400(post(client, "a" * (16 * 1024 + 1)))


def test_termination_failure_frees_jti(client, settings, user):
    tok = token(settings)
    with mock.patch(
        "apps.accounts.oidc.backchannel.terminate_user_sessions", side_effect=RuntimeError("boom")
    ):
        with pytest.raises(RuntimeError):
            post(client, tok)
    assert post(client, tok).status_code == 200


# --- real PyJWKClient wiring (only the HTTP layer is faked) -------------------


@pytest.fixture
def real_jwks(settings):
    from jwt.algorithms import RSAAlgorithm

    from apps.accounts.oidc import backchannel

    settings.OIDC_OP_JWKS_ENDPOINT = "https://sso.example.org/sso/.well-known/jwks.json"
    backchannel._client_for.cache_clear()
    jwk = RSAAlgorithm.to_jwk(signing_key().public_key(), as_dict=True)
    jwk.update(kid=KID, use="sig", alg="RS256")
    state = {"keys": {"keys": [jwk]}, "error": None}
    opener = mock.MagicMock()
    opener.open.return_value.__enter__.return_value = object()

    def load(_response):
        if state["error"]:
            raise state["error"]
        return state["keys"]

    with (
        mock.patch("jwt.jwks_client.urllib.request.build_opener", return_value=opener),
        mock.patch("jwt.jwks_client.json.load", side_effect=load),
    ):
        state["opener"] = opener
        yield state
    backchannel._client_for.cache_clear()


def test_wiring_valid_token_and_known_kid_uses_cache(client, settings, user, real_jwks):
    assert post(client, token(settings)).status_code == 200
    assert post(client, token(settings)).status_code == 200
    assert real_jwks["opener"].open.call_count == 1


def test_wiring_jwks_fetch_sends_own_user_agent(client, settings, user, real_jwks):
    from apps.accounts.oidc.backchannel import USER_AGENT

    assert post(client, token(settings)).status_code == 200
    request = real_jwks["opener"].open.call_args.args[0]
    assert request.get_header("User-agent") == USER_AGENT


def test_wiring_unknown_kid_after_fresh_fetch_is_400(client, settings, user, real_jwks):
    # The JWKS was fetched during this very request: the kid really is unknown.
    assert_400(post(client, token(settings, headers={"kid": "nope-1"})))
    assert real_jwks["opener"].open.call_count == 1


def test_wiring_unknown_kid_within_cooldown_is_503_one_fetch(client, settings, user, real_jwks):
    assert post(client, token(settings)).status_code == 200  # initial fetch
    for kid in ("nope-1", "nope-2", "nope-3"):
        # refresh skipped by the cooldown: possibly a rotated key, sender must retry
        assert post(client, token(settings, headers={"kid": kid})).status_code == 503
    assert real_jwks["opener"].open.call_count == 1
    assert post(client, token(settings)).status_code == 200
    assert real_jwks["opener"].open.call_count == 1


def test_wiring_garbage_jwks_503_and_backoff(client, settings, user, real_jwks):
    import json

    real_jwks["error"] = json.JSONDecodeError("bad", "x", 0)
    assert post(client, token(settings)).status_code == 503
    assert post(client, token(settings)).status_code == 503
    assert real_jwks["opener"].open.call_count == 1


def test_wiring_non_object_jwks_503(client, settings, user, real_jwks):
    real_jwks["keys"] = ["not", "an", "object"]
    assert post(client, token(settings)).status_code == 503


def test_jti_ttl_covers_exp_plus_leeway(client, settings, user):
    from apps.accounts.oidc import backchannel

    now = int(time.time())
    tok = token(settings, iat=now - 10, exp=now + 1000)
    with mock.patch.object(backchannel.cache, "add", wraps=backchannel.cache.add) as add:
        assert post(client, tok).status_code == 200
    ttl = add.call_args.args[2]
    assert 1000 + backchannel.LEEWAY - 5 <= ttl <= 1000 + backchannel.LEEWAY
