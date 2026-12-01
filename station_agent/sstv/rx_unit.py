"""SSTV decoder unit: ``python3 -m station_agent.sstv.rx_unit --port P --rate R``.

Runs inside the sandboxed ``oe5xrx-decoder@sstv-slotN`` unit. Reads s16le mono
audio from stdin (``pw-record --raw``), decodes it with ``StreamDecoder`` and
serves the events on ``127.0.0.1:P`` as newline-delimited UTF-8 JSON:

    {"t":"start","mode":"<key>","width":W,"height":H}
    {"t":"row","i":N,"rgb":"<base64 of width*3 bytes>"}
    {"t":"end","complete":bool,"rows":N}

The unit keeps the last ``RING_SECONDS`` of its raw input in a ring buffer
(diagnostics). A client may send commands, one JSON object per line (anything
else, unknown commands and lines over ``MAX_COMMAND_BYTES`` are ignored):

    {"t":"dump"}

streams the buffered audio as a WAV file (PCM 16-bit mono, oldest first),
interleaved with the normal events (each line stays intact):

    {"t":"dump_begin","bytes":N,"rate":R,"seconds":S}
    {"t":"dump_chunk","data":"<base64, at most DUMP_CHUNK_BYTES raw>"}  (repeated)
    {"t":"dump_end","sha256":"<hex of the WAV bytes>"}

One dump at a time; a request while one is streaming is ignored. No file
system is involved.

One client at a time; a new connection replaces the old one (the agent
reconnects after a hiccup) and, if a picture is being received, first gets
its ``start`` and every row so far again (the agent builds the final picture
from the rows, so a reconnect must not leave holes). Events while
no client is connected are dropped (live only). Exit 0 on stdin EOF (after a
final ``end`` for a running picture), 2 on bad arguments (the unit's
``RestartPreventExitStatus=2``).
"""

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import struct
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import decoder as decoder_module
from .decoder import End, Row, Start, StreamDecoder

logger = logging.getLogger(__name__)

SSTV_PORT_BASE = 8200  # port = SSTV_PORT_BASE + slot (APRS uses 8100 + slot)
HOST = "127.0.0.1"
CHUNK_MS = 20
MAX_CLIENT_BUFFER = 4 * 1024 * 1024  # a client this far behind is dropped
DRAIN_TIMEOUT_S = 5.0
RING_SECONDS = 180  # diagnostic ring buffer of the raw input (2.88 MB at 8 kHz)
DUMP_CHUNK_BYTES = 24 * 1024  # raw bytes per dump_chunk (~32 KiB base64; agent line limit 64 KiB)
MAX_COMMAND_BYTES = 1024  # longer command lines are ignored as a whole


class _ArgumentError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never sys.exit() from inside main()
        raise _ArgumentError(message)


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError(value)
    return port


def _rate(value: str) -> int:
    rate = int(value)
    if not 6000 <= rate <= 192000:
        raise ValueError(value)
    return rate


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="python3 -m station_agent.sstv.rx_unit", add_help=False)
    parser.add_argument("--port", type=_port, required=True)
    parser.add_argument("--rate", type=_rate, required=True)
    return parser.parse_args(argv)


def _line(event) -> bytes:
    if isinstance(event, Row):
        obj = {"t": "row", "i": event.index, "rgb": base64.b64encode(event.rgb).decode("ascii")}
    elif isinstance(event, Start):
        m = event.mode
        obj = {"t": "start", "mode": m.key, "width": m.width, "height": m.height}
    else:
        obj = {"t": "end", "complete": event.complete, "rows": event.rows}
    return json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"


