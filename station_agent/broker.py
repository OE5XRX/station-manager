# station_agent/broker.py
"""Device-agnostic broker: validate -> translate -> execute -> report.

The broker turns semantic ``(slot, module, capability, op, value)`` commands into
concrete generic firmware commands, validating each against the cached ``describe``
descriptor BEFORE the firmware. It never hardcodes a module id — everything is read
from the descriptors set via ``set_inventory``. Command pipeline lives here; telemetry
subscription and the PTT dead-man are layered on in later tasks.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import time
from collections.abc import Callable

from station_agent import decoders, slot_pause
from station_agent import descriptor as desc
from station_agent import protocol as proto
from station_agent import scanner as scan
from station_agent.audio.router_module import MODULE_ID as AUDIO_ROUTER_ID
from station_agent.slot_control import SlotControl

logger = logging.getLogger(__name__)


def _valid_addr(slot, module) -> bool:
    # slot is an int (not bool), module is a str — hashable and type-correct for keying.
    return isinstance(slot, int) and not isinstance(slot, bool) and isinstance(module, str)


def _as_str_list(value) -> list[str]:
    """Return a list of strings from *value*, silently dropping non-string items.

    A bare string is NOT treated as an iterable of characters — it returns [].
    Any non-list value (int, None, …) returns [].
    """
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str)]


MAX_DECODER_RUNTIME_S = 7 * 86400


def _valid_runtime(value) -> bool:
    """Finite, positive and sane. json.loads yields huge ints / NaN / Infinity as-is, and
    math.isfinite raises OverflowError for ints beyond float range."""
    try:
        return math.isfinite(value) and 0 < value <= MAX_DECODER_RUNTIME_S
    except (OverflowError, ValueError):
        return False


class Broker:
    def __init__(
        self,
        send,
        *,
        transport_factory=None,
        slot_command_timeout: float = 5.0,
        dead_man_timeout: float = 1.5,
        telemetry_default_interval_ms: int = 1000,
        telemetry_min_floor_ms: int = 200,
        trace_serial: bool = False,
        virtual_modules=None,
        now=time.monotonic,
        on_firmware_check: Callable[[], None] | None = None,
        scan_poll_s: float = 0.1,
        decoder_host=None,
        sstv_tx=None,
        sstv_diag=None,
    ):
        self._send = send
        # SSTV diagnostic capture uploader (process-lifetime, owned by ControlClient).
        # None => sstv_rx_dump frames are unsupported.
        self._sstv_diag = sstv_diag
        # Station-side SSTV TX sessions (process-lifetime SstvTxManager, shared across
        # connections like the decoder host). None => sstv_tx_* frames are unsupported.
        self._sstv_tx = sstv_tx
        # Passive decoder host (process-lifetime, owned by ControlClient). None => decoder
        # frames are unsupported. The Broker never stops decoders on disconnect: they keep
        # running while the control WebSocket is down.
        self._decoder_host = decoder_host
        self._decoder_tasks: set = set()
        # Server `firmware_check` nudge -> module_ota cycle (runs on the main thread; the
        # callback only signals it, it must not block the control loop).
        self._on_firmware_check = on_firmware_check
        # Virtual modules (e.g. the audio-router, Spec 0 §5.6) present a descriptor + their
        # own command handler on the existing control-plane. Keyed by (slot, module_id).
        # Empty by default ⇒ byte-identical behaviour to the physical-only broker.
        self._virtual = {(vm.slot, vm.module_id): vm for vm in (virtual_modules or [])}
        # Hex-dump every control-path TX/RX (SlotControl.execute) when tracing is
        # on, so `trace_serial` covers BOTH serial paths (discovery + control),
        # not just discovery.
        self._trace = trace_serial
        # A command's whole slot round-trip must outlast the module's worst-case
        # firmware timeout, or SlotControl gives up first and the real device
        # error (e.g. driver_error from an unanswered SA818 AT command, ~2 s)
        # surfaces as a generic "timeout" instead. Keep it comfortably above the
        # firmware AT timeout and well below the server's command timeout (10 s):
        #   firmware AT (~2 s)  <  slot_command_timeout (5 s)  <  server (10 s).
        self._slot_command_timeout = slot_command_timeout
        # Default transport bakes the configured timeout into SlotControl. An
        # explicit transport_factory (tests) is a single-arg (path) callable and
        # is used verbatim, so this never changes its arity.
        self._transport_factory = transport_factory or (
            lambda path: SlotControl(path, timeout=slot_command_timeout)
        )
        self._dead_man_timeout = dead_man_timeout
        self._telemetry_default_interval_ms = telemetry_default_interval_ms
        self._telemetry_min_floor_ms = telemetry_min_floor_ms
        self._now = now
        # (slot, module) -> descriptor dict; slot -> control path
        self._descriptors: dict[tuple[int, str], dict] = {}
        self._controls: dict[int, str] = {}
        # (slot, module) -> {"caps": set, "interval_s": float, "task": asyncio.Task | None}
        self._subscriptions: dict[tuple[int, str], dict] = {}
        # (slot, module) -> {"cap": capability_name, "task": asyncio.Task}
        self._ptt: dict[tuple[int, str], dict] = {}
        # (slot, module) whose fail-safe unkey is on the wire. The dead-man / disconnect paths
        # pop _ptt BEFORE the `do ptt false` round-trip; slot_busy() must still report busy
        # until it lands, or a module firmware pause could slip in and drop the unkey.
        self._unkeying: set[tuple[int, str]] = set()
        # (slot, module) whose PTT `do` is on the wire. _ptt is armed only once the key
        # command's result returns, so without this a module firmware pause could slip in
        # while `do ptt true` is in flight and the key would land unseen by slot_busy().
        self._ptt_inflight: set[tuple[int, str]] = set()
        # (slot, module) keyed (or being keyed/unkeyed) by an SSTV TX session. Deliberately
        # separate from _ptt: the station owns this PTT, so there is no keepalive dead-man —
        # the session's own hard stop and unkey paths end it (key_session/unkey_session).
        self._sstv_ptt: set[tuple[int, str]] = set()
        # slot -> asyncio.Lock serializing device access WITHIN the control event loop. A
        # slot's control device is a single serial/pty line: concurrent execute() calls (e.g.
        # a telemetry poll tick and a command) would interleave their write/read framing on
        # the wire and corrupt each other's MODULE-RESULT. One lock per slot makes every
        # command+telemetry access to a given slot mutually exclusive inside the loop.
        # This is an intra-loop optimisation only. The authoritative single-owner enforcement
        # — across threads (the heartbeat scan runs in another thread) AND across the
        # open→configure→converse→restore→close lifecycle — is the process-wide per-device lock
        # devlock.control_device_lock, taken by every opener (SlotControl.execute AND
        # slot_discovery.probe_slot). re-discovery therefore does NOT hold these locks (see
        # rediscover()). See CLAUDE.md "Control-Device Single-Owner-Invariante".
        self._slot_locks: dict[int, asyncio.Lock] = {}
        # Sequential carrier scanner (repeater-scanner spec §7): one task, driving the same
        # apply_preset/_execute path as commands, so it is just another serialized opener.
        self.scanner = scan.Scanner(
            self.apply_preset,
            self._scan_read_carrier,
            self._scan_set_tx_route,
            self._send,
            poll_s=scan_poll_s,
            ptt_active=lambda: bool(
                self._ptt
                or self._ptt_inflight
                or self._unkeying
                or self._sstv_ptt
                or self._sstv_reserves_scanned_slot()
            ),
            paused=slot_pause.paused_slots,
            ts=self._ts,
        )

    # --- inventory cache ---------------------------------------------------
    def set_virtual_modules(self, virtual_modules) -> None:
        """Replace the virtual modules (audio hot-plug adds/removes the audio-router).

        Takes effect with the next :meth:`set_inventory`."""
        self._virtual = {(vm.slot, vm.module_id): vm for vm in (virtual_modules or [])}

    def set_inventory(self, discovered: list) -> None:
        self._descriptors.clear()
        self._controls.clear()
        for slot_entry in discovered:
            slot = slot_entry.get("slot")
            self._controls[slot] = slot_entry.get("control", "")
            for module in slot_entry.get("modules", []):
                mid = module.get("id")
                descriptor = {
                    "identity": module.get("identity", {}),
                    "capabilities": module.get("capabilities", []),
                }
                # A paused slot's entry carries `status: updating` (slot_pause.updating_entry);
                # keep it so the control inventory reports it too.
                if "status" in module:
                    descriptor["status"] = module["status"]
                self._descriptors[(slot, mid)] = descriptor
        # Register virtual modules alongside the discovered physical ones so they appear in
        # inventory and command routing. They carry no control device.
        for (slot, mid), vm in self._virtual.items():
            self._descriptors[(slot, mid)] = vm.descriptor()

    def _descriptor(self, slot, module) -> dict | None:
        return self._descriptors.get((slot, module))

    def _control_path(self, slot) -> str | None:
        return self._controls.get(slot)

    def _ts(self) -> float:
        return self._now()

    # --- dispatch ----------------------------------------------------------
    async def handle(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "command":
            await self.handle_command(msg)
        elif mtype == "subscribe":
            await self.handle_subscribe(msg)
        elif mtype == "unsubscribe":
            await self.handle_unsubscribe(msg)
        elif mtype == "ptt_keepalive":
            await self.handle_keepalive(msg)
        elif mtype == "apply_preset":
            await self.handle_apply_preset(msg)
        elif mtype == "scan_start":
            await self.handle_scan_start(msg)
        elif mtype == "scan_update":
            await self.handle_scan_update(msg)
        elif mtype == "scan_control":
            await self.handle_scan_control(msg)
        elif mtype == "decoder_start":
            await self.handle_decoder_start(msg)
        elif mtype == "decoder_stop":
            await self.handle_decoder_stop(msg)
        elif mtype == "decoder_ack":
            await self.handle_decoder_ack(msg)
        elif mtype == "sstv_tx_start":
            await self.handle_sstv_tx_start(msg)
        elif mtype == "sstv_rx_dump":
            await self.handle_sstv_rx_dump(msg)
        elif mtype == "sstv_tx_stop":
            if self._sstv_tx is not None:
                await self._sstv_tx.handle_stop(msg)
        elif mtype == "firmware_check":
            if self._on_firmware_check is not None:
                try:
                    self._on_firmware_check()
                except Exception:  # noqa: BLE001 — a hook must never break the control link
                    logger.exception("broker: firmware_check callback raised")
        else:
            logger.debug("broker: ignoring message type %r", mtype)

    # --- passive decoders ---------------------------------------------------
    @staticmethod
    def _valid_rid(rid) -> bool:
        return (isinstance(rid, str) and bool(rid)) or (
            isinstance(rid, int) and not isinstance(rid, bool)
        )

    @staticmethod
    def _valid_slot(slot) -> bool:
        return isinstance(slot, int) and not isinstance(slot, bool) and slot >= 0

    def _spawn_decoder_task(self, coro) -> None:
        # Own task: a slow systemctl must not stall the control receive loop (PTT
        # keepalives share it). The host serialises start/stop with its own lock.
        task = asyncio.get_running_loop().create_task(coro)
        self._decoder_tasks.add(task)
        task.add_done_callback(self._decoder_tasks.discard)

    async def drain_decoder_tasks(self) -> None:
        """Wait for in-flight decoder start/stop tasks (tests; orderly shutdown)."""
        if self._decoder_tasks:
            await asyncio.gather(*list(self._decoder_tasks), return_exceptions=True)

    async def handle_decoder_start(self, msg: dict) -> None:
        rid = msg.get("request_id")
        decoder, slot = msg.get("decoder"), msg.get("slot")
        max_rt = msg.get("max_runtime_s")
        params = msg.get("params", {})
        if (
            not isinstance(decoder, str)
            or not decoder
            or not self._valid_slot(slot)
            or not self._valid_rid(rid)
            or not isinstance(params, dict)
            or (
                max_rt is not None
                and (
                    isinstance(max_rt, bool)
                    or not isinstance(max_rt, (int, float))
                    or not _valid_runtime(max_rt)
                )
            )
        ):
            if self._valid_rid(rid):
                await self._send(
                    proto.build_result(
                        rid, False, error=(proto.VALIDATION_FAILED, "decoder_start")
                    )
                )
            else:
                logger.warning("broker: dropping malformed decoder_start")
            return
        if self._decoder_host is None:
            await self._send(proto.build_result(rid, False, error=("unsupported", "")))
            return
        self._spawn_decoder_task(self._decoder_host.start(decoder, slot, params, rid, max_rt))

    async def handle_decoder_stop(self, msg: dict) -> None:
        rid = msg.get("request_id")
        decoder, slot = msg.get("decoder"), msg.get("slot")
        if not isinstance(decoder, str) or not decoder or not self._valid_slot(slot):
            if self._valid_rid(rid):
                await self._send(
                    proto.build_result(rid, False, error=(proto.VALIDATION_FAILED, "decoder_stop"))
                )
            return
        if self._decoder_host is None:
            if self._valid_rid(rid):
                await self._send(proto.build_result(rid, False, error=("unsupported", "")))
            return
        self._spawn_decoder_task(
            self._decoder_host.stop(decoder, slot, rid if self._valid_rid(rid) else None)
        )

    async def handle_decoder_ack(self, msg: dict) -> None:
        epoch, seqs = msg.get("epoch"), msg.get("seqs")
        if self._decoder_host is None or not isinstance(epoch, str) or not isinstance(seqs, list):
            return
        await self._decoder_host.ack(
            epoch, [q for q in seqs if isinstance(q, int) and not isinstance(q, bool)]
        )

    async def handle_command(self, msg: dict) -> None:
        request_id = msg.get("request_id")
        # Fix 1: fail closed on missing/invalid request_id (spec §7).
        # A valid correlation token is a non-empty string or a non-bool integer.
        _rid_valid = (isinstance(request_id, str) and request_id) or (
            isinstance(request_id, int) and not isinstance(request_id, bool)
        )
        if not _rid_valid:
            logger.debug("broker: dropping command with invalid request_id %r", request_id)
            return

        slot = msg.get("slot")
        module = msg.get("module")
        capability = msg.get("capability")
        op = msg.get("op")
        value = msg.get("value")

        if (
            not _valid_addr(slot, module)
            or not isinstance(capability, str)
            or not isinstance(op, str)
        ):
            await self._send(
                proto.build_result(
                    request_id, False, error=(proto.VALIDATION_FAILED, "malformed command frame")
                )
            )
            return

        descriptor = self._descriptor(slot, module)
        if descriptor is None:
            code = proto.UNKNOWN_SLOT if slot not in self._controls else proto.UNKNOWN_MODULE
            await self._send(
                proto.build_result(request_id, False, error=(code, f"{slot}/{module}"))
            )
            return

        # Virtual modules validate + execute their own commands (their value types are not
        # the physical FW token vocabulary), so route to them before the descriptor path.
        vm = self._virtual.get((slot, module))
        if vm is not None:
            await self._handle_virtual_command(request_id, slot, module, vm, op, capability, value)
            return

        caps = desc.index_capabilities(descriptor)
        cap = caps.get(capability)
        try:
            desc.validate_command(cap, op, value)
        except proto.ProtocolError as exc:
            await self._send(proto.build_result(request_id, False, error=(exc.code, exc.msg)))
            return

        token = None
        if op != "get":
            token = desc.format_value(cap["type"], value)

        is_ptt = op == "do" and self._is_ptt_cap(cap)
        if self._sstv_tx is not None and self._sstv_tx.owns(slot):
            # The station owns this slot's transmitter for an SSTV transmission: no voice key
            # and no setting change under it (SSTV spec §5.2). A voice key cannot exist here
            # (each refuses the other), so a voice unkey — e.g. the release of a refused PTT
            # tap — is acknowledged without touching the transmitter; sstv_tx_stop aborts.
            if is_ptt and value is False:
                await self._send(proto.build_result(request_id, True, value="false"))
                return
            if (is_ptt and value is True) or op == "set":
                await self._send(proto.build_result(request_id, False, error=("sstv_busy", "")))
                return
        # Spec §7.4: PTT while scanning, or a hand retune of a scanned module, holds the scan
        # first; hold() returns only once no scanner step is in flight, so the scanner can
        # never retune the module after (or under) this command.
        if is_ptt and value is True:
            await self.scanner.hold("ptt", keyed=(slot, module))
        elif op == "set" and capability in self._SCAN_HOLD_CAPS:
            if slot in self.scanner.active_slots():
                await self.scanner.hold("manual")
        if is_ptt:
            self._ptt_inflight.add((slot, module))
        try:
            result = await self._execute(slot, module, op, capability, token)
            if result.get("ok") and is_ptt:
                # Arm/disarm before leaving the in-flight window, so slot_busy() never sees
                # a gap between "key on the wire" and "dead-man armed".
                if value is True:
                    self._arm_dead_man(slot, module, capability)
                elif value is False:
                    self._disarm_dead_man(slot, module)
        finally:
            if is_ptt:
                self._ptt_inflight.discard((slot, module))
        if result.get("ok"):
            await self._send(proto.build_result(request_id, True, value=result.get("value")))
            values = {capability: result.get("value")}
            if op == "set":
                values = await self._settings_snapshot(slot, module, values)
            await self._send(proto.build_state(slot, module, values, self._ts()))
        else:
            err_code = result.get("error", proto.TIMEOUT)
            await self._send(proto.build_result(request_id, False, error=(err_code, "")))

    # Fixed application order: tx before rx so a half-applied preset never listens on the
    # new output while still transmitting on the old input; bandwidth last.
    _PRESET_ORDER = ("tx_frequency", "rx_frequency", "tx_tone", "rx_tone", "bandwidth")
    # A hand `set` of one of these on a scanned slot holds the scan (spec §7.4).
    _SCAN_HOLD_CAPS = frozenset(
        ("frequency", "rx_frequency", "tx_frequency", "rx_tone", "tx_tone")
    )

    async def apply_preset(self, slot, module, values) -> dict[str, dict]:
        """Apply a batch of settings in fixed order; return ``{cap: {"ok", "error"?}}``.

        Each cap goes through the normal validate -> ``_execute`` path (slot lock + devlock),
        one at a time, so the single-owner invariant on the control line is preserved. A
        failing cap does not abort the rest. Does NOT check ``slot_busy`` (callers do).
        """
        results: dict[str, dict] = {}
        descriptor = self._descriptor(slot, module)
        if descriptor is None:
            code = proto.UNKNOWN_SLOT if slot not in self._controls else proto.UNKNOWN_MODULE
            return {
                name: {"ok": False, "error": {"code": code, "msg": f"{slot}/{module}"}}
                for name in self._PRESET_ORDER
                if name in values
            }
        if (slot, module) in self._virtual:
            # Virtual modules (audio-router) have their own command handler; _execute would
            # only snapshot their state and report a false success without setting anything.
            return {
                name: {"ok": False, "error": {"code": proto.WRONG_OP, "msg": "virtual module"}}
                for name in self._PRESET_ORDER
                if name in values
            }
        caps = desc.index_capabilities(descriptor)
        # Bail-out: a whole-device failure (timeout / slot paused / slot gone) would repeat for
        # every remaining cap (up to 5 x slot_command_timeout while the control loop is
        # blocked), so the remaining caps inherit that error instead of being attempted.
        abort: dict | None = None
        for name in self._PRESET_ORDER:
            if name not in values:
                continue
            if abort is not None:
                results[name] = {"ok": False, "error": dict(abort)}
                continue
            value = values[name]
            cap = caps.get(name)
            try:
                desc.validate_command(cap, "set", value)
            except proto.ProtocolError as exc:
                results[name] = {"ok": False, "error": {"code": exc.code, "msg": exc.msg}}
                continue
            token = desc.format_value(cap["type"], value)
            try:
                res = await self._execute(slot, module, "set", name, token)
            except Exception:  # noqa: BLE001 — one cap must not abort the batch
                logger.exception("broker: apply_preset %s/%s %s raised", slot, module, name)
                results[name] = {"ok": False, "error": {"code": "internal_error", "msg": ""}}
                abort = results[name]["error"]
                continue
            if res.get("ok"):
                results[name] = {"ok": True, "value": res.get("value")}
            else:
                code = res.get("error", proto.TIMEOUT)
                results[name] = {"ok": False, "error": {"code": code, "msg": ""}}
                if code in (proto.TIMEOUT, "updating", proto.UNKNOWN_SLOT):
                    abort = results[name]["error"]
        return results

    async def handle_apply_preset(self, msg: dict) -> None:
        request_id = msg.get("request_id")
        slot = msg.get("slot")
        module = msg.get("module")
        values = msg.get("values")
        if not (
            (isinstance(request_id, str) and request_id)
            or (isinstance(request_id, int) and not isinstance(request_id, bool))
        ):
            logger.debug("broker: dropping apply_preset with invalid request_id %r", request_id)
            return
        if (
            not _valid_addr(slot, module)
            or not isinstance(values, dict)
            or not any(k in values for k in self._PRESET_ORDER)
            or any(k not in self._PRESET_ORDER for k in values)
        ):
            await self._send(
                proto.build_result(
                    request_id, False, error=(proto.VALIDATION_FAILED, "malformed apply_preset")
                )
            )
            return
        if self.slot_busy(slot):
            await self._send(proto.build_result(request_id, False, error=("ptt_active", "")))
            return
        if slot in self.scanner.active_slots():
            await self.scanner.hold("manual")
        results = await self.apply_preset(slot, module, values)
        all_ok = all(r["ok"] for r in results.values())
        # Per-cap outcome only (no echoed values); the state frame carries the values.
        value = {n: {k: v for k, v in r.items() if k != "value"} for n, r in results.items()}
        reply = proto.build_result(request_id, all_ok, value=value, error=("preset_failed", ""))
        if not all_ok:
            # build_result drops `value` on failure; the per-cap detail is the point here.
            reply["value"] = value
        await self._send(reply)
        ok_values = {n: r["value"] for n, r in results.items() if r["ok"]}
        if ok_values:
            values = await self._settings_snapshot(slot, module, ok_values)
            await self._send(proto.build_state(slot, module, values, self._ts()))

    _READBACK_BUDGET_S = 3.0

    async def _settings_snapshot(self, slot, module, fallback: dict) -> dict:
        """Read back every ``setting`` capability of a physical module (station = truth).

        One FW setting can move others (``frequency`` sets rx+tx), so reporting only what was
        set leaves the browser stale. Per-cap ``get`` failures are logged and omitted; the
        values the caller already knows (*fallback*) are kept for caps that could not be read.
        No readback while the slot is keyed / being keyed (never add serial traffic or delay
        on the PTT path) or paused for a module-firmware flash.
        """
        values = dict(fallback)
        # handle() is awaited serially by the control loop, so a readback delays any queued
        # frame (e.g. PTT on); bound the whole snapshot.
        deadline = time.monotonic() + self._READBACK_BUDGET_S
        descriptor = self._descriptor(slot, module)
        if descriptor is None or (slot, module) in self._virtual:
            return values
        for cap in descriptor.get("capabilities") or []:
            if not isinstance(cap, dict) or cap.get("kind") != "setting":
                continue
            name = cap.get("name")
            if not isinstance(name, str) or not name:
                continue
            if self.slot_busy(slot) or slot_pause.is_paused(slot) or time.monotonic() >= deadline:
                break
            try:
                result = await self._execute(slot, module, "get", name, None)
            except Exception:  # noqa: BLE001 — a readback failure must not break the state frame
                logger.exception("broker: readback of %s/%s/%s raised", slot, module, name)
                continue
            if result.get("ok"):
                values[name] = result.get("value")
            else:
                if result.get("error") in (proto.TIMEOUT, "updating", proto.UNKNOWN_SLOT):
                    # Whole-device failure: don't repeat it per cap (mirrors apply_preset).
                    logger.warning("broker: readback of %s/%s aborted: %s", slot, module, result)
                    break
                logger.warning(
                    "broker: settings readback of %s/%s/%s failed: %s",
                    slot,
                    module,
                    name,
                    result.get("error"),
                )
        return values

    # --- scanner -------------------------------------------------------------------
    @staticmethod
    def _valid_scan_id(scan_id) -> bool:
        return isinstance(scan_id, str) and 0 < len(scan_id) <= 64

    async def handle_scan_start(self, msg: dict) -> None:
        scan_id = msg.get("scan_id")
        if not self._valid_scan_id(scan_id):
            logger.debug("broker: dropping scan_start with invalid scan_id %r", scan_id)
            return
        entries = scan.parse_entries(msg.get("entries"))
        if not entries:
            # Answer with a terminal state so the server can drop its ActiveScan row.
            reason = "invalid_scan" if entries is None else "empty_scan_list"
            await self._send(
                proto.build_scan_state(
                    scan_id, "stopped", 0, None, None, None, self._ts(), reason=reason
                )
            )
            return
        await self.scanner.start(
            scan_id,
            entries,
            scan.clamp_window(msg.get("listen_s"), scan.LISTEN_RANGE_S, 2.0),
            scan.clamp_window(msg.get("hang_s"), scan.HANG_RANGE_S, 5.0),
        )

    async def handle_scan_update(self, msg: dict) -> None:
        entries = scan.parse_entries(msg.get("entries"))
        if entries is None:
            logger.warning("broker: ignoring malformed scan_update")
            return
        await self.scanner.update(msg.get("scan_id"), entries)

    async def handle_scan_control(self, msg: dict) -> None:
        await self.scanner.control(msg.get("scan_id"), msg.get("action"))

    async def _scan_read_carrier(self, slot, module) -> dict:
        return await self._execute(slot, module, "get", "carrier", None)

    async def _scan_set_tx_route(self, slot, module) -> None:
        """Point the audio-router's tx_route at the scanned module (spec §7.4)."""
        routers = [vm for vm in self._virtual.values() if vm.module_id == AUDIO_ROUTER_ID]
        router = routers[0] if routers else None
        if router is None:
            return
        result = await router.handle_command("set", "tx_route", {"slot": slot, "module": module})
        if result.get("ok"):
            # Mirrored like a tx_route command's state frame, so the server follows the route.
            await self._send(
                proto.build_state(
                    router.slot, router.module_id, {"tx_route": result.get("value")}, self._ts()
                )
            )

    async def _handle_virtual_command(
        self, request_id, slot, module, vm, op, capability, value
    ) -> None:
        try:
            result = await vm.handle_command(op, capability, value)
        except Exception:  # noqa: BLE001 — a virtual handler must not break the control link
            logger.exception("broker: virtual module %s/%s handler raised", slot, module)
            await self._send(
                proto.build_result(
                    request_id, False, error=(proto.VALIDATION_FAILED, "handler error")
                )
            )
            return
        if result.get("ok"):
            await self._send(proto.build_result(request_id, True, value=result.get("value")))
            await self._send(
                proto.build_state(slot, module, {capability: result.get("value")}, self._ts())
            )
        else:
            err = result.get("error", (proto.VALIDATION_FAILED, ""))
            code, emsg = err if isinstance(err, tuple) else (err, "")
            await self._send(proto.build_result(request_id, False, error=(code, emsg)))

    async def emit_inventory(self) -> None:
        slots_out = []
        # Deterministic order: sort by slot number.
        by_slot: dict[int, list] = {}
        for (slot, module), descriptor in self._descriptors.items():
            by_slot.setdefault(slot, []).append((module, descriptor))
        for slot in sorted(by_slot):
            modules_out = []
            for module, descriptor in by_slot[slot]:
                caps = descriptor.get("capabilities", [])
                if not isinstance(caps, list):
                    caps = []
                vm = self._virtual.get((slot, module))
                if vm is not None:
                    # Virtual modules have no control device; snapshot their own state
                    # instead of polling a serial line. state() may shell out (the
                    # audio-router enumerates PipeWire nodes), so run it off the event
                    # loop to keep the control WebSocket responsive during inventory.
                    loop = asyncio.get_running_loop()
                    state = await loop.run_in_executor(None, vm.state)
                    modules_out.append(
                        {
                            "module": module,
                            "identity": descriptor.get("identity", {}),
                            "capabilities": caps,
                            "state": state,
                        }
                    )
                    continue
                state = {}
                # A paused slot is being flashed: never touch its control device.
                paused = slot_pause.is_paused(slot)
                for cap in [] if paused else caps:
                    if not isinstance(cap, dict):
                        continue
                    if cap.get("kind") != "setting":
                        continue
                    name = cap.get("name")
                    if not isinstance(name, str) or not name:
                        continue
                    result = await self._execute(slot, module, "get", name, None)
                    if result.get("ok"):
                        state[name] = result.get("value")
                module_out = {
                    "module": module,
                    "identity": descriptor.get("identity", {}),
                    "capabilities": caps,
                    "state": state,
                }
                if "status" in descriptor:
                    module_out["status"] = descriptor["status"]
                modules_out.append(module_out)
            slots_out.append({"slot": slot, "modules": modules_out})
        await self._send(proto.build_inventory(slots_out, features=self._features()))

    def _features(self) -> list[str] | None:
        host = self._decoder_host
        if host is None:
            return None
        features = [decoders.FEATURE]
        # The server shows the SSTV section (RX and TX) only for agents advertising "sstv".
        if self._sstv_tx is not None and decoders.SSTV_FEATURE in getattr(host, "decoders", ()):
            features.append(decoders.SSTV_FEATURE)
        return features

    async def _execute(self, slot, module, op, capability, token, *, failsafe=False) -> dict:
        """Run one command on the slot's control device.

        ``failsafe=True`` (PTT unkey only) bypasses the module-firmware pause guard: driving the
        transmitter low is the safety action and must always reach the device. It is still
        serialized against the flasher by the process-wide devlock inside SlotControl.
        """
        vm = self._virtual.get((slot, module))
        if vm is not None:
            # Virtual modules (e.g. the audio-router on a synthetic slot) have no control
            # device: _control_path() returns None for them, so building a serial transport
            # would os.open(None) and raise a TypeError that the telemetry poll logs ~1×/s
            # (RC#2). The command and inventory paths already divert virtual modules; the
            # telemetry poll reaches _execute directly, so guard here too. Snapshot the
            # module's own state off the event loop (state() may shell out to PipeWire/udev).
            return await self._execute_virtual(vm, capability)
        if not failsafe and slot_pause.is_paused(slot):
            # The slot is paused for a module firmware update: the flasher owns (or is
            # re-enumerating) its control device. Fail fast — no slot lock, no executor, no
            # device lock wait — so commands and telemetry polls never contend with the flash.
            return {"ok": False, "error": "updating"}
        control_path = self._control_path(slot)
        if control_path is None:
            # The slot is not currently in inventory — it dropped on a re-discovery, or the
            # module was physically removed. A telemetry subscription armed while it was
            # present keeps polling (so it self-heals when the slot returns), and reaches
            # _execute directly. Fail closed here: building SlotControl(None) would os.open(
            # None) and raise TypeError once per cap per tick (~1×/s) — the physical-module
            # twin of the virtual-module RC#2 guard above.
            return {"ok": False, "error": proto.UNKNOWN_SLOT}
        transport = self._transport_factory(control_path)
        loop = asyncio.get_running_loop()
        lock = self._slot_locks.get(slot)
        if lock is None:
            lock = asyncio.Lock()
            self._slot_locks[slot] = lock
        # Serialize per-slot device I/O so a telemetry poll and a command never
        # interleave their framing on the same serial/pty line.
        async with lock:
            # Re-check after queueing behind the slot lock: module_ota may have paused the
            # slot while this call waited for an in-flight opener, and its barrier only
            # drains that in-flight opener — not calls queued behind it.
            if not failsafe and slot_pause.is_paused(slot):
                return {"ok": False, "error": "updating"}
            call = functools.partial(transport.execute, module, op, capability, token, self._trace)
            if not failsafe and isinstance(transport, SlotControl):
                # ... and once more under the process-wide devlock, right before the open,
                # closing the window between this check and the device lock.
                call = functools.partial(call, abort_if=lambda: slot_pause.is_paused(slot))
            return await loop.run_in_executor(None, call)

    async def rediscover(self, discover_fn):
        """Run the blocking slot scan *discover_fn* and return its result.

        Re-discovery probes the same single control serial that telemetry polls and commands
        drive through :meth:`_execute`. Run concurrently, a re-scan and an in-flight poll tick
        would interleave their framing on the wire: the poll's ``MODULE-RESULT`` lands inside
        the probe's ``MODULE-LIST``/``MODULE-DESCRIBE`` reply, ``probe_slot`` gives up, and the
        slot flaps out of inventory. That mutual exclusion is now enforced per device by the
        process-wide ``devlock.control_device_lock`` — EVERY opener (``probe_slot`` AND
        ``SlotControl.execute``) holds it around its whole open→close lifecycle, so a probe and
        a poll on the *same* control path can never be on the wire together, across threads.

        Therefore this scan does NOT hold the broker's per-slot :attr:`_slot_locks`. Those
        remain purely an intra-loop command/poll serializer inside :meth:`_execute`. Acquiring
        every one of them for the whole sequential scan would instead create cross-slot
        head-of-line blocking: ``discover_slots`` probes paths one at a time (seconds each, plus
        up to the device-lock budget if a path is busy), so one slow or unresponsive slot would
        stall commands and telemetry on every *healthy* slot past the server's command deadline
        (Copilot #151 r3). Per-slot device serialization is the device lock's job; the scan just
        runs.

        Cancellation safety: ``_rediscovery_loop`` cancels this coroutine on disconnect. A
        cancel arriving mid-scan unblocks the ``await`` immediately, but the blocking
        ``discover_fn`` is still running in its executor thread (still holding a device lock).
        Shield the scan future and, if cancelled, wait for it to drain before re-raising, so no
        orphaned scan outlives this call to collide with the next connection's discovery.
        """
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, discover_fn)
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            await asyncio.wait({fut})
            raise

    async def _execute_virtual(self, vm, capability) -> dict:
        """Read a virtual module's telemetry capability from its own ``state()`` snapshot.

        Mirrors :meth:`emit_inventory`: ``state()`` may shell out (the audio-router
        enumerates PipeWire nodes / ALSA cards), so it runs off the event loop. A missing
        capability fails closed so the poll loop simply skips it — never a serial open.
        """
        loop = asyncio.get_running_loop()
        try:
            state = await loop.run_in_executor(None, vm.state)
        except Exception:  # noqa: BLE001 — a virtual snapshot must not break the control link
            logger.exception(
                "broker: virtual module state() raised for slot %r module %r cap %r",
                getattr(vm, "slot", None),
                getattr(vm, "module_id", None),
                capability,
            )
            return {"ok": False, "error": proto.VALIDATION_FAILED}
        if isinstance(state, dict) and capability in state:
            return {"ok": True, "value": state[capability]}
        # The module is known; the capability is not present in its snapshot.
        return {"ok": False, "error": proto.UNKNOWN_CAPABILITY}

    # --- telemetry subscription --------------------------------------------
    def _poll_interval_s(self, slot, module) -> float | None:
        sub = self._subscriptions.get((slot, module))
        return sub["interval_s"] if sub else None

    def _telemetry_caps(self, slot, module, requested):
        descriptor = self._descriptor(slot, module)
        if descriptor is None:
            return {}, self._telemetry_min_floor_ms / 1000.0
        caps = desc.index_capabilities(descriptor)
        valid, min_interval_ms = {}, self._telemetry_min_floor_ms
        for name in requested:
            cap = caps.get(name)
            if cap is None or cap.get("kind") != "telemetry":
                logger.debug("broker: ignoring non-telemetry subscribe cap %r", name)
                continue
            valid[name] = cap
            min_interval_ms = max(
                min_interval_ms, desc.min_interval_ms(cap, self._telemetry_default_interval_ms)
            )
        return valid, min_interval_ms / 1000.0

    async def handle_subscribe(self, msg: dict) -> None:
        slot, module = msg.get("slot"), msg.get("module")
        if not _valid_addr(slot, module):
            logger.debug(
                "broker: ignoring subscribe with malformed addr slot=%r module=%r", slot, module
            )
            return
        requested = _as_str_list(msg.get("capabilities"))
        raw_interval = msg.get("interval_ms")
        if (
            isinstance(raw_interval, bool)
            or not isinstance(raw_interval, (int, float))
            or raw_interval <= 0
        ):
            interval_s = self._telemetry_default_interval_ms / 1000.0
        else:
            interval_s = raw_interval / 1000.0

        valid, _ = self._telemetry_caps(slot, module, requested)
        if not valid:
            return  # nothing pollable; no subscriber => no poll

        key = (slot, module)
        existing = self._subscriptions.get(key)
        caps = set(valid) | (existing["caps"] if existing else set())

        # Clamp over the FULL merged cap set (spec §6: max across all subscribed caps).
        # Store the raw requested_s (before clamp) so unsubscribe can recompute correctly.
        _, min_interval_s = self._telemetry_caps(slot, module, caps)
        effective = max(interval_s, min_interval_s)
        if existing and existing["task"] is not None:
            existing["task"].cancel()
            try:
                await existing["task"]
            except (asyncio.CancelledError, Exception):
                pass
        task = asyncio.ensure_future(self._poll_loop(slot, module, effective))
        self._subscriptions[key] = {
            "caps": caps,
            "requested_s": interval_s,
            "interval_s": effective,
            "task": task,
        }

    async def handle_unsubscribe(self, msg: dict) -> None:
        slot, module = msg.get("slot"), msg.get("module")
        if not _valid_addr(slot, module):
            logger.debug(
                "broker: ignoring unsubscribe with malformed addr slot=%r module=%r", slot, module
            )
            return
        key = (slot, module)
        sub = self._subscriptions.get(key)
        if not sub:
            return
        sub["caps"] -= set(_as_str_list(msg.get("capabilities")))
        if sub["task"] is not None:
            sub["task"].cancel()
            try:
                await sub["task"]
            except (asyncio.CancelledError, Exception):
                pass
        if sub["caps"]:
            # Fix 2+3: recompute effective interval over the REMAINING cap set (spec §6).
            _, min_interval_s = self._telemetry_caps(slot, module, sorted(sub["caps"]))
            effective = max(sub["requested_s"], min_interval_s)
            sub["interval_s"] = effective
            sub["task"] = asyncio.ensure_future(self._poll_loop(slot, module, effective))
        else:
            del self._subscriptions[key]

    async def _poll_loop(self, slot, module, interval_s: float) -> None:
        try:
            while True:
                sub = self._subscriptions.get((slot, module))
                if not sub or not sub["caps"]:
                    return
                values = {}
                for cap_name in sorted(sub["caps"]):
                    try:
                        result = await self._execute(slot, module, "get", cap_name, None)
                    except Exception:
                        logger.exception(
                            "broker: execute error in telemetry poll for slot %s module %s cap %s",
                            slot,
                            module,
                            cap_name,
                        )
                        continue
                    if result.get("ok"):
                        values[cap_name] = result.get("value")
                if values:
                    await self._send(proto.build_state(slot, module, values, self._ts()))
                await asyncio.sleep(interval_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("broker: telemetry poll failed for slot %s module %s", slot, module)

    # --- PTT dead-man ----------------------------------------------------------
    def slot_busy(self, slot: int) -> bool:
        """True while any module on *slot* is keyed, being keyed, or being unkeyed, or an SSTV
        transmission owns the slot (from its ack on, download included). Loop-only."""
        return self._keyed(slot) or (self._sstv_tx is not None and self._sstv_tx.owns(slot))

    def _sstv_reserves_scanned_slot(self) -> bool:
        # Scanner predicate: an SSTV session that has not keyed yet (download) only parks a
        # scan that would retune ITS slot; once keyed, _sstv_ptt parks every scan like a voice
        # key does.
        s = self._sstv_tx.active if self._sstv_tx is not None else None
        return s is not None and s.slot in self.scanner.active_slots()

    def _keyed(self, slot: int) -> bool:
        return any(
            s == slot
            for s, _ in (*self._ptt, *self._ptt_inflight, *self._unkeying, *self._sstv_ptt)
        )

    @staticmethod
    def _is_ptt_cap(cap: dict) -> bool:
        # Generic: a bool action named 'ptt' in the platform vocabulary — no module id.
        return (
            cap.get("kind") == "action" and cap.get("type") == "bool" and cap.get("name") == "ptt"
        )

    def _arm_dead_man(self, slot, module, capability) -> None:
        self._disarm_dead_man(slot, module)
        task = asyncio.ensure_future(self._dead_man(slot, module, capability))
        self._ptt[(slot, module)] = {"cap": capability, "task": task}

    def _disarm_dead_man(self, slot, module) -> None:
        entry = self._ptt.pop((slot, module), None)
        if entry and entry["task"] is not None:
            entry["task"].cancel()

    async def _dead_man(self, slot, module, capability) -> None:
        try:
            await asyncio.sleep(self._dead_man_timeout)
        except asyncio.CancelledError:
            raise
        self._ptt.pop((slot, module), None)
        await self._unkey(slot, module, capability, "keepalive_timeout")

    async def handle_keepalive(self, msg: dict) -> None:
        slot, module = msg.get("slot"), msg.get("module")
        if not _valid_addr(slot, module):
            logger.debug(
                "broker: ignoring keepalive with malformed addr slot=%r module=%r", slot, module
            )
            return
        entry = self._ptt.get((slot, module))
        if not entry:
            return  # nothing keyed — keepalive is a no-op
        self._arm_dead_man(slot, module, entry["cap"])

    async def _unkey(self, slot, module, capability, reason) -> None:
        # Fail-safe: try to drive the module low, then always announce it.
        self._unkeying.add((slot, module))
        try:
            result = await self._execute(slot, module, "do", capability, "false", failsafe=True)
        finally:
            self._unkeying.discard((slot, module))
        if not result.get("ok"):
            logger.warning(
                "broker: fail-safe PTT unkey on slot %s module %s not confirmed (%s)",
                slot,
                module,
                result.get("error"),
            )
        await self._send(proto.build_event(slot, module, "ptt_auto_unkey", {"reason": reason}))

    # --- SSTV diagnostic capture ---------------------------------------------------
    async def handle_sstv_rx_dump(self, msg: dict) -> None:
        rid = msg.get("request_id")
        if not self._valid_rid(rid):
            logger.warning("broker: dropping sstv_rx_dump without request_id")
            return
        if self._sstv_diag is None:
            await self._send(proto.build_result(rid, False, error=("unsupported", "")))
            return
        # Own task: the dump (up to 20 s) and the upload (up to 60 s) must not stall the
        # control receive loop.
        self._spawn_decoder_task(self._sstv_diag.handle(self._send, self._decoder_host, msg))

    # --- SSTV TX (station-owned PTT) -------------------------------------------
    async def handle_sstv_tx_start(self, msg: dict) -> None:
        rid = msg.get("request_id")
        if not self._valid_rid(rid):
            logger.warning("broker: dropping sstv_tx_start without request_id")
            return
        if self._sstv_tx is None:
            await self._send(proto.build_result(rid, False, error=("unsupported", "")))
            return
        slot, module = msg.get("slot"), msg.get("module")
        if self._valid_slot(slot) and slot_pause.is_paused(slot):
            await self._send(proto.build_result(rid, False, error=("updating", "")))
            return
        await self._sstv_tx.handle_start(self, self._send, msg)
        if self._sstv_tx.owns(slot) and slot in self.scanner.active_slots():
            # The session owns the slot from its ack on: park the scan now, so it can never
            # retune the radio between the download and the key.
            await self.scanner.hold("ptt", keyed=(slot, module))

    async def key_session(self, slot, module) -> str | None:
        """Key *module* for a station-owned transmission. Returns an error code or None.

        Unlike a voice ``do ptt true`` this arms no keepalive dead-man: the caller owns the
        PTT and MUST call :meth:`unkey_session` on every exit path. Refused while anything
        on the slot is keyed (voice PTT or another key_session).
        """
        if not _valid_addr(slot, module) or (slot, module) in self._virtual:
            return proto.VALIDATION_FAILED
        descriptor = self._descriptor(slot, module)
        if descriptor is None:
            return proto.UNKNOWN_SLOT if slot not in self._controls else proto.UNKNOWN_MODULE
        cap = desc.index_capabilities(descriptor).get("ptt")
        if cap is None or not self._is_ptt_cap(cap):
            return proto.UNKNOWN_CAPABILITY
        if self._keyed(slot):
            return "slot_busy"
        # Claimed synchronously with the busy check: no voice key can slip in between.
        self._sstv_ptt.add((slot, module))
        try:
            await self.scanner.hold("ptt", keyed=(slot, module))
            result = await self._execute(slot, module, "do", "ptt", "true")
        except Exception:
            logger.exception("broker: SSTV key on slot %s module %s raised", slot, module)
            if not await self.unkey_session(slot, module, "key_failed"):
                return "unkey_unconfirmed"
            return "key_failed"
        except BaseException:  # cancellation: still drive it low, then propagate
            await self.unkey_session(slot, module, "key_failed")
            raise
        if not result.get("ok"):
            error = result.get("error") or proto.TIMEOUT
            if error in self._KEY_NEVER_SENT:
                # Refused before the device was opened: nothing to drive low, and a failsafe
                # write would hit a line the module flasher owns.
                self._sstv_ptt.discard((slot, module))
            elif not await self.unkey_session(slot, module, "key_failed"):
                # A timed-out (or otherwise failed) key may still have landed, and the
                # failsafe unkey was not confirmed either: report that, not the key error.
                return "unkey_unconfirmed"
            return error
        return None

    # _execute refuses these before opening the control device.
    _KEY_NEVER_SENT = frozenset(("updating", proto.UNKNOWN_SLOT))

    async def unkey_session(self, slot, module, reason) -> bool:
        """Fail-safe unkey of a :meth:`key_session` PTT (one retry). Returns False if the
        module never confirmed it. No-op (True) if no session holds it. The slot stays busy
        until the unkey attempts are over."""
        if (slot, module) not in self._sstv_ptt:
            return True
        result: dict = {}
        try:
            for _attempt in range(2):
                try:
                    result = await self._execute(slot, module, "do", "ptt", "false", failsafe=True)
                except Exception as exc:  # noqa: BLE001 — a raising attempt still gets the retry
                    logger.warning("broker: SSTV unkey attempt raised: %r", exc)
                    result = {"ok": False, "error": type(exc).__name__}
                if result.get("ok"):
                    return True
        finally:
            self._sstv_ptt.discard((slot, module))
        logger.error(
            "broker: SSTV unkey (%s) on slot %s module %s NOT confirmed (%s)",
            reason,
            slot,
            module,
            result.get("error"),
        )
        return False

    async def on_disconnect(self) -> None:
        # Station-owned SSTV TX: losing the link means losing the operator's way to stop the
        # transmitter, so it stops (SSTV spec §5.4 step 7). Signalled now, awaited after the
        # voice unkeys below so they are not delayed by the SSTV teardown.
        if self._sstv_tx is not None:
            self._sstv_tx.request_abort("ws_disconnect")
        cancelled_tasks = []
        for (slot, module), entry in list(self._ptt.items()):
            if entry["task"] is not None:
                entry["task"].cancel()
                cancelled_tasks.append(entry["task"])
            del self._ptt[(slot, module)]
            await self._unkey(slot, module, entry["cap"], "ws_disconnect")
        if self._sstv_tx is not None:
            await self._sstv_tx.wait_idle()
        # Dead-man (spec §7.2): no server, no scan — the module stays on its current entry.
        await self.scanner.stop("disconnect")
        for task in cancelled_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self.stop()

    async def stop(self) -> None:
        await self.scanner.stop("shutdown")
        tasks = []
        for sub in list(self._subscriptions.values()):
            if sub["task"] is not None:
                sub["task"].cancel()
                tasks.append(sub["task"])
        self._subscriptions.clear()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        # Cancel any armed PTT dead-man timers (do NOT unkey — on_disconnect's job).
        ptt_tasks = []
        for entry in list(self._ptt.values()):
            if entry["task"] is not None:
                entry["task"].cancel()
                ptt_tasks.append(entry["task"])
        self._ptt.clear()
        for task in ptt_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
