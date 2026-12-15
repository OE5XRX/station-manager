import asyncio
import json
import logging
from datetime import timedelta

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.db import models
from django.urls import reverse
from django.utils import timezone

from apps.accounts import permissions
from apps.accounts.permissions import AreaConsumerMixin

logger = logging.getLogger(__name__)

MAX_SESSIONS_PER_STATION = 2
TERMINAL_SESSION_KEEPALIVE_SECONDS = 60
TERMINAL_SESSION_STALE_TTL_SECONDS = 180  # must exceed the keepalive interval


class TerminalConsumer(AreaConsumerMixin, AsyncWebsocketConsumer):
    """Browser-side WebSocket consumer for terminal sessions.

    Path: ws/terminal/<station_id>/
    Bridges user keystrokes to the station agent and streams output back.
    """

    area = "terminal"
    connect_verb = "use"

    def stepup_next_path(self):
        station_id = self.scope["url_route"]["kwargs"]["station_id"]
        return reverse("stations:station_detail", kwargs={"pk": station_id})

    async def connect(self):
        self.station_id = self.scope["url_route"]["kwargs"]["station_id"]
        self.group_name = f"terminal_{self.station_id}"
        self.session = None
        self.rejected = False
        self.keepalive_task = None

        user = self.scope.get("user")
        # Accept first so EVERY reject can send a human-readable reason. A
        # pre-accept close reaches the browser only as an opaque 1006 — and
        # for an auth failure that also makes the client reconnect-loop, since
        # it never sees a {type:"error"} telling it to stop.
        await self.accept()

        if not user or user.is_anonymous:
            await self._reject(4401, "Not signed in — please sign in again")
            return

        # Root shell -> terminal.use (forbidden frame + close 4403 on deny).
        if not await self.area_connect_gate():
            return

        station = await self._get_station()
        if station is None:
            await self._reject(4404, "Station not found")
            return
        if station.status != "online":
            await self._reject(4409, "Station is offline")
            return

        await self._reap_stale_sessions()
        if await self._count_active_sessions() >= MAX_SESSIONS_PER_STATION:
            await self._reject(4429, "Too many active terminal sessions for this station")
            return

        # Only now create the tracking row — a failed/rejected handshake
        # never leaves a zombie "connecting" session behind.
        self.session = await self._create_session(user)
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self._update_session_status("active")
        await self._touch_session()
        self.keepalive_task = asyncio.create_task(self._keepalive_loop())

        # Ask the agent to guarantee a live shell (spawns if dead, reattach otherwise).
        await self.channel_layer.group_send(
            f"{self.group_name}_agent", {"type": "terminal_ensure"}
        )

        await self._audit_log(
            station,
            "updated",
            "Terminal session opened",
            user,
        )

    async def _reject(self, code, reason):
        """Accept-then-error reject so the browser shows a real reason."""
        self.rejected = True
        try:
            await self.send(
                text_data=json.dumps({"type": "error", "reason": reason, "code": code})
            )
        finally:
            await self.close(code=code)

    async def disconnect(self, close_code):
        if getattr(self, "keepalive_task", None):
            self.keepalive_task.cancel()
            try:
                await self.keepalive_task
            except asyncio.CancelledError:
                pass
            except Exception:
                # A crashed keepalive must not skip the session close / audit /
                # group_discard below.
                logger.exception("terminal: keepalive task failed")
            self.keepalive_task = None

        if self.session:
            await self._close_session(close_reason=f"disconnect (code={close_code})")

            station = await self._get_station()
            if station:
                user = self.scope.get("user")
                await self._audit_log(
                    station,
                    "updated",
                    f"Terminal session closed by "
                    f"{user.username if user and not user.is_anonymous else 'unknown'}",
                    user if user and not user.is_anonymous else None,
                )

        # NOTE: intentionally NO terminal_close to the agent — a transient
        # browser disconnect (tab switch, iOS backgrounding, flaky network)
        # must not kill the shell. The shell persists for reattach; explicit
        # user close (receive type=close) is the only path that tears it down.
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if text_data is None:
            return
        # No frame is processed without an owned, not-yet-rejected session: a
        # rejected client must never reach (or kill) another user's shell.
        if self.session is None or self.rejected:
            return
        try:
            payload = json.loads(text_data)
        except json.JSONDecodeError:
            return

        # Root shell: re-check terminal.use with a fresh user on EVERY frame.
        if not await self._still_allowed():
            return

        msg_type = payload.get("type", "input")

        if msg_type == "resize":
            await self.channel_layer.group_send(
                f"{self.group_name}_agent",
                {
                    "type": "terminal_resize",
                    "cols": payload.get("cols", 80),
                    "rows": payload.get("rows", 24),
                },
            )
        elif msg_type == "restart":
            await self.channel_layer.group_send(
                f"{self.group_name}_agent",
                {"type": "terminal_restart"},
            )
        elif msg_type == "close":
            await self.channel_layer.group_send(
                f"{self.group_name}_agent",
                {"type": "terminal_close", "data": ""},
            )
        else:
            # Input — forward data to agent
            await self.channel_layer.group_send(
                f"{self.group_name}_agent",
                {"type": "terminal_input", "data": payload.get("data", "")},
            )

    async def _still_allowed(self):
        """Fresh terminal.use re-check; on deny tear the shell down and close 4403."""
        if self.rejected:
            return False  # already torn down: no second audit row / close
        if await self.area_allows("use", notify=True):
            return True
        self.rejected = True
        # Same teardown as an explicit close: the agent kills the shell. disconnect()
        # then closes the session tracking row. The socket is closed even if the
        # group_send raises (``rejected`` short-circuits any later retry).
        try:
            await self.channel_layer.group_send(
                f"{self.group_name}_agent", {"type": "terminal_close", "data": ""}
            )
        finally:
            await self.close(code=4403)
        return False

    # -- Channel layer handlers -----------------------------------------------

    async def terminal_output(self, event):
        """Agent sends output -> forward to browser."""
        await self.send(text_data=json.dumps({"type": "output", "data": event["data"]}))

    async def terminal_closed(self, event):
        """Agent disconnected entirely -> notify browser and close."""
        await self.send(
            text_data=json.dumps(
                {"type": "closed", "reason": event.get("reason", "agent disconnected")}
            )
        )
        await self.close()

    async def terminal_shell_closed(self, event):
        """The agent's shell exited but the agent is still connected -> tell
        the browser (so it shows a reason) but keep the WS open for restart /
        reattach under the persist model."""
        await self.send(
            text_data=json.dumps({"type": "closed", "reason": event.get("reason", "shell exited")})
        )

    # -- Database helpers ------------------------------------------------------

    @database_sync_to_async
    def _get_station(self):
        from apps.stations.models import Station

        try:
            return Station.objects.get(pk=self.station_id)
        except Station.DoesNotExist:
            return None

    @database_sync_to_async
    def _count_active_sessions(self):
        from apps.tunnel.models import TerminalSession

        # A brand-new row has last_seen=NULL until its first keepalive touch;
        # count NULL-but-recently-started as fresh so a concurrent connect does
        # not undercount it and let both slip past MAX_SESSIONS_PER_STATION.
        cutoff = timezone.now() - timedelta(seconds=TERMINAL_SESSION_STALE_TTL_SECONDS)
        return (
            TerminalSession.objects.filter(
                station_id=self.station_id,
                status__in=("connecting", "active"),
            )
            .filter(
                models.Q(last_seen__gte=cutoff)
                | models.Q(last_seen__isnull=True, started_at__gte=cutoff)
            )
            .count()
        )

    @database_sync_to_async
    def _reap_stale_sessions(self):
        """Close sessions whose keepalive has lapsed (dead WS never cleaned up)."""
        from apps.tunnel.models import TerminalSession

        cutoff = timezone.now() - timedelta(seconds=TERMINAL_SESSION_STALE_TTL_SECONDS)
        TerminalSession.objects.filter(
            station_id=self.station_id,
            status__in=("connecting", "active"),
        ).filter(
            models.Q(last_seen__lt=cutoff)
            # Only reap a NULL-last_seen row if it is ALSO old — otherwise a
            # concurrent connect's freshly created (not-yet-touched) session
            # would be closed mid-handshake.
            | models.Q(last_seen__isnull=True, started_at__lt=cutoff)
        ).update(
            status="closed",
            ended_at=timezone.now(),
            close_reason="stale (keepalive lapsed)",
        )

    @database_sync_to_async
    def _touch_session(self):
        if self.session:
            self.session.last_seen = timezone.now()
            self.session.save(update_fields=["last_seen"])

    async def _keepalive_loop(self):
        """Periodic terminal.use re-check + last_seen touch, mirroring
        ``AreaConsumerMixin._periodic_recheck_loop``: a transient error (e.g. DB
        down) is retried next tick; after ``RECHECK_MAX_FAILURES`` consecutive
        failures the shell is torn down (1011) instead of staying open unchecked
        with a lapsing ``last_seen`` (which would let the stale reap admit an
        extra session past MAX_SESSIONS_PER_STATION)."""
        failures = 0
        while True:
            await asyncio.sleep(TERMINAL_SESSION_KEEPALIVE_SECONDS)
            try:
                if not await self._still_allowed():
                    return
                await self._touch_session()
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                logger.exception(
                    "terminal: keepalive re-check failed (%d/%d)",
                    failures,
                    permissions.RECHECK_MAX_FAILURES,
                )
                if failures < permissions.RECHECK_MAX_FAILURES:
                    continue  # retry next tick
                await self._fail_closed()
                return
            failures = 0

    async def _fail_closed(self):
        """Permission could not be re-checked: kill the shell, tell the browser, 1011."""
        self.rejected = True
        try:
            await self.channel_layer.group_send(
                f"{self.group_name}_agent", {"type": "terminal_close", "data": ""}
            )
            await self.send(
                text_data=json.dumps(
                    {
                        "type": "error",
                        "code": "recheck_failed",
                        "reason": "Permission could not be verified",
                    }
                )
            )
        except Exception:
            logger.exception("terminal: fail-closed notification failed")
        finally:
            await self.close(code=1011)

    @database_sync_to_async
    def _create_session(self, user):
        from apps.tunnel.models import TerminalSession

        return TerminalSession.objects.create(
            station_id=self.station_id,
            user=user,
            status="connecting",
        )

    @database_sync_to_async
    def _update_session_status(self, status):
        if self.session:
            self.session.status = status
            self.session.save(update_fields=["status"])

    @database_sync_to_async
    def _close_session(self, close_reason=""):
        if self.session:
            self.session.status = "closed"
            self.session.ended_at = timezone.now()
            self.session.close_reason = close_reason
            self.session.save(update_fields=["status", "ended_at", "close_reason"])

    @database_sync_to_async
    def _audit_log(self, station, event_type, message, user):
        from apps.stations.models import StationAuditLog

        StationAuditLog.log(
            station=station,
            event_type=event_type,
            message=message,
            user=user,
        )


