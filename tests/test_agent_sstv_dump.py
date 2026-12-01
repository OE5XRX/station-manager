"""SSTV plugin diagnostic dump (``request_dump``) against a fake unit speaking the rx_unit
dump protocol, and the agent's ``sstv_rx_dump`` frame -> upload path."""

import asyncio
import base64
import hashlib
import json
import struct
import uuid

import pytest

from station_agent import protocol as proto
from station_agent.broker import Broker
from station_agent.decoders import sstv as sstv_mod
from station_agent.decoders.sstv import DumpError, SstvDecoderPlugin
from station_agent.sstv_diag import SstvDiagUploader


def run(coro):
    return asyncio.run(coro)


def _wav(pcm: bytes, rate: int = 8000) -> bytes:
    return (
        struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF",
            36 + len(pcm),
            b"WAVE",
            b"fmt ",
            16,
            1,
            1,
            rate,
            rate * 2,
            2,
            16,
            b"data",
            len(pcm),
        )
        + pcm
    )


WAV = _wav(bytes(range(256)) * 300)


def _dump_lines(wav=WAV, chunk=4096, sha=None, size=None):
    out = [{"t": "dump_begin", "bytes": len(wav) if size is None else size, "rate": 8000}]
    for i in range(0, len(wav), chunk):
        out.append({"t": "dump_chunk", "data": base64.b64encode(wav[i : i + chunk]).decode()})
    out.append({"t": "dump_end", "sha256": sha or hashlib.sha256(wav).hexdigest()})
    return out


class FakeUnit:
    """TCP server; each session yields (reader, writer) so the test sees client commands."""

    def __init__(self):
        self.sessions: asyncio.Queue = asyncio.Queue()
        self.server = None
        self.port = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        self.server.abort_clients()
        await self.server.wait_closed()

    async def _client(self, reader, writer):
        await self.sessions.put((reader, writer))

    async def client(self, timeout=3.0):
        return await asyncio.wait_for(self.sessions.get(), timeout)

    async def connect(self, host, port, **kw):
        return await asyncio.open_connection(host, self.port, **kw)


async def send(writer, *msgs):
    writer.write(b"".join(json.dumps(m).encode() + b"\n" for m in msgs))
    await writer.drain()


async def noop_emit(kind, reliable, data):
    pass


async def _started(unit, slot=1):
    plugin = SstvDecoderPlugin(connect=unit.connect, now=lambda: 1.0)
    task = asyncio.create_task(plugin.run(slot, noop_emit))
    reader, writer = await unit.client()
    for _ in range(100):  # the plugin registers the session right after connecting
        if plugin.has_session(slot):
            break
        await asyncio.sleep(0.01)
    return plugin, task, reader, writer


async def _expect_command(reader):
    line = await asyncio.wait_for(reader.readline(), 3)
    assert json.loads(line) == {"t": "dump"}


# -- plugin.request_dump ----------------------------------------------------------------


def test_dump_roundtrip_with_events_interleaved():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            lines = _dump_lines()
            # unrelated event lines between the chunks keep working
            await send(writer, lines[0], {"t": "row", "i": 0, "rgb": "AA=="}, *lines[1:])
            got = await fut
            task.cancel()
            return got

    assert run(go()) == WAV


def test_dump_not_running():
    async def go():
        plugin = SstvDecoderPlugin()
        with pytest.raises(DumpError) as exc:
            await plugin.request_dump(3, timeout=1)
        return exc.value.code

    assert run(go()) == "not_running"


def test_second_dump_is_busy():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            first = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            with pytest.raises(DumpError) as exc:
                await plugin.request_dump(1, timeout=3)
            await send(writer, *_dump_lines())
            assert await first == WAV
            task.cancel()
            return exc.value.code

    assert run(go()) == "busy"


