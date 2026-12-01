"""E2E light for the SSTV diagnostic capture (SSTV spec §5.8).

Real ``rx_unit`` (thread, pipe stdin, localhost TCP) → real ``SstvDecoderPlugin`` session
→ ``SstvDiagUploader.handle`` (frame → ``request_dump`` → upload) → the request it made is
replayed against the real DeviceKey upload view → the stored file is the unit's input as WAV.
"""

import asyncio
import os
import socket
import threading
import time
import uuid
import wave
from io import BytesIO

import pytest

np = pytest.importorskip("numpy")

from django.urls import reverse  # noqa: E402

from apps.api.models import DeviceKey  # noqa: E402
from apps.sstv.models import ActiveSstvRx, SstvDiagnosticCapture  # noqa: E402
from apps.stations.models import Station  # noqa: E402
from station_agent.decoders.sstv import SstvDecoderPlugin  # noqa: E402
from station_agent.sstv import rx_unit  # noqa: E402
from station_agent.sstv_diag import SstvDiagUploader, upload_path  # noqa: E402
from tests.conftest import _make_ed25519_keypair, device_auth_headers  # noqa: E402

SR = 8000
SLOT = 1


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Host:
    def __init__(self, plugin):
        self._plugin = plugin

    def plugin(self, name):
        return self._plugin if name == "sstv" else None


async def _capture_wav(pcm: bytes) -> tuple[dict, list]:
    """Run unit + plugin, feed *pcm*, handle one ``sstv_rx_dump``; returns (result, posts)."""
    port = _free_port()
    r, w = os.pipe()
    stdin, feeder = os.fdopen(r, "rb"), os.fdopen(w, "wb")
    ready = threading.Event()
    units = []

    def started(unit):
        units.append(unit)
        ready.set()

    thread = threading.Thread(
        target=rx_unit.main,
        args=(["--port", str(port), "--rate", str(SR)],),
        kwargs={"stdin": stdin, "started": started},
        daemon=True,
    )
    thread.start()
    assert await asyncio.to_thread(ready.wait, 10)
    unit = units[0]

    async def connect(host, _port, **kw):
        return await asyncio.open_connection(host, port, **kw)

    async def emit(kind, reliable, payload):
        pass

    plugin = SstvDecoderPlugin(connect=connect)
    reader = asyncio.ensure_future(plugin.run(SLOT, emit))
    try:
        deadline = time.monotonic() + 10
        while not plugin.has_session(SLOT):
            assert time.monotonic() < deadline, "plugin never connected"
            await asyncio.sleep(0.01)
        await asyncio.to_thread(feeder.write, pcm)
        await asyncio.to_thread(feeder.flush)
        deadline = time.monotonic() + 60
        while unit.ring_total < len(pcm):
            assert time.monotonic() < deadline, "unit did not consume the input"
            await asyncio.sleep(0.01)

        posts = []

        class _Resp:
            status_code = 201

            def close(self):
                pass

        def http_post(path, body, headers, timeout):
            posts.append((path, body, headers))
            return _Resp()

        sent = []

        async def send(frame):
            sent.append(frame)

        capture_id = str(uuid.uuid4())
        msg = {"request_id": f"sstv-diag-{capture_id}", "capture_id": capture_id, "slot": SLOT}
        await SstvDiagUploader(http_post).handle(send, _Host(plugin), msg)
        return sent[-1], posts
    finally:
        feeder.close()
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await asyncio.to_thread(thread.join, 30)
        assert not thread.is_alive()


@pytest.mark.django_db
def test_dump_streams_the_input_and_the_upload_view_stores_it(client):
    pcm = np.random.default_rng(7).integers(-4000, 4000, 4 * SR, dtype="<i2").tobytes()
    result, posts = asyncio.run(_capture_wav(pcm))
    assert result["type"] == "result" and result["ok"] is True, result
    [(path, body, headers)] = posts
    assert headers == {"Content-Type": "audio/wav"}
    with wave.open(BytesIO(body)) as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, SR)
        assert wf.readframes(wf.getnframes()) == pcm

    # Replay the agent's upload against the real view.
    station = Station.objects.create(name="e2e", status="online")
    key, _, public_b64 = _make_ed25519_keypair()
    DeviceKey.objects.create(station=station, current_public_key=public_b64)
    ActiveSstvRx.objects.create(station=station, slot=SLOT, state=ActiveSstvRx.State.RUNNING)
    capture_id = path.split("/")[-3]
    cap = SstvDiagnosticCapture.objects.create(pk=capture_id, station=station)
    assert path == upload_path(capture_id) == reverse("sstv_api:diag_audio", args=[cap.pk])
    resp = client.post(
        path, data=body, content_type="audio/wav", **device_auth_headers(key, station.pk, body)
    )
    assert resp.status_code == 201, resp.content
    cap.refresh_from_db()
    assert cap.state == SstvDiagnosticCapture.State.DONE and cap.size == len(body)
    with cap.audio.open("rb") as fh:
        assert fh.read() == body
