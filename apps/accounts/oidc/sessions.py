"""End all of a user's sessions: HTTP (via the session epoch) and open WebSockets."""

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.db.models import F

logger = logging.getLogger(__name__)

#: Channels message type sent to ``user_group_name`` groups; ``AreaConsumerMixin``
#: closes the socket with ``WS_CLOSE_SESSION_TERMINATED`` on receipt.
SESSIONS_TERMINATED_TYPE = "user.sessions.terminated"
WS_CLOSE_SESSION_TERMINATED = 4401


def user_group_name(user_pk: int) -> str:
    return f"user-{user_pk}"


def terminate_user_sessions(user, *, reason: str, actor=None) -> None:
    """Invalidate every session of ``user`` and close their browser sockets.

    Bumping ``session_epoch`` changes ``User._get_session_auth_hash``, so all
    existing session cookies stop validating. The socket close is sent on commit
    so a rolled-back caller does not kick anyone.
    """
    from apps.accounts.models import AccountAuditLog, User

    User.objects.filter(pk=user.pk).update(session_epoch=F("session_epoch") + 1)
    user.refresh_from_db(fields=["session_epoch"])

    AccountAuditLog.log(
        event_type=AccountAuditLog.EventType.SESSIONS_TERMINATED,
        actor=actor,
        target_user=user,
        message=f"Sessions terminated: {reason}",
        details={"reason": reason},
    )

    group = user_group_name(user.pk)

    def _notify():
        # Best effort: the HTTP side is already invalidated, and sockets also
        # notice the epoch change on their next permission re-check.
        try:
            layer = get_channel_layer()
            if layer is not None:
                async_to_sync(layer.group_send)(group, {"type": SESSIONS_TERMINATED_TYPE})
        except Exception:
            logger.exception("sessions: could not notify websockets of terminated sessions")

    transaction.on_commit(_notify)