def test_dump_timeout():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            with pytest.raises(DumpError) as exc:
                await plugin.request_dump(1, timeout=0.2)
            # the slot is free again afterwards
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            await _expect_command(reader)
            await send(writer, *_dump_lines())
            assert await fut == WAV
            task.cancel()
            return exc.value.code

    assert run(go()) == "timeout"


@pytest.mark.parametrize(
    "mangle",
    [
        lambda ls: ls[:1] + ls[1:-1] + [{"t": "dump_end", "sha256": "0" * 64}],  # bad sha
        lambda ls: [dict(ls[0], bytes=len(WAV) + 1)] + ls[1:],  # size mismatch
        lambda ls: ls[:1] + [{"t": "dump_chunk", "data": "!!notb64"}] + ls[1:],
        lambda ls: ls[:1] + [{"t": "dump_chunk", "data": 5}] + ls[1:],
        lambda ls: [dict(ls[0], bytes="x")] + ls[1:],
    ],
)
def test_bad_dumps(mangle):
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            await send(writer, *mangle(_dump_lines()))
            with pytest.raises(DumpError) as exc:
                await fut
            task.cancel()
            return exc.value.code

    assert run(go()) == "bad_dump"


def test_not_a_wav_is_bad_dump():
    junk = b"X" * 100

    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            await send(writer, *_dump_lines(junk))
            with pytest.raises(DumpError) as exc:
                await fut
            task.cancel()
            return exc.value.code

    assert run(go()) == "bad_dump"


def test_too_large_announced_or_streamed(monkeypatch):
    monkeypatch.setattr(sstv_mod, "MAX_DUMP_BYTES", 10_000)

    async def go(lines):
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=3))
            await _expect_command(reader)
            await send(writer, *lines)
            with pytest.raises(DumpError) as exc:
                await fut
            task.cancel()
            return exc.value.code

    assert sstv_mod.MAX_DUMP_BYTES == 10_000
    assert run(go(_dump_lines())) == "too_large"  # announced bytes > limit
    lying = _dump_lines(size=5000)  # announces less, streams more
    assert run(go(lying)) in ("too_large", "bad_dump")
    within = _dump_lines(size=9000)  # announces a size within the limit
    huge = [within[0]] + [within[1]] * 4  # 3 x 4096 > 10_000: stopped while collecting
    assert run(go(huge)) == "too_large"


def test_default_limits():
    assert sstv_mod.MAX_DUMP_BYTES == 4 * 1024 * 1024
    # A unit dump chunk line (24 KiB raw -> 32 KiB base64) fits the reader limit.
    assert 4 * 24 * 1024 // 3 + 64 < sstv_mod.MAX_LINE_BYTES


def test_reconnect_fails_pending_dump():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=5))
            await _expect_command(reader)
            await send(writer, *_dump_lines()[:2])
            writer.close()
            with pytest.raises(DumpError) as exc:
                await fut
            await unit.client()  # the plugin reconnects
            task.cancel()
            return exc.value.code

    assert run(go()) == "bad_dump"


def test_stop_fails_pending_dump():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            fut = asyncio.ensure_future(plugin.request_dump(1, timeout=5))
            await _expect_command(reader)
            task.cancel()
            with pytest.raises(DumpError) as exc:
                await fut
            return exc.value.code, plugin.has_session(1)

    assert run(go()) == ("bad_dump", False)


def test_dump_while_finalizing_is_not_running():
    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            await plugin.finalize(1, noop_emit)
            with pytest.raises(DumpError) as exc:
                await plugin.request_dump(1, timeout=1)
            task.cancel()
            return exc.value.code

    assert run(go()) == "not_running"


def test_plugin_stays_stdlib_only():
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(sstv_mod.__file__).read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    assert "numpy" not in names
    assert not any(n.startswith("station_agent.sstv.decoder") for n in names)
    assert "station_agent.sstv.rx_unit" not in names


# -- sstv_rx_dump frame -> upload ---------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code
        self.closed = False

    def close(self):
        self.closed = True


