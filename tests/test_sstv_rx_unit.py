"""SSTV decoder unit entry point (station_agent/sstv/rx_unit.py)."""

import base64
import io
import json
import os
import socket
import threading
import time

import numpy as np
import pytest

from station_agent.sstv import rx_unit
from station_agent.sstv.encoder import encode
from station_agent.sstv.modes import MODES

SR = 8000


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _picture(m):
    """Smooth gradients (8 kHz SSTV cannot carry per-pixel noise)."""
    x = np.linspace(40, 215, m.width)
    y = np.linspace(40, 215, m.height)[:, None]
    pic = np.stack(
        [
            np.broadcast_to(x, (m.height, m.width)),
            np.broadcast_to(y, (m.height, m.width)),
            np.broadcast_to(255 - x, (m.height, m.width)),
        ],
        axis=2,
    )
    return np.rint(pic).astype(np.uint8)


def _pcm(m, pic, tail_s=0.5):
    return encode(m, pic.tobytes()) + b"\x00\x00" * int(tail_s * SR)


class _Unit:
    """Runs ``rx_unit.main`` in a thread with a pipe as stdin."""

    def __init__(self, port, stdin=None, rate=SR):
        self.port = port
        if stdin is None:
            r, w = os.pipe()
            self.stdin = os.fdopen(r, "rb")
            self.feeder = os.fdopen(w, "wb")
        else:
            self.stdin, self.feeder = stdin, None
        self.rc = None
        self.unit = None
        self.ready = threading.Event()
        argv = ["--port", str(port), "--rate", str(rate)]

        def started(unit):
            self.unit = unit
            self.ready.set()

        def run():
            self.rc = rx_unit.main(argv, stdin=self.stdin, started=started)
            self.ready.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def wait_client(self, timeout=5.0):
        # The unit registers a client asynchronously after accept().
        deadline = time.monotonic() + timeout
        while not self.unit.has_client:
            assert time.monotonic() < deadline, "client never registered"
            time.sleep(0.01)

    def connect(self, timeout=5.0):
        assert self.ready.wait(timeout)
        deadline = time.monotonic() + timeout
        while True:
            try:
                return socket.create_connection(("127.0.0.1", self.port), timeout=10)
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def write(self, data, chunk=SR * 2):
        for i in range(0, len(data), chunk):
            self.feeder.write(data[i : i + chunk])
        self.feeder.flush()

    def close_stdin(self):
        self.feeder.close()

    def join(self, timeout=30):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "rx_unit did not exit"
        return self.rc


def _read_lines(sock):
    buf = b""
    while chunk := sock.recv(65536):
        buf += chunk
    assert buf.endswith(b"\n")
    return [json.loads(line) for line in buf.decode("utf-8").splitlines()]


def test_full_picture_json_sequence():
    m = MODES["robot36"]
    pic = _picture(m)
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(_pcm(m, pic))
    unit.close_stdin()
    lines = _read_lines(sock)
    assert unit.join() == 0

    assert lines[0] == {"t": "start", "mode": "robot36", "width": 320, "height": 240}
    rows = lines[1:-1]
    assert [r["t"] for r in rows] == ["row"] * 240
    assert [r["i"] for r in rows] == list(range(240))
    got = np.frombuffer(b"".join(base64.b64decode(r["rgb"]) for r in rows), dtype=np.uint8)
    got = got.reshape(240, 320, 3).astype(int)
    assert np.mean(np.abs(got - pic.astype(int))) < 8
    assert lines[-1] == {"t": "end", "complete": True, "rows": 240}


def test_eof_mid_picture_ends_incomplete():
    m = MODES["robot36"]
    pcm = encode(m, _picture(m).tobytes())
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(pcm[: len(pcm) // 2])
    unit.close_stdin()
    lines = _read_lines(sock)
    assert unit.join() == 0
    assert lines[0]["t"] == "start"
    assert lines[-1]["t"] == "end" and lines[-1]["complete"] is False
    assert lines[-1]["rows"] == len(lines) - 2


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--port", "8200"],
        ["--port", "x", "--rate", "8000"],
        ["--port", "0", "--rate", "8000"],
        ["--port", "70000", "--rate", "8000"],
        ["--port", "8200", "--rate", "100"],
        ["--port", "8200", "--rate", "8000", "--bogus"],
    ],
)
def test_bad_args_exit_2(argv):
    assert rx_unit.main(argv, stdin=io.BytesIO(b"")) == 2


