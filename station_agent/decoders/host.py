"""Generic decoder host: lifecycle, health, spool and frame emission.

Lives in ``ControlClient`` (process lifetime), not in the per-connection ``Broker``:
decoders keep running while the control WebSocket is down; reliable output is spooled
and re-sent after reconnect (seq/ack). ``attach``/``detach`` bind the current WS sender.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from station_agent import protocol

from .spool import Spool
from .units import DecoderUnitError, DecoderUnits

logger = logging.getLogger(__name__)

# systemd is-active values that mean the unit is not (or no longer) running. "deactivating"
# / "activating" are transient (Restart=on-failure passes through them) and count as alive.
_DEAD_STATES = {"failed", "inactive"}

# A slot must be reported absent this many consecutive times (on top of the control client's
# own inventory debouncing) before its decoder is stopped with "module_gone".
ABSENT_POLLS_BEFORE_STOP = 3

# Upper bound for a plugin's ``finalize`` (e.g. SSTV encoding the partial picture) during a
# stop: a slow or hung finalize must never keep the unit (and the RX node) busy. (The SSTV
# plugin encodes in a shielded task, so its picture is still spooled after a timeout.)
FINALIZE_TIMEOUT_S = 2.0


@dataclass
class _Instance:
    decoder: str
    slot: int
    state: str = "starting"
    reader_task: asyncio.Task | None = None
    health_task: asyncio.Task | None = None
    runtime_task: asyncio.Task | None = None
    stopping: bool = False
    link: int = 0  # connection generation whose start request created this instance
    # Stopped because its link dropped: its output goes to the spool only (never live on a
    # newer connection, where on_connected re-sends it in order after the snapshot).
    link_lost: bool = False


class DecoderHost:
    def __init__(
        self,
        units: DecoderUnits,
        plugins: dict,
        resolve_rx_node: Callable[[int], str | None],
        *,
        spool: Spool | None = None,
        loop_executor=None,
        now=time.time,
        sleep=asyncio.sleep,
        health_poll_s: float = 5.0,
    ):
        self._units = units
        self._plugins = plugins
        self._resolve = resolve_rx_node
        self._spool = spool or Spool()
        self._executor = loop_executor
        self._now = now
        self._sleep = sleep
        self._health_poll_s = health_poll_s
        self._send_fn: Callable[[dict], Awaitable[None]] | None = None
        self._instances: dict[int, _Instance] = {}  # one decoder per slot
        self._lock = asyncio.Lock()
        self._absent: dict[int, int] = {}
        self._reconcile_task: asyncio.Task | None = None
        self._link_lost_tasks: set[asyncio.Task] = set()
        self._link = 0  # bumped on every attach()
        self._snapshot_link = 0  # the link whose snapshot (and spool resend) has gone out

    @property
    def decoders(self) -> frozenset[str]:
        """Names of the registered decoder plugins (feature advertisement)."""
        return frozenset(self._plugins)

    def plugin(self, name: str):
        """The registered plugin instance called *name* (None if absent)."""
        return self._plugins.get(name)

    # -- connection binding -------------------------------------------------

    def attach(self, send: Callable[[dict], Awaitable[None]]) -> None:
        self._link += 1
        self._send_fn = send

    def detach(self) -> None:
        self._send_fn = None

    def on_link_lost(self) -> None:
        """Control link dropped: stop the decoders that must not outlive it (non-blocking).

        Only plugins with ``stop_on_link_loss`` (SSTV: the server frees the lock on agent
        disconnect, and SSTV never runs on a station nobody holds). Their final output goes
        to the spool and is re-sent by the next ``on_connected``. APRS keeps running.
        """
        task = asyncio.get_running_loop().create_task(self._stop_link_lost(self._link))
        self._link_lost_tasks.add(task)
        task.add_done_callback(self._link_lost_tasks.discard)

    async def _stop_link_lost(self, link: int) -> None:
        # Evaluated under the lock, so a start of the lost connection that was still in
        # flight is caught too; instances started by a newer connection are left alone.
        async with self._lock:
            doomed = [
                inst.slot
                for inst in self._instances.values()
                if inst.link <= link
                and getattr(self._plugins.get(inst.decoder), "stop_on_link_loss", False)
            ]
            for slot in doomed:
                inst = self._instances[slot]
                inst.link_lost = True
                try:
                    err = await self._stop_locked(slot, "link_lost")
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - must not end silently
                    logger.exception("stopping decoder on slot %s after link loss failed", slot)
                    err = "failed"
                if err:
                    # Still tracked (state 'error'): it belongs to the current link now, so a
                    # retried stop is reported normally.
                    inst.link_lost = False
                    inst.link = self._link

    async def _send(self, msg: dict) -> None:
        send = self._send_fn
        if send is None:
            return
        try:
            await send(msg)
        except Exception:  # noqa: BLE001 - a dead socket must never break the host
            logger.debug("decoder frame send failed", exc_info=True)

    async def _blocking(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def _state(self, inst: _Instance, state: str, detail: str | None = None) -> None:
        if inst.link_lost:
            return  # the next connection's snapshot reports it
        await self._send(protocol.build_decoder_state(inst.decoder, inst.slot, state, detail))

    # -- lifecycle ------------------------------------------------------------

    def running(self) -> list[dict]:
        return [
            {"decoder": i.decoder, "slot": i.slot, "state": i.state}
            for i in sorted(self._instances.values(), key=lambda i: i.slot)
        ]

    async def startup(self) -> None:
        """Process start: stop leftover units (they outlive a crashed/restarted agent)."""
        await self._blocking(self._units.stop_all)

    async def start(
        self,
        decoder: str,
        slot: int,
        params: dict,
        request_id: str,
        max_runtime_s: float | None = None,
    ) -> None:
        link = self._link  # the connection that asked, before waiting for the lock
        async with self._lock:
            await self._start_locked(decoder, slot, params, request_id, max_runtime_s, link)

    async def _reject(self, request_id, decoder, slot, code: str, msg: str) -> None:
        await self._send(protocol.build_result(request_id, False, error=(code, msg)))
        await self._send(protocol.build_decoder_state(decoder, slot, "error", code))

    async def _start_locked(
        self, decoder, slot, params, request_id, max_runtime_s, link: int = 0
    ) -> None:
        plugin = self._plugins.get(decoder)
        if plugin is None:
            await self._reject(request_id, decoder, slot, "unknown_decoder", str(decoder))
            return
        existing = self._instances.get(slot)
        if existing is not None and existing.decoder == decoder and existing.state != "error":
            await self._send(protocol.build_result(request_id, True))
            return
        try:
            rx_node = await self._blocking(self._resolve, slot)
        except Exception:  # noqa: BLE001 - resolver talks to PipeWire; never crash the loop
            logger.warning("rx node resolve failed for slot %s", slot, exc_info=True)
            rx_node = None
        if not rx_node:
            await self._reject(request_id, decoder, slot, "no_rx_node", f"slot {slot}")
            return
        if existing is not None:
            err = await self._stop_locked(slot, "replaced")
            if err:  # the old unit could not be stopped: it still holds the RX node
                await self._reject(request_id, decoder, slot, "unit_failed", err)
                return
        inst = _Instance(decoder, slot, link=link)
        await self._state(inst, "starting")
        try:
            env = plugin.env(slot, params or {}, rx_node)
            await self._blocking(self._units.start, decoder, slot, env)
        except DecoderUnitError as exc:
            # systemctl may have timed out while the job still completes: make sure no
            # untracked unit (or stale env file) is left behind.
            try:
                await self._blocking(self._units.stop, decoder, slot)
            except DecoderUnitError:
                logger.debug("cleanup after failed start also failed", exc_info=True)
            await self._send(
                protocol.build_result(request_id, False, error=("unit_failed", str(exc)))
            )
            await self._state(inst, "error", f"unit_failed: {exc}")
            return
        self._instances[slot] = inst
        inst.reader_task = asyncio.create_task(self._reader(inst, plugin))
        inst.health_task = asyncio.create_task(self._health(inst))
        if max_runtime_s:
            inst.runtime_task = asyncio.create_task(self._max_runtime(inst, max_runtime_s))
        inst.state = "running"
        await self._send(protocol.build_result(request_id, True))
        await self._state(inst, "running")

    async def stop(
        self,
        decoder: str,
        slot: int,
        request_id: str | None = None,
        reason: str = "requested",
    ) -> None:
        async with self._lock:
            inst = self._instances.get(slot)
            if inst is None or inst.decoder != decoder:
                if request_id is not None:
                    await self._send(protocol.build_result(request_id, True))
                return
            err = await self._stop_locked(slot, reason)
        if request_id is not None:
            if err:
                await self._send(
                    protocol.build_result(request_id, False, error=("unit_failed", err))
                )
            else:
                await self._send(protocol.build_result(request_id, True))

    async def stop_slot(self, slot: int, reason: str) -> None:
        async with self._lock:
            await self._stop_locked(slot, reason)

    async def reconcile_slots(self, present: set[int]) -> None:
        for slot in [s for s in list(self._instances) if s not in present]:
            await self.stop_slot(slot, "module_gone")

    def observe_slots(self, present: set[int]) -> None:
        """Non-blocking slot reconcile for the re-discovery loop.

        Counts consecutive absences per decoder slot and stops only after
        ``ABSENT_POLLS_BEFORE_STOP`` of them; the stop runs in a host-owned task so neither
        the host lock nor a slow ``systemctl`` delays the caller, and a connection teardown
        cannot cancel it halfway.
        """
        doomed: list[int] = []
        for slot in list(self._instances):
            if slot in present:
                self._absent.pop(slot, None)
                continue
            self._absent[slot] = self._absent.get(slot, 0) + 1
            if self._absent[slot] >= ABSENT_POLLS_BEFORE_STOP:
                doomed.append(slot)
        for slot in [s for s in self._absent if s not in self._instances]:
            del self._absent[slot]
        if doomed and (self._reconcile_task is None or self._reconcile_task.done()):
            self._reconcile_task = asyncio.get_running_loop().create_task(
                self._stop_absent(doomed)
            )

    async def _stop_absent(self, slots: list[int]) -> None:
        for slot in slots:
            try:
                await self.stop_slot(slot, "module_gone")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - must not end silently or kill the caller
                logger.exception("stopping decoder on missing slot %s failed", slot)

    async def _stop_locked(self, slot: int, reason: str, *, announce: bool = True) -> str | None:
        inst = self._instances.get(slot)
        if inst is None:
            return None
        inst.stopping = True
        current = asyncio.current_task()
        tasks = [
            t
            for t in (inst.reader_task, inst.health_task, inst.runtime_task)
            if t is not None and t is not current
        ]
        err = None
        try:
            # Before cancelling the reader: the plugin still has its state (e.g. the rows of
            # a partial SSTV picture) and emits its final output.
            await self._finalize(inst)
            for task in tasks:
                task.cancel()
            if tasks:
                # wait() (unlike awaiting each task) never swallows a cancellation aimed at
                # the task doing the stopping.
                await asyncio.wait(tasks)
            await self._blocking(self._units.stop, inst.decoder, inst.slot)
        except DecoderUnitError as exc:
            err = str(exc)
            logger.warning("stopping decoder %s slot %s failed: %s", inst.decoder, slot, exc)
        except asyncio.CancelledError:
            # Cancelled halfway: the unit may still run and our tasks are gone. Keep the
            # instance as 'error' (never a zombie 'running') so a retry stops it.
            for task in tasks:
                task.cancel()
            inst.state = "error"
            raise
        if err:
            # Keep tracking the instance (tasks are gone): the unit may still run, so a
            # retried stop must re-issue systemctl and the snapshot must not hide it.
            inst.state = "error"
        else:
            self._instances.pop(slot, None)
            inst.state = "stopped"
        if announce:
            if err:
                await self._state(inst, "error", f"stop_failed: {err}")
            else:
                await self._state(inst, "stopped", reason)
        return err

    async def _finalize(self, inst: _Instance) -> None:
        finalize = getattr(self._plugins.get(inst.decoder), "finalize", None)
        if finalize is None:
            return

        async def emit(kind: str, reliable: bool, data: dict) -> None:
            await self._emit(inst, kind, reliable, data)

        try:
            await asyncio.wait_for(finalize(inst.slot, emit), FINALIZE_TIMEOUT_S)
        except TimeoutError:
            logger.warning("decoder %s slot %s: finalize timed out", inst.decoder, inst.slot)
        except Exception:  # noqa: BLE001 - a plugin bug must not prevent the stop
            logger.exception("decoder %s slot %s: finalize failed", inst.decoder, inst.slot)

    async def shutdown(self) -> None:
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            await asyncio.wait([self._reconcile_task])
        if self._link_lost_tasks:
            await asyncio.wait(list(self._link_lost_tasks))
        async with self._lock:
            for slot in list(self._instances):
                await self._stop_locked(slot, "shutdown", announce=False)

    # -- reliable output --------------------------------------------------------

    async def ack(self, epoch: str, seqs: list[int]) -> None:
        self._spool.ack(epoch, seqs)

    async def on_connected(self) -> None:
        # A link-loss stop of the previous connection must land (its final output in the
        # spool, the decoder gone from the snapshot) before the server sees the snapshot.
        if self._link_lost_tasks:
            await asyncio.wait(list(self._link_lost_tasks))
        # Under the lock so an in-flight start/stop of the previous connection is complete
        # (and therefore reflected) before the server sees the snapshot.
        async with self._lock:
            snapshot = self.running()
        await self._send(protocol.build_decoder_snapshot(snapshot))
        # From here on, late output of link-lost instances goes out live (after the snapshot);
        # anything spooled before is in the resend below. (A frame in both is deduplicated
        # by the server on (epoch, seq).)
        self._snapshot_link = self._link
        for frame in self._spool.pending():
            await self._send(frame)

    async def _emit(self, inst: _Instance, kind: str, reliable: bool, data: dict) -> None:
        ts = self._now()
        if reliable:
            frame = self._spool.add(inst.decoder, inst.slot, kind, data, ts)
            # A link-lost instance's output (e.g. a picture finished after a finalize
            # timeout) must not overtake the next connection's snapshot, nor be stranded
            # in the spool once that snapshot and the resend have gone out.
            if not inst.link_lost or self._snapshot_link == self._link:
                await self._send(frame)
        elif self._send_fn is not None and not inst.link_lost:
            frame = protocol.build_decoder_output(
                inst.decoder, inst.slot, self._spool.epoch, 0, kind, False, data, ts
            )
            await self._send(frame)

    # -- per-instance tasks -------------------------------------------------------

    async def _fail(self, inst: _Instance, detail: str) -> None:
        """Instance died on its own: report, stop the unit, forget it."""
        async with self._lock:
            if inst.stopping or self._instances.get(inst.slot) is not inst:
                return
            await self._stop_locked(inst.slot, detail, announce=False)
            inst.state = "error"
            await self._state(inst, "error", detail)

    async def _reader(self, inst: _Instance, plugin) -> None:
        async def emit(kind: str, reliable: bool, data: dict) -> None:
            await self._emit(inst, kind, reliable, data)

        try:
            await plugin.run(inst.slot, emit)
            detail = "reader ended"
        except asyncio.CancelledError:
            raise
        except ConnectionError as exc:
            detail = f"reader: {exc}"
        except Exception as exc:  # noqa: BLE001
            logger.exception("decoder %s slot %s reader crashed", inst.decoder, inst.slot)
            detail = f"reader crashed: {type(exc).__name__}"
        await self._fail(inst, detail)

    async def _health(self, inst: _Instance) -> None:
        while True:
            await self._sleep(self._health_poll_s)
            state = await self._blocking(self._units.state, inst.decoder, inst.slot)
            if state in _DEAD_STATES:
                await self._fail(inst, f"unit {state}")
                return

    async def _max_runtime(self, inst: _Instance, seconds: float) -> None:
        await self._sleep(seconds)
        # Own task: stopping must not cancel the task that is doing the stopping.
        async with self._lock:
            if self._instances.get(inst.slot) is inst:
                await self._stop_locked(inst.slot, "max_runtime")