class FakeHttp:
    def __init__(self, status=201, raises=None, none=False):
        self.calls = []
        self.status = status
        self.raises = raises
        self.none = none
        self.responses = []

    def __call__(self, path, body, headers, timeout):
        self.calls.append((path, body, headers, timeout))
        if self.raises:
            raise self.raises
        if self.none:
            return None
        resp = FakeResponse(self.status)
        self.responses.append(resp)
        return resp


class FakePlugin:
    name = "sstv"

    def __init__(self, result=WAV, error=None, gate=None):
        self.result = result
        self.error = error
        self.gate = gate
        self.calls = []
        self._busy = False

    async def request_dump(self, slot, timeout=20.0):
        self.calls.append(slot)
        if self._busy:
            raise DumpError("busy")
        self._busy = True
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.error:
                raise DumpError(self.error)
            return self.result
        finally:
            self._busy = False


class FakeHost:
    def __init__(self, plugin):
        self._plugin = plugin

    def plugin(self, name):
        return self._plugin if name == "sstv" else None


CAPTURE = str(uuid.uuid4())


def _frame(**kw):
    msg = {"type": "sstv_rx_dump", "request_id": "sstv-diag-1", "capture_id": CAPTURE, "slot": 1}
    msg.update(kw)
    return msg


async def _dispatch(msgs, *, plugin=None, http=None, host=True):
    sent = []

    async def capture(msg):
        sent.append(msg)

    http = http if http is not None else FakeHttp()
    decoder_host = FakeHost(plugin if plugin is not None else FakePlugin()) if host else None
    broker = Broker(
        capture,
        decoder_host=decoder_host,
        sstv_diag=SstvDiagUploader(http_post=http),
    )
    for msg in msgs:
        await broker.handle(msg)
    await broker.drain_decoder_tasks()
    return sent, http


def _results(sent):
    return [m for m in sent if m.get("type") == "result"]


def test_dump_frame_uploads_exact_bytes():
    sent, http = run(_dispatch([_frame()]))
    assert _results(sent) == [proto.build_result("sstv-diag-1", True)]
    [(path, body, headers, timeout)] = http.calls
    assert path == f"/api/v1/stations/sstv/diag/{CAPTURE}/audio/"
    assert body == WAV
    assert headers["Content-Type"] == "audio/wav"
    assert timeout == 60
    assert http.responses[0].closed


def test_capture_id_is_normalised_into_the_path():
    sent, http = run(_dispatch([_frame(capture_id=CAPTURE.upper())]))
    assert _results(sent)[0]["ok"] is True
    assert http.calls[0][0] == f"/api/v1/stations/sstv/diag/{CAPTURE}/audio/"


@pytest.mark.parametrize(
    "bad",
    [
        {"capture_id": "../../admin"},
        {"capture_id": "not-a-uuid"},
        {"capture_id": 5},
        {"capture_id": None},
        {"slot": -1},
        {"slot": True},
        {"slot": "1"},
        {"request_id": "diag-1"},  # not a server-internal sstv- request
    ],
)
def test_bad_request(bad):
    sent, http = run(_dispatch([_frame(**bad)]))
    rid = bad.get("request_id", "sstv-diag-1")
    [result] = _results(sent)
    assert result["request_id"] == rid and result["ok"] is False
    assert result["error"]["code"] == "bad_request"
    assert http.calls == []


def test_frame_without_request_id_is_dropped():
    sent, http = run(_dispatch([_frame(request_id=None)]))
    assert sent == [] and http.calls == []


@pytest.mark.parametrize("code", ["not_running", "timeout", "bad_dump", "too_large", "busy"])
def test_dump_errors_are_reported(code):
    sent, http = run(_dispatch([_frame()], plugin=FakePlugin(error=code)))
    [result] = _results(sent)
    assert result["ok"] is False and result["error"] == {"code": code, "msg": ""}
    assert http.calls == []