def test_no_client_does_not_block():
    m = MODES["martin2"]
    unit = _Unit(_free_port(), stdin=io.BytesIO(_pcm(m, _picture(m))))
    assert unit.join(timeout=30) == 0


def test_empty_stdin_exits_0():
    unit = _Unit(_free_port(), stdin=io.BytesIO(b""))
    assert unit.join() == 0


def test_newest_client_replaces_older_and_gets_the_picture_replayed():
    m = MODES["martin2"]
    pcm = _pcm(m, _picture(m))
    unit = _Unit(_free_port())
    first = unit.connect()
    unit.wait_client()
    cut = int((0.91 + 10.0) * SR) * 2  # VIS + 10 s of picture
    unit.write(pcm[:cut])
    # Wait until the first client has seen the start, then reconnect.
    first.settimeout(10)
    seen = b""
    while b'"t":"start"' not in seen and b'"t": "start"' not in seen:
        seen += first.recv(65536)
    second = unit.connect()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:  # the first one is closed by the unit
        try:
            if first.recv(65536) == b"":
                break
        except TimeoutError:
            pass
    unit.write(pcm[cut:])
    unit.close_stdin()
    lines = _read_lines(second)
    assert unit.join() == 0
    assert lines[0] == {"t": "start", "mode": "martin2", "width": 320, "height": 256}
    assert lines[-1] == {"t": "end", "complete": True, "rows": 256}
    # start + every row exactly once: the rows sent to the first client are replayed.
    assert [r["i"] for r in lines[1:-1]] == list(range(256))


def test_listens_on_localhost_only():
    port = _free_port()
    unit = _Unit(port)
    unit.connect().close()
    assert unit.unit.addresses
    assert all(addr == ("127.0.0.1", port) for addr in unit.unit.addresses)
    unit.close_stdin()
    assert unit.join() == 0


def test_port_base():
    assert rx_unit.SSTV_PORT_BASE == 8200