def _json_line(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"


def wav_bytes(pcm: bytes, rate: int) -> bytes:
    """A complete WAV file (RIFF, PCM 16-bit mono) around s16le ``pcm``."""
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        rate,
        rate * 2,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


class _CommandParser:
    """Splits client input into JSON-object commands. Memory stays bounded:
    a line longer than MAX_COMMAND_BYTES is skipped up to its newline."""

    def __init__(self):
        self._buf = b""
        self._skipping = False

    def feed(self, data: bytes) -> list[dict]:
        out = []
        self._buf += data
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                if len(self._buf) > MAX_COMMAND_BYTES:
                    self._buf = b""
                    self._skipping = True
                return out
            line, self._buf = self._buf[:nl], self._buf[nl + 1 :]
            if self._skipping:
                self._skipping = False
                continue
            if len(line) > MAX_COMMAND_BYTES:
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(obj, dict) and isinstance(obj.get("t"), str):
                out.append(obj)


def _drop(writer: asyncio.StreamWriter) -> None:
    """Close without flushing. ``close()`` keeps a non-reading connection open
    until its buffer drains, and ``server.wait_closed()`` waits for every
    connection, so a stalled client would keep the unit from ever exiting."""
    writer.transport.abort()


class RxUnit:
    def __init__(self, port: int, rate: int, stdin, *, ring_seconds: int | None = None):
        self.port = port
        self.rate = rate
        self._stdin = stdin
        self._decoder = StreamDecoder(rate)
        self._chunk_bytes = rate * CHUNK_MS // 1000 * 2
        self._rest = b""
        self._client: asyncio.StreamWriter | None = None
        # Lines of the picture being received (start + rows), replayed to a new
        # client. Bounded by the largest picture: PD 180, ~1.3 MB.
        self._replay: list[bytes] = []
        self.addresses: list[tuple[str, int]] = []
        # Diagnostic ring of the raw input; only touched in the event-loop thread.
        seconds = RING_SECONDS if ring_seconds is None else ring_seconds
        self.ring_capacity = rate * 2 * seconds
        self._ring = bytearray(self.ring_capacity)
        self._ring_pos = 0  # next write position
        self.ring_total = 0  # bytes appended so far
        self._dump_task: asyncio.Task | None = None

    @property
    def has_client(self) -> bool:
        return self._client is not None

    # -- diagnostic ring ---------------------------------------------------------------

    def _ring_append(self, data: bytes) -> None:
        cap = self.ring_capacity
        self.ring_total += len(data)
        if not data or not cap:
            return
        if len(data) >= cap:
            self._ring[:] = data[-cap:]
            self._ring_pos = 0
            return
        pos = self._ring_pos
        first = min(len(data), cap - pos)
        self._ring[pos : pos + first] = data[:first]
        rest = len(data) - first
        if rest:
            self._ring[:rest] = data[first:]
        self._ring_pos = (pos + len(data)) % cap

    def ring_snapshot(self) -> bytes:
        """The buffered input, oldest first."""
        if self.ring_total < self.ring_capacity:
            return bytes(self._ring[: self.ring_total])
        pos = self._ring_pos
        return bytes(self._ring[pos:]) + bytes(self._ring[:pos])

    def _handle_command(self, cmd: dict, writer: asyncio.StreamWriter) -> None:
        if cmd.get("t") != "dump":
            return
        if self._dump_task is not None and not self._dump_task.done():
            return  # one dump at a time
        # Snapshot now (event-loop thread): the ring never changes under it.
        pcm = self.ring_snapshot()
        self._dump_task = asyncio.ensure_future(self._dump(writer, pcm))

    async def _dump(self, writer: asyncio.StreamWriter, pcm: bytes) -> None:
        wav = wav_bytes(pcm, self.rate)
        seconds = round(len(pcm) / (self.rate * 2), 3)
        logger.info("sstv diagnostic dump: %d bytes (%.1f s)", len(wav), seconds)
        size = DUMP_CHUNK_BYTES
        try:
            writer.write(
                _json_line(
                    {"t": "dump_begin", "bytes": len(wav), "rate": self.rate, "seconds": seconds}
                )
            )
            for i in range(0, len(wav), size):
                if writer.is_closing():
                    return
                data = base64.b64encode(wav[i : i + size]).decode("ascii")
                writer.write(_json_line({"t": "dump_chunk", "data": data}))
                await writer.drain()  # never let the dump approach MAX_CLIENT_BUFFER
            if not writer.is_closing():
                writer.write(
                    _json_line({"t": "dump_end", "sha256": hashlib.sha256(wav).hexdigest()})
                )
        except (ConnectionError, OSError):
            logger.warning("sstv client went away during a dump")

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        old, self._client = self._client, writer
        if old is not None:
            _drop(old)
        if self._replay:
            writer.write(b"".join(self._replay))
        parser = _CommandParser()
        try:
            while data := await reader.read(4096):
                for cmd in parser.feed(data):
                    if not writer.is_closing():
                        self._handle_command(cmd, writer)
        except (ConnectionError, OSError):
            pass
        finally:
            if self._client is writer:
                self._client = None
            if writer.transport.get_write_buffer_size():
                _drop(writer)  # peer half-closed and not reading
            else:
                writer.close()

    def _send(self, lines: list[bytes]) -> None:
        writer = self._client
        if writer is None or not lines:
            return
        if writer.is_closing() or writer.transport.get_write_buffer_size() > MAX_CLIENT_BUFFER:
            logger.warning("sstv client not reading, dropping it")
            self._client = None
            _drop(writer)
            return
        writer.write(b"".join(lines))

    def _step(self) -> tuple[list, bool, bytes]:
        """Read one chunk of stdin and decode it (runs in the executor).
        Returns the events, EOF and the raw usable bytes (for the ring, which
        the event loop appends so a dump never races this thread)."""
        data = self._stdin.read(self._chunk_bytes)
        if not data:
            return self._decode(self._decoder.flush), True, b""
        data = self._rest + data
        usable = len(data) & ~1
        self._rest = data[usable:]
        raw = data[:usable]
        samples = np.frombuffer(raw, dtype="<i2")
        return self._decode(lambda: self._decoder.feed(samples)), False, raw

    def _decode(self, call) -> list:
        """Last line of defence: a decoder bug ends the running picture
        (incomplete) and restarts the decoder instead of killing the unit."""
        try:
            return call()
        except Exception:
            if decoder_module.STRICT:
                raise
            logger.exception("sstv decoder failed; restarting it")
            self._decoder = StreamDecoder(self.rate)
            if self._replay:  # a picture is running: start line + its rows
                return [End(complete=False, rows=len(self._replay) - 1)]
            return []

    def _publish(self, events: list) -> None:
        """Serialise and send (event loop thread, so a reconnect never races it)."""
        lines = []
        for event in events:
            line = _line(event)
            if isinstance(event, Start):
                self._replay = [line]
                logger.info("sstv picture started: %s", event.mode.key)
            elif isinstance(event, End):
                self._replay = []
                logger.info("sstv picture ended: complete=%s rows=%d", event.complete, event.rows)
            else:
                self._replay.append(line)
            lines.append(line)
        self._send(lines)

    async def _close_client(self) -> None:
        """At EOF: give the client up to DRAIN_TIMEOUT_S for the final lines, then close."""
        writer, self._client = self._client, None
        if writer is None:
            return
        dump = self._dump_task

        async def flush() -> None:
            if dump is not None and not dump.done():
                await dump  # a running dump completes before the close
            # drain() only waits for the low-water mark; with limits at 0 it
            # returns once everything (incl. the final "end") is on the socket.
            writer.transport.set_write_buffer_limits(high=0)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        try:
            await asyncio.wait_for(flush(), DRAIN_TIMEOUT_S)
        except (TimeoutError, ConnectionError, OSError):
            logger.warning("sstv client did not take the final lines in time")
            _drop(writer)

    async def run(self, started: Callable[["RxUnit"], None] | None = None) -> int:
        server = await asyncio.start_server(self._on_client, HOST, self.port)
        self.addresses = [sock.getsockname()[:2] for sock in server.sockets]
        if started is not None:
            started(self)
        loop = asyncio.get_running_loop()
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sstv-rx") as pool:
                while True:
                    events, eof, raw = await loop.run_in_executor(pool, self._step)
                    self._ring_append(raw)
                    self._publish(events)
                    if eof:
                        break
            await asyncio.sleep(0)  # let a command that already arrived start its dump
            server.close()  # no new client during the final drain
            await self._close_client()
        finally:
            # wait_closed() waits for every connection: abort whatever is still
            # open (e.g. after an exception in the loop), or the unit never exits.
            server.close()
            server.abort_clients()
            if self._dump_task is not None and not self._dump_task.done():
                self._dump_task.cancel()
            await server.wait_closed()
        return 0


def main(argv: list[str] | None = None, stdin=None, *, started=None) -> int:
    try:
        args = _parse(argv)
    except _ArgumentError as exc:
        print(f"rx_unit: {exc}", file=sys.stderr)
        return 2
    if stdin is None:
        stdin = sys.stdin.buffer
    unit = RxUnit(args.port, args.rate, stdin)
    return asyncio.run(unit.run(started))


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