def test_unsupported_without_host_or_plugin():
    sent, _ = run(_dispatch([_frame()], host=False))
    assert _results(sent)[0]["error"]["code"] == "unsupported"

    async def no_plugin():
        sent = []

        async def capture(msg):
            sent.append(msg)

        broker = Broker(
            capture, decoder_host=FakeHost(None), sstv_diag=SstvDiagUploader(FakeHttp())
        )
        await broker.handle(_frame())
        await broker.drain_decoder_tasks()
        return sent

    assert _results(run(no_plugin()))[0]["error"]["code"] == "unsupported"

    async def no_uploader():
        sent = []

        async def capture(msg):
            sent.append(msg)

        broker = Broker(capture, decoder_host=FakeHost(FakePlugin()))
        await broker.handle(_frame())
        await broker.drain_decoder_tasks()
        return sent

    assert _results(run(no_uploader()))[0]["error"]["code"] == "unsupported"


@pytest.mark.parametrize(
    "http",
    [
        lambda: FakeHttp(status=403),
        lambda: FakeHttp(status=500),
        lambda: FakeHttp(none=True),
        lambda: FakeHttp(raises=OSError("boom")),
    ],
)
def test_upload_failures(http):
    h = http()
    sent, _ = run(_dispatch([_frame()], http=h))
    [result] = _results(sent)
    assert result["ok"] is False and result["error"]["code"] == "upload_failed"
    assert all(r.closed for r in h.responses)


def test_upload_timeout(monkeypatch):
    import threading

    from station_agent import sstv_diag

    monkeypatch.setattr(sstv_diag, "UPLOAD_TIMEOUT_S", 0.2)
    monkeypatch.setattr(sstv_diag, "UPLOAD_TOTAL_S", 0.2)
    release = threading.Event()

    def slow(path, body, headers, timeout):
        release.wait(5)
        return FakeResponse(201)

    try:
        sent, _ = run(_dispatch([_frame()], http=slow))
    finally:
        release.set()
    assert _results(sent)[0]["error"]["code"] == "upload_failed"


def test_abandoned_upload_does_not_block_the_next_capture(monkeypatch):
    # Copilot #241: a stalled upload thread must not make later captures queue behind it.
    import threading

    from station_agent import sstv_diag

    monkeypatch.setattr(sstv_diag, "UPLOAD_TOTAL_S", 0.3)
    release = threading.Event()
    calls = []

    def http(path, body, headers, timeout):
        calls.append(path)
        if len(calls) == 1:
            release.wait(5)  # first upload stalls past the deadline
        return FakeResponse(201)

    async def go():
        sent = []

        async def send(msg):
            sent.append(msg)

        uploader = SstvDiagUploader(http)
        host = FakeHost(FakePlugin())
        await uploader.handle(send, host, _frame(request_id="sstv-diag-a"))
        await uploader.handle(send, host, _frame(request_id="sstv-diag-b"))
        return sent

    try:
        sent = run(go())
    finally:
        release.set()
    by_rid = {m["request_id"]: m for m in _results(sent)}
    assert by_rid["sstv-diag-a"]["ok"] is False
    assert by_rid["sstv-diag-b"]["ok"] is True


def test_timed_out_queued_upload_is_never_sent_late(monkeypatch):
    # Verify pass #241: an upload still queued behind stalled ones when its wait ends
    # must be cancelled, not sent minutes later.
    import threading
    import time

    from station_agent import sstv_diag

    monkeypatch.setattr(sstv_diag, "UPLOAD_TOTAL_S", 0.2)
    monkeypatch.setattr(sstv_diag, "UPLOAD_WORKERS", 1)
    release = threading.Event()
    calls = []

    def http(path, body, headers, timeout):
        calls.append(path)
        release.wait(5)
        return FakeResponse(201)

    async def go():
        sent = []

        async def send(msg):
            sent.append(msg)

        uploader = SstvDiagUploader(http)
        host = FakeHost(FakePlugin())
        await uploader.handle(send, host, _frame(request_id="sstv-diag-a"))
        await uploader.handle(send, host, _frame(request_id="sstv-diag-b"))
        return uploader, sent

    try:
        uploader, sent = run(go())
    finally:
        release.set()
    uploader._executor.shutdown(wait=True)
    time.sleep(0.05)
    assert len(calls) == 1  # only the first (stalled) upload ever ran
    assert all(m["ok"] is False for m in _results(sent))


