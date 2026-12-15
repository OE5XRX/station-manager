"""Second-factor freshness of a session (contract §1: ``acr``/``amr``/``mfa_time``).

The club app repeats the original ``mfa_time`` in refreshed ID tokens, so the
age check is ours: ``sso_mfa_at`` (unix seconds) must lie within
``settings.SSO_MFA_MAX_AGE``.
"""

import math
import time

from django.conf import settings

ACR_MFA = "urn:oe5xrx:mfa"
#: Tolerated clock skew for an ``sso_mfa_at`` in the future.
FUTURE_SKEW_S = 60


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def store_login_claims(session, payload: dict) -> None:
    """Remember the authentication context of the ID token in ``session``."""
    amr = payload.get("amr")
    amr = [str(a) for a in amr] if isinstance(amr, list) else []
    acr = payload.get("acr")
    session["oidc_amr"] = amr
    session["oidc_acr"] = acr if isinstance(acr, str) else None
    session["oidc_auth_time"] = _number(payload.get("auth_time"))
    mfa_at = None
    if acr == ACR_MFA and "mfa" in amr:
        mfa_at = _number(payload.get("mfa_time"))
    session["sso_mfa_at"] = mfa_at


def mark_emergency_mfa(session) -> None:
    """The emergency login counts as a fresh second factor."""
    session["sso_mfa_at"] = time.time()


def mfa_fresh(session, *, now=None) -> bool:
    """True iff the session's second factor is at most ``SSO_MFA_MAX_AGE`` old."""
    try:
        mfa_at = _number(session.get("sso_mfa_at"))
    except Exception:
        return False
    if mfa_at is None:
        return False
    now = time.time() if now is None else now
    age = now - mfa_at
    return -FUTURE_SKEW_S <= age <= settings.SSO_MFA_MAX_AGE
