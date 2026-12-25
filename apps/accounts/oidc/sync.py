"""Upsert a local user from the club app's claims (shared by push and login/JIT)."""

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.accounts.oidc.sessions import terminate_user_sessions
from apps.accounts.purge import clear_personal_data

ACTIVE = "active"
LOCKED = "locked"
LANGUAGES = {"de", "en"}
#: Fields whose values must never appear in audit details.
_PRIVATE_FIELDS = {"email", "first_name", "last_name"}


def _text(value, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def clean_claims(user: dict, *, lenient_groups: bool = False) -> dict | None:
    """Coerce identity fields so malformed profile data can never block a lock.

    Names are truncated to their column length, an over-long e-mail is dropped
    (``""``), non-string values become ``""``. ``groups`` must be a list of
    strings, otherwise ``None`` (the push answers 400); with ``lenient_groups``
    (login) they become ``[]`` instead.
    """
    groups = user.get("groups", [])
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        if not lenient_groups:
            return None
        groups = []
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


def is_emergency_account(user) -> bool:
    # SSO-linked users (oidc_sub set) are never the emergency account, even if
    # their callsign equals the emergency name: otherwise lock pushes would miss them.
    name = settings.EMERGENCY_ADMIN_USERNAME
    return bool(name) and user.oidc_sub is None and user.username == name


def find_user_by_sub(sub: str):
    """Locate the local user for ``sub`` (never the emergency account)."""
    from apps.accounts.models import User

    qs = User.objects.all()
    if transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update()
    sub = str(sub)
    candidates = [qs.filter(oidc_sub=sub)]
    if sub.isascii() and sub.isdigit() and str(int(sub)) == sub:
        candidates.append(qs.filter(pk=int(sub), oidc_sub__isnull=True))
    for candidate in candidates:
        for user in candidate:
            if not is_emergency_account(user):
                return user
    return None


def club_membership_level(user) -> str:
    """Level without a technical role: derived from the club membership only."""
    from apps.accounts.models import User

    return User.MembershipLevel.MEMBER if user.is_club_member else User.MembershipLevel.APPLICANT


def membership_level_for(user) -> str:
    """Technical roles (staff/admin) stay local; otherwise derived from club membership."""
    from apps.accounts.models import User

    if user.membership_level in (User.MembershipLevel.STAFF, User.MembershipLevel.ADMIN):
        return user.membership_level
    return club_membership_level(user)


def _free_username(username: str, sub: str, user) -> str:
    from apps.accounts.models import User

    clash = User.objects.filter(username=username, deleted_at__isnull=True)
    if user is not None and user.pk:
        clash = clash.exclude(pk=user.pk)
    emergency = settings.EMERGENCY_ADMIN_USERNAME
    if clash.exists() or (emergency and username.lower() == emergency.lower()):
        return f"{username}-{sub}"[:150]
    return username


def apply_identity(claims: dict, *, state: str, source: str, seq: int | None = None):
    """Upsert by ``sub``; returns ``(user, created)``. ``state`` is authoritative.

    With ``seq`` given, an existing user whose stored ``oidc_seq`` is already
    ``>= seq`` is returned untouched (the caller treats that as stale); this
    also guards the concurrent-create retry below.
    """
    from apps.accounts.models import AccountAuditLog, User

    sub = str(claims["sub"])
    with transaction.atomic():
        user = find_user_by_sub(sub)
        created = False
        if user is not None and seq is not None and seq <= user.oidc_seq:
            return user, False
        if user is None:
            if state != ACTIVE:
                return None, False
            user = User(oidc_sub=sub)
            user.set_unusable_password()
            created = True

        was_active = user.is_active
        before = {} if created else _snapshot(user)

        groups = sorted(claims.get("groups") or [])
        preferred = claims.get("preferred_username") or ""
        email = claims.get("email") or ""
        # Anonymised accounts arrive as state "inactive" with every personal field
        # empty (contract §2); no separate marker exists, so detect it that way.
        anonymised = state == "inactive" and not preferred and not email

        # An account emptied by the retention job stays empty until the club
        # reactivates it (an "active" push refills it; save() clears the markers).
        # A soft-deleted account stays inactive even then (deleted_at guard below),
        # so it must not be refilled either — the retention job would never see it again.
        reactivated = state == ACTIVE and user.deleted_at is None
        keep_purged = not created and user.personal_data_purged_at and not reactivated

        user.oidc_sub = sub
        if anonymised and not created:
            clear_personal_data(user)
        elif keep_purged:
            groups = []
        else:
            if preferred:
                user.username = _free_username(preferred, sub, user)
            user.first_name = claims.get("given_name") or ""
            user.last_name = claims.get("family_name") or ""
            user.email = email
        locale = claims.get("locale")
        if locale in LANGUAGES:
            user.language = locale
        user.oidc_groups = groups
        user.is_club_member = "member" in groups
        user.membership_level = membership_level_for(user)
        user.is_active = state == ACTIVE and user.deleted_at is None
        user.sso_locked = state == LOCKED
        if created:
            try:
                with transaction.atomic():
                    user.save()
            except IntegrityError:
                # Concurrent creation of the same sub: update the winner instead.
                if find_user_by_sub(sub) is None:
                    raise
                return apply_identity(claims, state=state, source=source, seq=seq)
        else:
            user.save()

        if created:
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.SSO_PROVISIONED,
                target_user=user,
                message=f"Account provisioned via SSO ({source})",
                details={"source": source, "state": state},
            )
            return user, True

        after = _snapshot(user)
        changed = sorted(k for k in after if after[k] != before[k])
        changes = {
            k: ("changed" if k in _PRIVATE_FIELDS else {"from": before[k], "to": after[k]})
            for k in changed
            if k != "is_active"
        }
        if anonymised and "username" in changes:
            changes["username"] = "changed"
        if changes:
            AccountAuditLog.log(
                event_type=AccountAuditLog.EventType.SSO_SYNCED,
                target_user=user,
                message=f"Account synced via SSO ({source})",
                details={"source": source, "state": state, "changes": changes},
            )
        if was_active != user.is_active:
            verb = "activated" if user.is_active else "deactivated"
            AccountAuditLog.log(
                event_type=(
                    AccountAuditLog.EventType.USER_ACTIVATED
                    if user.is_active
                    else AccountAuditLog.EventType.USER_DEACTIVATED
                ),
                target_user=user,
                message=f"Account {verb} via SSO ({source})",
                details={"source": source, "state": state},
            )
        if state != ACTIVE or (was_active and not user.is_active):
            terminate_user_sessions(user, reason=f"sso:{state}")
        return user, False


def _snapshot(user) -> dict:
    return {
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": user.email,
        "language": user.language,
        "oidc_groups": list(user.oidc_groups),
        "membership_level": user.membership_level,
        "is_active": user.is_active,
        "sso_locked": user.sso_locked,
    }
