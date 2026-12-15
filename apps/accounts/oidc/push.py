"""Receiver for the club app's HMAC-signed provisioning pushes (contract §2)."""

import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.accounts.oidc.sync import apply_identity, find_user_by_sub
from apps.accounts.oidc.views import ClientModeOnlyMixin

logger = logging.getLogger(__name__)

MAX_SKEW = 300
MAX_BODY = 64 * 1024
#: Contract requires remembering event ids for >= 24 h.
EVENT_RETENTION = timedelta(days=7)
STATES = {"active", "locked", "inactive"}


def verify_push(body: bytes, headers, secret: str, *, now: float) -> tuple[int, dict | None]:
    """Check signature, timestamp, version and event header; returns ``(status, payload)``."""
    timestamp = headers.get("X-Verein-Timestamp", "")
    signature = headers.get("X-Verein-Signature", "")
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature.encode(), f"sha256={expected}".encode()):
        return 401, None
    try:
        skew = abs(now - int(timestamp))
    except ValueError:
        return 400, None
    if skew > MAX_SKEW:
        return 408, None
    try:
        payload = json.loads(body)
    except ValueError:
        return 400, None
    if not isinstance(payload, dict):
        return 400, None
    if payload.get("version") != 1 or payload.get("event_id") != headers.get("X-Verein-Event"):
        return 400, None
    return 200, payload


def _reject(status: int, reason: str) -> HttpResponse:
    logger.warning("sso push rejected: status=%s reason=%s", status, reason)
    return HttpResponse(status=status)


def _text(value, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _clean_claims(user: dict) -> dict | None:
    """Coerce identity fields so malformed profile data can never block a lock.

    Names are truncated to their column length, an over-long e-mail is dropped
    (``""``), non-string values become ``""``. ``groups`` must be a list of
    strings, otherwise ``None`` (the caller answers 400).
    """
    groups = user.get("groups", [])
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        return None
    email = user.get("email")
    return {
        "sub": user["sub"],
        "preferred_username": _text(user.get("preferred_username"), 150),
        "given_name": _text(user.get("given_name"), 150),
        "family_name": _text(user.get("family_name"), 150),
        "email": email if isinstance(email, str) and len(email) <= 254 else "",
        "locale": user.get("locale") if isinstance(user.get("locale"), str) else None,
        "groups": groups,
    }


def _parse(payload: dict):
    """Validated ``(event_id, seq, user_claims, action)`` or ``None``."""
    try:
        event_id = uuid.UUID(str(payload.get("event_id")))
    except ValueError:
        return None
    seq = payload.get("seq")
    user = payload.get("user")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0 or seq >= 2**63:
        return None
    if not isinstance(user, dict) or user.get("state") not in STATES:
        return None
    sub = user.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 64:
        return None
    user = _clean_claims(user)
    if user is None:
        return None
    user["state"] = payload["user"]["state"]
    action = payload.get("action")
    action = action[:16] if isinstance(action, str) else ""
    return event_id, seq, user, action


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class ProvisioningPushView(ClientModeOnlyMixin, View):
    permission_exempt = "sso push: HMAC"
    http_method_names = ["post", "options"]

    def post(self, request):
        from apps.accounts.models import ProvisioningEvent

        secret = settings.SSO_PROVISIONING_SECRET
        if not secret:
            return _reject(503, "secret not configured")
        length = request.META.get("CONTENT_LENGTH")
        if length and length.isdigit() and int(length) > MAX_BODY:
            return _reject(413, "body too large")
        body = request.body
        if len(body) > MAX_BODY:
            return _reject(413, "body too large")

        status, payload = verify_push(body, request.headers, secret, now=time.time())
        if status != 200:
            return _reject(status, "verification failed")
        parsed = _parse(payload)
        if parsed is None:
            return _reject(400, "invalid payload")
        event_id, seq, claims, action = parsed
        sub, state = claims["sub"], claims["state"]

        with transaction.atomic():
            try:
                with transaction.atomic():
                    event = ProvisioningEvent.objects.create(
                        event_id=event_id,
                        sub=sub,
                        seq=seq,
                        action=action,
                        outcome=ProvisioningEvent.Outcome.APPLIED,
                    )
            except IntegrityError:
                return HttpResponse(status=200)  # duplicate event: already processed

            user = find_user_by_sub(sub)
            if user is not None:
                stale = seq <= user.oidc_seq
            else:
                # No account yet: remember seqs of earlier (e.g. locked) pushes.
                stale = (
                    ProvisioningEvent.objects.filter(sub=sub, seq__gte=seq)
                    .exclude(event_id=event_id)
                    .exists()
                )
            if stale:
                outcome = ProvisioningEvent.Outcome.STALE
            else:
                user, created = apply_identity(claims, state=state, source="push", seq=seq)
                if user is None:
                    outcome = ProvisioningEvent.Outcome.IGNORED
                elif not created and user.oidc_seq >= seq:
                    # Lost a concurrent-create race against a newer push.
                    outcome = ProvisioningEvent.Outcome.STALE
                else:
                    user.oidc_seq = max(user.oidc_seq, seq)
                    user.save(update_fields=["oidc_seq"])
                    outcome = ProvisioningEvent.Outcome.APPLIED
            if outcome != event.outcome:
                event.outcome = outcome
                event.save(update_fields=["outcome"])
            ProvisioningEvent.objects.filter(
                received_at__lt=timezone.now() - EVENT_RETENTION
            ).delete()
        return HttpResponse(status=200)
