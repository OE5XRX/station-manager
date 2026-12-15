"""Authentication backend for the SSO client mode (login at the club app)."""

import logging

import jwt
import requests
from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.core.exceptions import SuspiciousOperation
from mozilla_django_oidc.auth import OIDCAuthenticationBackend

from apps.accounts.oidc.backchannel import jwks_client
from apps.accounts.oidc.mfa import store_login_claims
from apps.accounts.oidc.mode import is_client_mode
from apps.accounts.oidc.sync import (
    ACTIVE,
    apply_identity,
    clean_claims,
    find_user_by_sub,
    is_emergency_account,
)

logger = logging.getLogger(__name__)


class OidcBackend(OIDCAuthenticationBackend):
    """Authorization code flow (PKCE) against the club app.

    The claims are taken from the verified ID token (contract §1 puts them all
    there), so no userinfo round trip. Inactive in provider mode.
    """

    def authenticate(self, request, **kwargs):
        if not is_client_mode() or not settings.OIDC_RP_CLIENT_ID:
            return None
        # Django offers every credential set to every backend; only the
        # callback's ``nonce``/``code_verifier`` call is ours (never a code
        # exchange for a password attempt that happens to carry ``?code=``).
        if "username" in kwargs or "password" in kwargs or "nonce" not in kwargs:
            return None
        try:
            return super().authenticate(request, **kwargs)
        except (
            requests.RequestException,
            SuspiciousOperation,
            jwt.PyJWTError,
            KeyError,
            ValueError,
        ) as exc:
            # Token endpoint down, bad signature/nonce/issuer, expired token, a
            # JWK without ``kid`` / a JWKS without keys: a failed login, not a 500.
            logger.warning("oidc: login failed: %s", exc)
            return None

    def retrieve_matching_jwk(self, token):
        """Signing key from the shared, cached and rate-limited JWKS client.

        Upstream fetches the JWKS on every login. Unknown ``kid`` or an
        unreachable endpoint raise (``PyJWTError``/``SuspiciousOperation``),
        which ``authenticate`` turns into a failed login.
        """
        header = jwt.get_unverified_header(token)
        if header.get("alg") != self.OIDC_RP_SIGN_ALGO:
            raise SuspiciousOperation("ID token algorithm mismatch")
        return jwks_client().get_signing_key_from_jwt(token).key

    def verify_token(self, token, **kwargs):
        payload = super().verify_token(token, **kwargs)
        if payload.get("iss") != settings.SSO_ISSUER:
            raise SuspiciousOperation("ID token issuer mismatch")
        aud = payload.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if self.OIDC_RP_CLIENT_ID not in audiences:
            raise SuspiciousOperation("ID token audience mismatch")
        return payload

    def get_userinfo(self, access_token, id_token, payload):
        return payload

    def verify_claims(self, claims):
        return bool(claims.get("sub"))

    def get_or_create_user(self, access_token, id_token, payload):
        from apps.accounts.models import AccountAuditLog

        claims = self.get_userinfo(access_token, id_token, payload)
        if not self.verify_claims(claims):
            raise SuspiciousOperation("ID token without sub")
        existing = find_user_by_sub(claims["sub"])
        if existing is not None and existing.deleted_at is not None:
            logger.info("oidc: login refused for soft-deleted user %s", existing.pk)
            return None
        # The club app only issues tokens to active, unlocked members
        # (contract §1), so a locally inactive account is reactivated here
        # (a lost ``unlock`` push).
        user, _created = apply_identity(
            clean_claims(claims, lenient_groups=True), state=ACTIVE, source="login"
        )
        if user is None or not user.is_active or user.deleted_at is not None:
            return None
        store_login_claims(self.request.session, claims)
        AccountAuditLog.log(
            event_type=AccountAuditLog.EventType.SSO_LOGIN,
            actor=user,
            target_user=user,
            message="Signed in via SSO",
            details={
                "acr": self.request.session["oidc_acr"],
                "amr": self.request.session["oidc_amr"],
            },
        )
        return user

    def get_user(self, user_id):
        return self.UserModel.objects.filter(
            pk=user_id, is_active=True, deleted_at__isnull=True
        ).first()


class EmergencyModelBackend(ModelBackend):
    """Password backend: unchanged in provider mode, emergency account only in client mode.

    In client mode the club app is the only identity source; the one local
    password path is the emergency account. Because this sits in
    ``AUTHENTICATION_BACKENDS`` in place of ``ModelBackend``, it also closes
    ``/admin/login/`` for everyone else.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        user = super().authenticate(request, username=username, password=password, **kwargs)
        if user is None or not is_client_mode():
            return user
        return user if is_emergency_account(user) else None

    def get_user(self, user_id):
        user = super().get_user(user_id)
        if user is not None and is_client_mode() and not is_emergency_account(user):
            # Pre-cutover password sessions must not outlive the switch.
            return None
        return user
