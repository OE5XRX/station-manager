"""Clearing an account's personal data (one list for every path).

Used by the SSO anonymisation push (``apps.accounts.oidc.sync``) and by the
retention step ``inactive_accounts_purged`` (``apps.audit.retention``). The row
itself stays, so foreign keys (audit trail, station history) keep pointing at it;
only the identifying content goes.
"""

from django.db import transaction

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


def clear_personal_data(user) -> None:
    """Clear names, e-mail, profile, avatar file, OIDC groups and push of ``user``.

    Sets ``username = anon-<pk>``. Does **not** save the user — the caller saves
    (inside its transaction) so it can combine this with its own field changes.
    The push subscriptions are deleted right away (same transaction); the avatar
    file only once the transaction commits, so a failed save (e.g. ``anon-<pk>``
    already taken) never leaves the row pointing at a deleted file.
    """
    if user.avatar:
        storage, name = user.avatar.storage, user.avatar.name
        transaction.on_commit(lambda: storage.delete(name))
    user.username = f"anon-{user.pk}"
    user.first_name = user.last_name = ""
    user.email = ""
    for field, value in PROFILE_FIELDS.items():
        setattr(user, field, value)
    user.oidc_groups = []
    drop_push(user)