def test_concurrent_dump_is_busy():
    async def go():
        gate = asyncio.Event()
        plugin = FakePlugin(gate=gate)
        sent = []

        async def capture(msg):
            sent.append(msg)

        http = FakeHttp()
        broker = Broker(capture, decoder_host=FakeHost(plugin), sstv_diag=SstvDiagUploader(http))
        await broker.handle(_frame(request_id="sstv-diag-a"))
        await asyncio.sleep(0)
        await broker.handle(_frame(request_id="sstv-diag-b"))
        for _ in range(50):
            if any(m.get("request_id") == "sstv-diag-b" for m in sent):
                break
            await asyncio.sleep(0.01)
        gate.set()
        await broker.drain_decoder_tasks()
        return {m["request_id"]: m for m in _results(sent)}, http

    results, http = run(go())
    assert results["sstv-diag-b"]["error"]["code"] == "busy"
    assert results["sstv-diag-a"]["ok"] is True
    assert len(http.calls) == 1


def test_real_plugin_through_the_frame():
    """Real plugin over localhost TCP -> frame -> fake HTTP gets the unit's exact WAV."""

    async def go():
        async with FakeUnit() as unit:
            plugin, task, reader, writer = await _started(unit)
            sent = []

            async def capture(msg):
                sent.append(msg)

            http = FakeHttp()
            broker = Broker(
                capture, decoder_host=FakeHost(plugin), sstv_diag=SstvDiagUploader(http)
            )
            await broker.handle(_frame())
            await _expect_command(reader)
            await send(writer, *_dump_lines())
            await broker.drain_decoder_tasks()
            task.cancel()
            return sent, http

    sent, http = run(go())
    assert _results(sent)[0]["ok"] is True
    assert http.calls[0][1] == WAV


def test_http_client_signs_the_raw_body(monkeypatch, tmp_path):
    """HttpClient.request(data=...) signs exactly the bytes it sends, like the server
    (DeviceKeyAuthentication: "{timestamp}:{sha256(body)}")."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from station_agent import http_client as hc

    key = Ed25519PrivateKey.generate()
    path = tmp_path / "key.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    class Cfg:
        ed25519_key_path = str(path)
        server_url = "https://example.invalid"
        station_id = 42

    seen = {}

    def fake_request(method, url, **kw):
        seen.update(kw, method=method, url=url)
        return FakeResponse(201)

    monkeypatch.setattr(hc.requests, "request", fake_request)
    client = hc.HttpClient(Cfg())
    client.request(
        "POST",
        f"/api/v1/stations/sstv/diag/{CAPTURE}/audio/",
        data=WAV,
        headers={"Content-Type": "audio/wav"},
        timeout=60,
        allow_redirects=False,
    )
    assert seen["method"] == "POST"
    assert seen["url"] == f"https://example.invalid/api/v1/stations/sstv/diag/{CAPTURE}/audio/"
    assert seen["data"] == WAV
    assert seen["allow_redirects"] is False
    h = seen["headers"]
    assert h["Content-Type"] == "audio/wav"
    assert h["Authorization"] == "DeviceKey 42"
    signed = f"{h['X-Device-Timestamp']}:{hashlib.sha256(WAV).hexdigest()}".encode()
    key.public_key().verify(base64.b64decode(h["X-Device-Signature"]), signed)