def test_module_entry_point_exit_codes():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    cmd = [sys.executable, "-m", "station_agent.sstv.rx_unit"]
    bad = subprocess.run(cmd + ["--rate", "8000"], cwd=root, capture_output=True, timeout=30)
    assert bad.returncode == 2
    port = str(_free_port())
    ok = subprocess.run(
        cmd + ["--port", port, "--rate", "8000"],
        cwd=root,
        input=b"",
        capture_output=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stderr


def test_client_that_stops_reading_is_dropped():
    # The kernel's localhost socket buffers absorb a whole picture, so drive the
    # policy directly: a client whose write buffer is past the limit is dropped
    # instead of growing the unit's memory (decoding never waits for a client).
    class _Transport:
        def __init__(self, size):
            self.size = size
            self.aborted = False

        def get_write_buffer_size(self):
            return self.size

        def abort(self):
            self.aborted = True

    class _Writer:
        def __init__(self, size):
            self.transport = _Transport(size)
            self.closed = False
            self.written = []

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        def write(self, data):
            self.written.append(data)

    unit = rx_unit.RxUnit(_free_port(), SR, io.BytesIO(b""))
    ok = _Writer(rx_unit.MAX_CLIENT_BUFFER)
    unit._client = ok
    unit._send([b"a\n"])
    assert ok.written == [b"a\n"] and unit.has_client

    stalled = _Writer(rx_unit.MAX_CLIENT_BUFFER + 1)
    unit._client = stalled
    unit._send([b"b\n"])
    # Aborted, not close()d: close() would wait for the stalled buffer to drain.
    assert stalled.transport.aborted and stalled.written == [] and not unit.has_client


def test_exit_with_a_connected_client_that_never_reads():
    m = MODES["robot36"]
    unit = _Unit(_free_port())
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    assert unit.ready.wait(5)
    sock.connect(("127.0.0.1", unit.port))
    unit.wait_client()
    unit.write(_pcm(m, _picture(m)))
    unit.close_stdin()
    assert unit.join() == 0
    sock.close()


def test_drain_timeout_on_exit(monkeypatch):
    import asyncio

    monkeypatch.setattr(rx_unit, "DRAIN_TIMEOUT_S", 0.1)

    class _Transport:
        aborted = False

        def abort(self):
            self.aborted = True

        def set_write_buffer_limits(self, high=None, low=None):
            pass

    class _HangingWriter:
        closed = False
        transport = _Transport()

        async def drain(self):
            await asyncio.sleep(60)

        def close(self):
            self.closed = True

    unit = rx_unit.RxUnit(_free_port(), SR, io.BytesIO(b""))
    writer = _HangingWriter()
    unit._client = writer
    t0 = time.monotonic()
    asyncio.run(unit._close_client())
    assert time.monotonic() - t0 < 5
    assert writer.transport.aborted and not writer.closed and not unit.has_client


@pytest.fixture(autouse=True)
def _strict_decoder(monkeypatch):
    from station_agent.sstv import decoder

    monkeypatch.setattr(decoder, "STRICT", True)


def test_decoder_crash_ends_picture_and_unit_keeps_running(monkeypatch):
    from station_agent.sstv import decoder

    monkeypatch.setattr(decoder, "STRICT", False)
    m = MODES["robot36"]
    pcm = _pcm(m, _picture(m))
    real_feed = decoder.StreamDecoder.feed
    state = {"rows": 0, "crashed": False}

    def feed(self, samples):
        events = real_feed(self, samples)
        state["rows"] += sum(isinstance(e, decoder.Row) for e in events)
        if state["rows"] >= 100 and not state["crashed"]:
            state["crashed"] = True
            raise ValueError("boom")
        return events

    monkeypatch.setattr(decoder.StreamDecoder, "feed", feed)
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(pcm)  # the crash happens during this picture
    unit.write(pcm)  # and the restarted decoder decodes the next one
    unit.close_stdin()
    lines = _read_lines(sock)
    assert unit.join() == 0
    marks = [(ln["t"], ln.get("complete")) for ln in lines if ln["t"] != "row"]
    assert marks == [("start", None), ("end", False), ("start", None), ("end", True)]


def test_unit_exits_with_a_stalled_real_client(monkeypatch):
    # A connected client that never reads: the kernel buffers fill, the final
    # drain times out and the unit must still exit (no hang in wait_closed()).
    monkeypatch.setattr(rx_unit, "DRAIN_TIMEOUT_S", 1.0)
    m = MODES["robot36"]
    pcm = _pcm(m, _picture(m))
    unit = _Unit(_free_port())
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    assert unit.ready.wait(5)
    sock.connect(("127.0.0.1", unit.port))
    unit.wait_client()
    for _ in range(8):
        unit.write(pcm)
    unit.close_stdin()
    t0 = time.monotonic()
    assert unit.join(timeout=30) == 0
    assert time.monotonic() - t0 < 15
    sock.close()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_stdin_error_with_a_connected_client_does_not_hang():
    registered = threading.Event()

    class _BrokenStdin:
        def read(self, n):
            registered.wait(10)  # fail only once the agent is connected
            raise OSError("stdin gone")

    unit = _Unit(_free_port(), stdin=_BrokenStdin())
    sock = unit.connect()
    unit.wait_client()
    registered.set()
    unit.thread.join(10)
    assert not unit.thread.is_alive(), "rx_unit hung after a stdin error"
    assert unit.rc is None  # the error propagated (crash -> systemd restart)
    sock.close()


def test_no_new_client_during_the_final_drain(monkeypatch):
    monkeypatch.setattr(rx_unit, "DRAIN_TIMEOUT_S", 3.0)
    m = MODES["robot36"]
    pcm = _pcm(m, _picture(m))
    unit = _Unit(_free_port())
    stalled = socket.socket()
    stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    assert unit.ready.wait(5)
    stalled.connect(("127.0.0.1", unit.port))
    unit.wait_client()
    for _ in range(8):
        unit.write(pcm)
    unit.close_stdin()
    # The final drain has started once the unit has handed off its client.
    deadline = time.monotonic() + 20
    while unit.unit.has_client:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    try:  # the agent reconnecting during the drain
        late = socket.create_connection(("127.0.0.1", unit.port), timeout=1)
    except OSError:
        late = None  # refused: fine, the unit stopped listening
    t0 = time.monotonic()
    assert unit.join(timeout=20) == 0
    assert time.monotonic() - t0 < 10
    for s in (stalled, late):
        if s:
            s.close()


def test_slow_reader_still_gets_the_final_lines(monkeypatch):
    # At EOF the agent lags (data still queued in the unit's own write buffer):
    # the final drain must deliver everything, including the closing "end".
    monkeypatch.setattr(rx_unit, "DRAIN_TIMEOUT_S", 10.0)
    m = MODES["robot36"]
    pcm = _pcm(m, _picture(m))
    unit = _Unit(_free_port())
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    assert unit.ready.wait(5)
    sock.connect(("127.0.0.1", unit.port))
    unit.wait_client()
    # Tiny kernel send buffer on the unit's side: the backlog stays in userspace.
    server_sock = unit.unit._client.transport.get_extra_info("socket")
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    unit.write(pcm)
    unit.close_stdin()
    time.sleep(1.0)  # not reading until well after EOF
    lines = _read_lines(sock)
    assert unit.join() == 0
    assert lines[-1] == {"t": "end", "complete": True, "rows": 240}
    sock.close()


# -- diagnostic dump (ring buffer of the raw input, streamed on request) ------------------

import hashlib  # noqa: E402
import struct  # noqa: E402


def _noise(seconds, seed=1):
    rng = np.random.default_rng(seed)
    return rng.integers(-3000, 3000, int(seconds * SR), dtype="<i2").tobytes()


def _wait_consumed(unit, total, timeout=60.0):
    deadline = time.monotonic() + timeout
    while unit.unit.ring_total < total:
        assert time.monotonic() < deadline, "unit did not consume the input"
        time.sleep(0.01)


class _LineReader:
    def __init__(self, sock):
        self.sock = sock
        self.buf = b""
        sock.settimeout(20)

    def next(self):
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            assert chunk, "connection closed"
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def until_dump_end(self):
        """All lines up to and including dump_end (raw bytes, parsed)."""
        out = []
        while True:
            raw = self.next()
            msg = json.loads(raw)
            out.append((raw, msg))
            if msg["t"] == "dump_end":
                return out


def _assemble(lines):
    msgs = [m for _, m in lines]
    dump = [m for m in msgs if m["t"].startswith("dump_")]
    assert dump[0]["t"] == "dump_begin" and dump[-1]["t"] == "dump_end"
    assert all(m["t"] == "dump_chunk" for m in dump[1:-1])
    wav = b"".join(base64.b64decode(m["data"]) for m in dump[1:-1])
    return dump[0], wav, dump[-1]


def _parse_wav(wav):
    assert wav[:4] == b"RIFF" and wav[8:16] == b"WAVEfmt "
    riff_size = struct.unpack("<I", wav[4:8])[0]
    assert riff_size == len(wav) - 8
    fmt_len, fmt, ch, rate, byte_rate, align, bits = struct.unpack("<IHHIIHH", wav[16:36])
    assert (fmt_len, fmt, ch, bits, align) == (16, 1, 1, 16, 2)
    assert byte_rate == rate * 2
    assert wav[36:40] == b"data"
    size = struct.unpack("<I", wav[40:44])[0]
    assert size == len(wav) - 44
    return rate, wav[44:]


def test_ring_capacity_defaults_to_180_s():
    assert rx_unit.RING_SECONDS == 180
    unit = rx_unit.RxUnit(_free_port(), SR, io.BytesIO(b""))
    assert unit.ring_capacity == SR * 2 * 180


def test_ring_keeps_exactly_the_last_bytes_with_wraparound():
    unit = rx_unit.RxUnit(_free_port(), SR, io.BytesIO(b""), ring_seconds=1)
    cap = SR * 2
    assert unit.ring_capacity == cap
    assert unit.ring_snapshot() == b""
    data = _noise(3.3)
    fed = b""
    for size in (100, 7000, cap - 3, 2, cap + 10, 12345, 4):
        piece, data = data[:size], data[size:]
        unit._ring_append(piece)
        fed += piece
        assert unit.ring_snapshot() == fed[-cap:]
    assert unit.ring_total == len(fed)


def test_wav_header():
    pcm = _noise(0.5)
    wav = rx_unit.wav_bytes(pcm, SR)
    rate, data = _parse_wav(wav)
    assert rate == SR and data == pcm


def test_dump_streams_a_wav_of_the_last_seconds(monkeypatch):
    monkeypatch.setattr(rx_unit, "RING_SECONDS", 2)
    monkeypatch.setattr(rx_unit, "DUMP_CHUNK_BYTES", 4096)
    pcm = _noise(5.0)
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(pcm)
    _wait_consumed(unit, len(pcm))
    sock.sendall(b'{"t":"dump"}\n')
    lines = _LineReader(sock).until_dump_end()
    begin, wav, end = _assemble(lines)
    rate, data = _parse_wav(wav)
    assert rate == SR
    assert data == pcm[-2 * SR * 2 :]  # byte-exact, oldest first
    assert begin == {"t": "dump_begin", "bytes": len(wav), "rate": SR, "seconds": 2.0}
    assert end == {"t": "dump_end", "sha256": hashlib.sha256(wav).hexdigest()}
    for raw, msg in lines:
        if msg["t"] == "dump_chunk":
            assert len(base64.b64decode(msg["data"])) <= 4096
    unit.close_stdin()
    assert unit.join() == 0


def test_dump_chunk_lines_fit_the_agent_line_limit():
    # The agent reads with MAX_LINE_BYTES (64 KiB): a chunk line must fit with margin.
    raw = 4 * rx_unit.DUMP_CHUNK_BYTES // 3 + 64
    assert rx_unit.DUMP_CHUNK_BYTES <= 24 * 1024
    assert raw < 48 * 1024


def test_dump_of_a_partly_filled_ring():
    pcm = _noise(0.7)
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(pcm)
    _wait_consumed(unit, len(pcm))
    sock.sendall(b'{"t":"dump"}\n')
    begin, wav, end = _assemble(_LineReader(sock).until_dump_end())
    _, data = _parse_wav(wav)
    assert data == pcm
    assert begin["seconds"] == 0.7
    unit.close_stdin()
    assert unit.join() == 0


def test_rows_are_still_delivered_during_a_dump(monkeypatch):
    monkeypatch.setattr(rx_unit, "DUMP_CHUNK_BYTES", 512)
    m = MODES["robot36"]
    pcm = _pcm(m, _picture(m))
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    # A multiple of the unit's read size: a partial last chunk waits for more input.
    step = SR * rx_unit.CHUNK_MS // 1000 * 2
    half = len(pcm) // 2 // step * step
    unit.write(pcm[:half])
    _wait_consumed(unit, half)
    sock.sendall(b'{"t":"dump"}\n')
    unit.write(pcm[half:])
    unit.close_stdin()
    lines = _read_lines(sock)
    assert unit.join() == 0
    kinds = [ln["t"] for ln in lines]
    assert kinds.count("dump_begin") == 1 and kinds.count("dump_end") == 1
    rows = [ln["i"] for ln in lines if ln["t"] == "row"]
    assert rows == list(range(240))
    assert [ln for ln in lines if ln["t"] == "end"] == [
        {"t": "end", "complete": True, "rows": 240}
    ]
    wav = b"".join(base64.b64decode(ln["data"]) for ln in lines if ln["t"] == "dump_chunk")
    _, data = _parse_wav(wav)
    assert len(data) >= half and data == pcm[: len(data)]


def test_garbage_commands_are_ignored_and_one_dump_at_a_time():
    pcm = _noise(0.5)
    unit = _Unit(_free_port())
    sock = unit.connect()
    unit.wait_client()
    unit.write(pcm)
    _wait_consumed(unit, len(pcm))
    sock.sendall(
        b"garbage\n"
        b"\xff\xfe\n"
        b"[1,2]\n"
        b'{"t":"nope"}\n'
        b'{"t":"dump","pad":"' + b"x" * 2000 + b'"}\n'  # over-long: ignored as a whole
        b'{"t":"dump"}\n{"t":"dump"}\n'  # the second one arrives while streaming
    )
    unit.close_stdin()
    lines = _read_lines(sock)
    assert unit.join() == 0
    kinds = [ln["t"] for ln in lines]
    assert kinds.count("dump_begin") == 1 and kinds.count("dump_end") == 1
    _, data = _parse_wav(
        b"".join(base64.b64decode(ln["data"]) for ln in lines if ln["t"] == "dump_chunk")
    )
    assert data == pcm


def test_overlong_command_without_newline_does_not_grow_memory():
    unit = rx_unit.RxUnit(_free_port(), SR, io.BytesIO(b""))
    parser = rx_unit._CommandParser()
    assert parser.feed(b"x" * 5000) == []
    assert len(parser._buf) <= rx_unit.MAX_COMMAND_BYTES
    assert parser.feed(b'tail"}\n{"t":"dump"}\n') == [{"t": "dump"}]
    assert unit.ring_capacity  # unit constructible alongside