class AgentTerminalConsumer(AsyncWebsocketConsumer):
    """Station-agent-side WebSocket consumer for terminal sessions.

    Path: ws/agent/terminal/<station_id>/
    The station agent connects here and provides shell I/O.
    """

    permission_exempt = "agent: ed25519"

    async def connect(self):
        self.station_id = self.scope["url_route"]["kwargs"]["station_id"]
        self.group_name = f"terminal_{self.station_id}"
        self.agent_group_name = f"terminal_{self.station_id}_agent"

        from urllib.parse import parse_qs

        query_string = self.scope.get("query_string", b"").decode()
        # Use parse_qs so URL-encoded values (e.g. '+', '/', '=' in base64
        # signatures) are properly decoded.
        params = {k: v[0] for k, v in parse_qs(query_string).items() if v}

        station = await self._get_station()
        if station is None:
            await self.close(code=4404)
            return

        is_valid = await self._verify_agent(station, params)
        if not is_valid:
            await self.close(code=4401)
            return

        # Join the agent group (receives terminal_input, terminal_close from browser)
        await self.channel_layer.group_add(self.agent_group_name, self.channel_name)
        # Also join the main group to receive browser group messages if needed
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        self.station = station
        superseded = await self._claim(station)
        await self.accept()
        if superseded:
            # The agent dropped and reconnected before we noticed: it stopped the old
            # shell on the drop, so the browsers' session is gone. Tell them (the stale
            # connection's late disconnect won't), but keep them attached — the agent
            # respawns a shell on demand.
            await self.channel_layer.group_send(
                self.group_name,
                {"type": "terminal_shell_closed", "reason": "agent reconnected, shell restarted"},
            )

    async def disconnect(self, close_code):
        try:
            # Notify browsers only when the CURRENT agent connection drops: a stale
            # one (superseded by an agent reconnect) or a rejected handshake must not
            # close the live terminal sessions.
            station = getattr(self, "station", None)
            if station is not None and await self._release(station):
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        "type": "terminal_closed",
                        "reason": f"agent disconnected (code={close_code})",
                    },
                )
        finally:
            await self.channel_layer.group_discard(self.agent_group_name, self.channel_name)
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        """Agent sends shell output / lifecycle frames -> forward to browser."""
        if text_data is None:
            return
        try:
            payload = json.loads(text_data)
        except json.JSONDecodeError:
            return

        if payload.get("type") == "closed":
            # The shell exited on its own (EOF / `exit` / crash). Tell the
            # browser so it can show a reason — but do NOT close the browser
            # WS: under the persist/reattach model the session stays open so
            # the operator can hit Restart (or a reconnect auto-respawns).
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "terminal_shell_closed",
                    "reason": payload.get("reason", "shell exited"),
                },
            )
            return

        await self.channel_layer.group_send(
            self.group_name,
            {"type": "terminal_output", "data": payload.get("data", "")},
        )

    # -- Channel layer handlers -----------------------------------------------

    async def terminal_input(self, event):
        """Browser user typed something -> forward to agent."""
        await self.send(text_data=json.dumps({"type": "input", "data": event["data"]}))

    async def terminal_resize(self, event):
        """Browser resized terminal -> forward to agent."""
        await self.send(
            text_data=json.dumps({"type": "resize", "cols": event["cols"], "rows": event["rows"]})
        )

    async def terminal_close(self, event):
        """Browser requests close -> forward to agent."""
        await self.send(text_data=json.dumps({"type": "close", "reason": event.get("data", "")}))

    async def terminal_ensure(self, event):
        """Browser (re)connected -> tell the agent to guarantee a live shell."""
        await self.send(text_data=json.dumps({"type": "ensure"}))

    async def terminal_restart(self, event):
        """Browser requested a shell restart -> forward to the agent."""
        await self.send(text_data=json.dumps({"type": "restart"}))

    async def terminal_output(self, event):
        """Ignore own output messages relayed back through the group."""
        pass

    async def terminal_shell_closed(self, event):
        """Ignore shell-closed notices relayed back through the group."""
        pass

    async def terminal_closed(self, event):
        """Ignore closed messages relayed back through the group."""
        pass

    # -- Database helpers ------------------------------------------------------

    @database_sync_to_async
    def _claim(self, station):
        from apps.control import agent_presence
        from apps.control.models import AgentConnection

        return agent_presence.claim(station, AgentConnection.Kind.TERMINAL, self.channel_name)

    @database_sync_to_async
    def _release(self, station):
        from apps.control import agent_presence
        from apps.control.models import AgentConnection

        return agent_presence.release(station, AgentConnection.Kind.TERMINAL, self.channel_name)

    @database_sync_to_async
    def _get_station(self):
        from apps.stations.models import Station

        try:
            return Station.objects.get(pk=self.station_id)
        except Station.DoesNotExist:
            return None

    @database_sync_to_async
    def _verify_agent(self, station, params):
        """Verify the agent via Ed25519 signature.

        Accepts query params:
        - signature + timestamp: Ed25519 signature (verified against DeviceKey)
        """
        import hashlib
        import time

        from apps.api.models import DeviceKey

        signature = params.get("signature", "")
        timestamp = params.get("timestamp", "")
        if not signature or not timestamp:
            return False

        try:
            device_key = DeviceKey.objects.get(station=station, is_active=True)
        except DeviceKey.DoesNotExist:
            return False

        try:
            ts = float(timestamp)
        except (ValueError, TypeError):
            return False

        # Replay protection: 60 second window
        if time.time() - ts > 60 or ts > time.time() + 5:
            return False

        # Verify signature (signed data matches agent: "timestamp:sha256('')")
        body_hash = hashlib.sha256(b"").hexdigest()
        signed_data = f"{timestamp}:{body_hash}".encode()
        if DeviceKey.verify_signature(device_key.current_public_key, signature, signed_data):
            return True
        if device_key.next_public_key and DeviceKey.verify_signature(
            device_key.next_public_key, signature, signed_data
        ):
            return True

        return False
