"""Shared helpers for SSO client-mode tests (ID tokens, callback driving).

The ID token is signed with a throw-away RSA key; tests patch
``OidcBackend.retrieve_matching_jwk`` to hand out its public half, so the
real signature, nonce, issuer and audience checks run unchanged.
"""

import time
from contextlib import contextmanager
from functools import cache
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

CLIENT_ID = "station-manager-test"
CLIENT_SECRET = "test-client-secret"
KID = "test-kid"


def _issuer():
    from django.conf import settings

    return settings.SSO_ISSUER


@cache
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def client_mode(settings):
    """Switch ``settings`` (pytest-django fixture) to SSO client mode."""
    settings.SSO_MODE = "client"
    settings.OIDC_RP_CLIENT_ID = CLIENT_ID
    settings.OIDC_RP_CLIENT_SECRET = CLIENT_SECRET
    return settings


def build_id_token(claims: dict, *, nonce: str | None, key=None, **header) -> str:
    """Sign an ID token; ``iss``/``aud``/``iat``/``exp`` default to valid values."""
    from django.conf import settings

    now = int(time.time())
    payload = {
        "iss": settings.SSO_ISSUER,
        "aud": settings.OIDC_RP_CLIENT_ID,
        "iat": now,
        "exp": now + 300,
        "auth_time": now,
    }
    if nonce is not None:
        payload["nonce"] = nonce
    payload.update(claims)
    return jwt.encode(
        payload, key or signing_key(), algorithm="RS256", headers={"kid": KID, **header}
    )


def member_claims(sub, **extra) -> dict:
    claims = {
        "sub": str(sub),
        "preferred_username": "OE0TST",
        "name": "Test Member",
        "given_name": "Test",
        "family_name": "Member",
        "locale": "de",
        "email": "oe0tst@example.org",
        "email_verified": True,
        "groups": ["member"],
        "amr": ["pwd"],
        "acr": "urn:oe5xrx:basic",
    }
    claims.update(extra)
    return claims


def _token_response(id_token: str):
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = {
        "access_token": "access-token",
        "id_token": id_token,
        "token_type": "Bearer",
        "expires_in": 300,
    }
    return response


@contextmanager
def idp(id_token_factory):
    """Patch the token endpoint and JWKS lookup.

    ``id_token_factory(nonce) -> str`` builds the ID token once the nonce of
    the pending authorization request is known. Yields the ``requests.post``
    mock so tests can inspect the token request.
    """
    holder = {}

    def _post(url, data=None, **kwargs):
        return _token_response(id_token_factory(holder["nonce"]))

    with (
        mock.patch("mozilla_django_oidc.auth.requests.post", side_effect=_post) as post,
        mock.patch(
            "apps.accounts.oidc.backends.OidcBackend.retrieve_matching_jwk",
            return_value=signing_key().public_key(),
        ),
    ):
        post.holder = holder
        yield post


def start_login(client, query: str = ""):
    """GET the authentication init view; returns ``(response, state, nonce)``."""
    response = client.get("/oidc/authenticate/" + (f"?{query}" if query else ""))
    assert response.status_code == 302, response
    params = parse_qs(urlsplit(response["Location"]).query)
    return response, params["state"][0], params["nonce"][0]


def login_via_callback(
    client,
    claims: dict,
    *,
    query: str = "",
    token_kwargs=None,
    token_post: list | None = None,
    iss="default",
    **request_extra,
):
    """Run the whole code flow for ``claims``; returns the callback response.

    ``token_post`` (a list) receives the ``requests.post`` mock so tests can
    inspect the token request.
    """
    _, state, nonce = start_login(client, query)

    def factory(n):
        return build_id_token(claims, nonce=n, **(token_kwargs or {}))

    with idp(factory) as post:
        post.holder["nonce"] = nonce
        if token_post is not None:
            token_post.append(post)
        params = {"code": "auth-code", "state": state}
        if iss is not None:  # contract §1 / RFC 9207: every authorize response carries iss
            params["iss"] = _issuer() if iss == "default" else iss
        return client.get("/oidc/callback/", params, **request_extra)


PUSH_URL = "/oidc/provisioning/"


def push_payload(sub="1001", *, state="active", seq=1, action="update", event_id=None, **user):
    """A contract §2 push body (``user`` fields override the defaults)."""
    import uuid

    user_claims = {
        "sub": str(sub),
        "preferred_username": "OE0TST",
        "name": "Tëst Fünker",
        "given_name": "Tëst",
        "family_name": "Fünker",
        "email": "oe0tst@example.org",
        "email_verified": True,
        "locale": "de",
        "groups": ["member"],
        "state": state,
    }
    user_claims.update(user)
    return {
        "action": action,
        "event_id": event_id or str(uuid.uuid4()),
        "occurred_at": "2026-12-15T18:42:07.512345+00:00",
        "seq": seq,
        "user": user_claims,
        "version": 1,
    }


def signed_push(client, payload, *, secret, timestamp=None, raw_body=None, event=None):
    """POST ``payload`` to the provisioning endpoint, signed like the club app.

    ``raw_body`` (bytes) replaces the canonical serialisation (signature is
    computed over whatever is sent); ``event`` overrides ``X-Verein-Event``.
    """
    import hashlib
    import hmac
    import json
    import time

    body = raw_body
    if body is None:
        body = json.dumps(
            payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False
        ).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return client.post(
        PUSH_URL,
        data=body,
        content_type="application/json",
        HTTP_X_VEREIN_TIMESTAMP=ts,
        HTTP_X_VEREIN_EVENT=event
        if event is not None
        else str((payload or {}).get("event_id", "")),
        HTTP_X_VEREIN_SIGNATURE=f"sha256={digest}",
    )
