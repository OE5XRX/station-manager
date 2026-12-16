"""Clearing an account's personal data (one list for every path).

Used by the SSO anonymisation push (``apps.accounts.oidc.sync``) and by the
retention step ``inactive_accounts_purged`` (``apps.audit.retention``). The row
itself stays, so foreign keys (audit trail, station history) keep pointing at it;
only the identifying content goes.
"""

import logging
import secrets

from django.db import transaction

logger = logging.getLogger(__name__)

#: Profile fields cleared together with names/e-mail (value = cleared value).
PROFILE_FIELDS = {
    "bio": "",
    "avatar": "",
    "qth_name": "",
    "qrz_url": "",
    "address": "",
    "phone": "",
    "latitude": None,
    "longitude": None,
    "locator": "",
}


def drop_push(user) -> None:
    """Remove every push subscription and fall back to e-mail notifications.

    Only the in-memory ``notify_channel`` is reset; the subscriptions are
    deleted right away (requires a saved user).
    """
    user.notify_channel = user.NotifyChannel.EMAIL
    if user.pk:
        user.push_subscriptions.all().delete()


def _anon_username(user) -> str:
    """``anon-<pk>``, or ``anon-<pk>-<random>`` if an active account already holds it
    (the prefix is not reserved), so the purge never fails on the unique constraint."""
    from apps.accounts.models import User

    name = f"anon-{user.pk}"
    taken = User.objects.filter(username=name, deleted_at__isnull=True).exclude(pk=user.pk)
    if taken.exists():
        name = f"{name}-{secrets.token_hex(4)}"
    return name


def _delete_file(storage, name) -> None:
    # Runs after commit: a storage error must not escape into the caller (retention
    # batch, SSO push response) — the row is already cleared, only the file is left.
    try:
        storage.delete(name)
    except Exception:
        logger.exception("purge: deleting avatar file %s failed", name)


def clear_personal_data(user) -> None:
    """Clear names, e-mail, profile, avatar file, OIDC groups, push and password of ``user``.

    Sets ``username = anon-<pk>`` and an unusable password (a later reactivation
    must not revive the old credentials). Does **not** save the user — the caller saves
    (inside its transaction) so it can combine this with its own field changes.
    The push subscriptions are deleted right away (same transaction); the avatar
    file only once the transaction commits, so a failed save (e.g. ``anon-<pk>``
    already taken) never leaves the row pointing at a deleted file.
    """
    if user.avatar:
        storage, name = user.avatar.storage, user.avatar.name
        transaction.on_commit(lambda: _delete_file(storage, name))
    user.username = _anon_username(user)
    user.set_unusable_password()
    user.first_name = user.last_name = ""
    user.email = ""
    for field, value in PROFILE_FIELDS.items():
        setattr(user, field, value)
    user.oidc_groups = []
    drop_push(user)
