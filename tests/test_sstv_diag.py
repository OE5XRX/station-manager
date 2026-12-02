"""SSTV diagnostic capture (SSTV spec §5.8): an admin asks the station for the last 3 min
of RX audio; the agent streams the WAV out of the decoder unit and uploads it.

Server side only: capture request view (admin, running RX, connected agent, not busy) →
``sstv_rx_dump`` frame to the agent; DeviceKey upload view; failed agent ``result``;
download/delete/list views; browser frames can never trigger a dump."""

import asyncio
import hashlib
import io
import json
import wave
from datetime import timedelta

import pytest
from channels.testing import WebsocketCommunicator
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.api.models import DeviceKey
from apps.control.models import AgentConnection, StationModule
from apps.sstv import control as sstv_control
from apps.sstv import diag
from apps.sstv.models import ActiveSstvRx, SstvDiagnosticCapture
from apps.stations.models import Station, StationAuditLog
from config.asgi import application
from tests.conftest import _make_ed25519_keypair, device_auth_headers

Cap = SstvDiagnosticCapture.State


def _wav(seconds=2.0, rate=8000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(seconds * rate))
    return buf.getvalue()


def _station(name="diag", *, rx=True, agent=True, features=("sstv", "decoders")):
    station = Station.objects.create(name=name, status="online")
    StationModule.objects.create(
        station=station, slot="1", module_id="fm0", type="fm_transceiver", online=True
    )
    if agent:
        AgentConnection.objects.create(
            station=station, kind="control", channel_name=f"chan-{name}", features=list(features)
        )
    if rx:
        holder = User.objects.create(username=f"holder-{name}", membership_level="member")
        ActiveSstvRx.objects.create(
            station=station, slot=1, user=holder, state=ActiveSstvRx.State.RUNNING
        )
    return station


def _admin(name="adm"):
    return User.objects.create_user(username=name, password="x", membership_level="admin")


def _sent_frames(monkeypatch):
    sent = []
    monkeypatch.setattr(sstv_control, "send_to_agent", lambda pk, frame: sent.append((pk, frame)))
    return sent


def _broadcasts(monkeypatch):
    out = []
    monkeypatch.setattr(sstv_control, "broadcast", lambda pk, msg: out.append((pk, msg)))
    return out


def _capture(station, *, state=Cap.PENDING, age=timedelta(0), user=None, audio=None):
    cap = SstvDiagnosticCapture(station=station, created_by=user, state=state)
    if audio is not None:
        cap.audio.save("d.wav", ContentFile(audio), save=False)
        cap.size = len(audio)
    cap.save()
    if age:
        SstvDiagnosticCapture.objects.filter(pk=cap.pk).update(created_at=timezone.now() - age)
        cap.refresh_from_db()
    return cap


# -- capture request (web) ----------------------------------------------------------


@pytest.mark.django_db
def test_capture_creates_pending_row_sends_frame_and_audits(client, monkeypatch):
    sent = _sent_frames(monkeypatch)
    station = _station()
    admin = _admin()
    client.force_login(admin)
    resp = client.post(
        reverse("sstv:diag_capture", args=[station.pk]), {"note": "hum at 145.5 me@x.org"}
    )
    assert resp.status_code == 202, resp.content
    cap = SstvDiagnosticCapture.objects.get()
    assert cap.state == Cap.PENDING and cap.created_by == admin and cap.station == station
    assert cap.note == "hum at 145.5 me@x.org"
    assert resp.json()["id"] == str(cap.pk)
    assert len(sent) == 1
    pk, frame = sent[0]
    assert pk == station.pk
    assert frame["type"] == "sstv_rx_dump"
    assert frame["capture_id"] == str(cap.pk)
    assert frame["slot"] == 1
    assert frame["request_id"] == f"sstv-diag-{cap.pk.hex}"
    assert frame["request_id"].startswith(sstv_control.REQUEST_PREFIX)
    log = StationAuditLog.objects.filter(station=station).latest("created_at")
    assert log.message == f"{admin.username} requested an SSTV diagnostic capture (slot 1)"
    # The free-text note never lands in the audit log.
    assert "hum" not in log.message and "@" not in log.message


@pytest.mark.django_db
def test_capture_note_is_capped(client, monkeypatch):
    _sent_frames(monkeypatch)
    station = _station()
    client.force_login(_admin())
    client.post(reverse("sstv:diag_capture", args=[station.pk]), {"note": "x" * 500})
    assert len(SstvDiagnosticCapture.objects.get().note) == 200


@pytest.mark.django_db
def test_capture_refused_without_running_rx(client, monkeypatch):
    sent = _sent_frames(monkeypatch)
    station = _station(rx=False)
    client.force_login(_admin())
    resp = client.post(reverse("sstv:diag_capture", args=[station.pk]))
    assert resp.status_code == 409
    assert resp.json()["error"] == "no_active_sstv"
    assert not SstvDiagnosticCapture.objects.exists() and not sent


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["starting", "paused", "stopping"])
def test_capture_refused_unless_rx_is_running(client, monkeypatch, state):
    _sent_frames(monkeypatch)
    station = _station()
    ActiveSstvRx.objects.filter(station=station).update(state=state)
    client.force_login(_admin())
    resp = client.post(reverse("sstv:diag_capture", args=[station.pk]))
    assert resp.status_code == 409
    assert resp.json()["error"] == "no_active_sstv"


@pytest.mark.django_db
def test_capture_refused_without_agent(client, monkeypatch):
    sent = _sent_frames(monkeypatch)
    station = _station(agent=False)
    client.force_login(_admin())
    resp = client.post(reverse("sstv:diag_capture", args=[station.pk]))
    assert resp.status_code == 409
    assert resp.json()["error"] == "agent_offline"
    assert not sent


@pytest.mark.django_db
def test_capture_refused_while_another_is_pending(client, monkeypatch):
    sent = _sent_frames(monkeypatch)
    station = _station()
    _capture(station, age=timedelta(seconds=30))
    client.force_login(_admin())
    resp = client.post(reverse("sstv:diag_capture", args=[station.pk]))
    assert resp.status_code == 429
    assert resp.json()["error"] == "busy"
    assert not sent
    # A pending one older than 60 s no longer blocks.
    SstvDiagnosticCapture.objects.update(created_at=timezone.now() - timedelta(seconds=61))
    assert client.post(reverse("sstv:diag_capture", args=[station.pk])).status_code == 202


@pytest.mark.django_db
@pytest.mark.parametrize("level", ["applicant", "member", "staff"])
def test_capture_admin_only(client, monkeypatch, level):
    sent = _sent_frames(monkeypatch)
    station = _station()
    user = User.objects.create_user(username=f"u-{level}", password="x", membership_level=level)
    client.force_login(user)
    assert client.post(reverse("sstv:diag_capture", args=[station.pk])).status_code == 403
    assert not SstvDiagnosticCapture.objects.exists() and not sent


@pytest.mark.django_db
def test_capture_htmx_returns_the_partial_with_a_notice(client, monkeypatch):
    _sent_frames(monkeypatch)
    station = _station(rx=False)
    client.force_login(_admin())
    resp = client.post(reverse("sstv:diag_capture", args=[station.pk]), HTTP_HX_REQUEST="true")
    assert resp.status_code == 200
    html = resp.content.decode()
    assert 'id="sstv-diag"' in html
    assert "No SSTV reception is running" in html
    resp = client.post(
        reverse("sstv:diag_capture", args=[_station("d2").pk]), HTTP_HX_REQUEST="true"
    )
    assert resp.status_code == 200
    assert "Recording requested" in resp.content.decode()


@pytest.mark.django_db
def test_capture_get_not_allowed(client):
    station = _station()
    client.force_login(_admin())
    assert client.get(reverse("sstv:diag_capture", args=[station.pk])).status_code == 405


# -- agent upload ---------------------------------------------------------------------


def _keyed(station):
    key, _, public_b64 = _make_ed25519_keypair()
    DeviceKey.objects.create(station=station, current_public_key=public_b64)
    return key


def _upload(client, station, key, cap_id, body, **extra):
    url = reverse("sstv_api:diag_audio", args=[cap_id])
    return client.post(
        url,
        data=body,
        content_type="audio/wav",
        **device_auth_headers(key, station.pk, body),
        **extra,
    )


@pytest.mark.django_db
def test_upload_url_lives_under_the_station_api():
    import uuid

    url = reverse("sstv_api:diag_audio", args=[uuid.uuid4()])
    assert url.startswith("/api/v1/stations/sstv/diag/") and url.endswith("/audio/")


@pytest.mark.django_db
def test_upload_stores_file_marks_done_audits_and_broadcasts(client, monkeypatch):
    out = _broadcasts(monkeypatch)
    station = _station()
    key = _keyed(station)
    cap = _capture(station, user=_admin())
    body = _wav(seconds=3.0)
    resp = _upload(client, station, key, cap.pk, body)
    assert resp.status_code == 201, resp.content
    cap.refresh_from_db()
    assert cap.state == Cap.DONE and cap.size == len(body)
    assert cap.duration_s == pytest.approx(3.0)
    assert cap.audio.name.startswith("sstv/diagnostics/")
    with cap.audio.open("rb") as fh:
        assert hashlib.sha256(fh.read()).digest() == hashlib.sha256(body).digest()
    log = StationAuditLog.objects.filter(station=station).latest("created_at")
    assert log.message == "SSTV diagnostic capture saved (3 s)"
    assert out == [(station.pk, {"v": 1, "type": "sstv_diag", "id": str(cap.pk), "state": "done"})]


@pytest.mark.django_db
def test_upload_body_above_the_default_upload_limit_is_accepted(client, monkeypatch):
    # 180 s at 8 kHz = 2.88 MB > Django's DATA_UPLOAD_MAX_MEMORY_SIZE (2.5 MiB).
    _broadcasts(monkeypatch)
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    body = _wav(seconds=180.0)
    assert len(body) > 2.5 * 1024 * 1024
    assert _upload(client, station, key, cap.pk, body).status_code == 201
    cap.refresh_from_db()
    assert cap.state == Cap.DONE and cap.duration_s == pytest.approx(180.0)


@pytest.mark.django_db
def test_upload_other_station_refused(client):
    station = _station("a")
    other = _station("b")
    other_key = _keyed(other)
    cap = _capture(station)
    assert _upload(client, other, other_key, cap.pk, _wav()).status_code == 403
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING and not cap.audio


@pytest.mark.django_db
@pytest.mark.parametrize("state", [Cap.DONE, Cap.FAILED])
def test_upload_only_for_pending(client, state):
    station = _station()
    key = _keyed(station)
    cap = _capture(station, state=state)
    assert _upload(client, station, key, cap.pk, _wav()).status_code == 403


@pytest.mark.django_db
def test_upload_too_late_refused(client):
    station = _station()
    key = _keyed(station)
    cap = _capture(station, age=timedelta(minutes=5, seconds=1))
    assert _upload(client, station, key, cap.pk, _wav()).status_code == 403


@pytest.mark.django_db
def test_upload_unknown_capture_refused(client):
    import uuid

    station = _station()
    key = _keyed(station)
    assert _upload(client, station, key, uuid.uuid4(), _wav()).status_code == 403


@pytest.mark.django_db
def test_upload_needs_device_auth(client):
    station = _station()
    cap = _capture(station)
    url = reverse("sstv_api:diag_audio", args=[cap.pk])
    assert client.post(url, data=_wav(), content_type="audio/wav").status_code in (401, 403)
    client.force_login(_admin())
    assert client.post(url, data=_wav(), content_type="audio/wav").status_code in (401, 403)
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING


@pytest.mark.django_db
def test_upload_unsigned_or_for_unknown_capture_is_refused_unread(client, monkeypatch):
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    url = reverse("sstv_api:diag_audio", args=[cap.pk])
    reads = []
    from django.core.handlers.wsgi import WSGIRequest

    orig = WSGIRequest.read
    monkeypatch.setattr(WSGIRequest, "read", lambda self, *a: reads.append(a) or orig(self, *a))
    assert client.post(url, data=_wav(), content_type="audio/wav").status_code == 403
    import uuid

    body = _wav()
    other = reverse("sstv_api:diag_audio", args=[uuid.uuid4()])
    resp = client.post(
        other, data=body, content_type="audio/wav", **device_auth_headers(key, station.pk, body)
    )
    assert resp.status_code == 403
    assert reads == []


def test_wav_duration_counts_only_present_frames():
    body = _wav(seconds=1.0)
    # Declare 10x the frames in the data chunk header; the body still holds 1 s.
    lying = body[:40] + (len(body) - 44).__mul__(10).to_bytes(4, "little") + body[44:]
    assert diag.wav_duration(lying) == pytest.approx(1.0)


@pytest.mark.django_db
def test_store_upload_failure_deletes_the_written_file(monkeypatch):
    station = _station()
    cap = _capture(station)
    saved = []
    orig_save = default_storage.save

    def save(name, content, *a, **kw):
        stored = orig_save(name, content, *a, **kw)
        saved.append(stored)
        return stored

    monkeypatch.setattr(default_storage, "save", save)

    def boom(*a, **kw):
        raise RuntimeError("audit down")

    monkeypatch.setattr(sstv_control, "_audit", boom)
    with pytest.raises(RuntimeError):
        diag.store_upload(cap.pk, station, _wav(), 2.0)
    assert saved and not default_storage.exists(saved[0])
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING


@pytest.mark.django_db
def test_upload_signature_may_be_up_to_300_s_old(client, monkeypatch):
    # Review #241 r2: ~2.9 MB over a slow uplink takes longer than the generic 60 s.
    import time as time_mod

    _broadcasts(monkeypatch)
    station = _station()
    key = _keyed(station)
    body = _wav()
    headers = device_auth_headers(key, station.pk, body)
    real = time_mod.time
    for age, expected in ((240, 201), (320, 401)):
        cap = _capture(station)
        monkeypatch.setattr(time_mod, "time", lambda age=age: real() + age)
        url = reverse("sstv_api:diag_audio", args=[cap.pk])
        resp = client.post(url, data=body, content_type="audio/wav", **headers)
        monkeypatch.setattr(time_mod, "time", real)
        assert resp.status_code in ((expected,) if expected == 201 else (401, 403)), resp.content


@pytest.mark.django_db
def test_upload_too_large_by_content_length(client):
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    resp = _upload(
        client, station, key, cap.pk, _wav(), CONTENT_LENGTH=str(diag.MAX_AUDIO_BYTES + 1)
    )
    assert resp.status_code == 413


@pytest.mark.django_db
def test_upload_too_large_by_body(client):
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    body = _wav(seconds=1) + b"\0" * diag.MAX_AUDIO_BYTES
    assert _upload(client, station, key, cap.pk, body).status_code == 413
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not a wav at all",
        b"RIFF\x00\x00\x00\x00AVI LIST",
        b"RIFF\x24\x00\x00\x00WAVEfmt ",  # truncated
    ],
)
def test_upload_not_a_wav_is_rejected(client, body):
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    assert _upload(client, station, key, cap.pk, body).status_code == 400
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING and not cap.audio


@pytest.mark.django_db
def test_upload_stereo_or_8bit_wav_rejected(client):
    station = _station()
    key = _keyed(station)
    cap = _capture(station)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0" * 1000)
    assert _upload(client, station, key, cap.pk, buf.getvalue()).status_code == 400


# -- agent result -----------------------------------------------------------------------


@pytest.mark.django_db
def test_failed_result_marks_capture_failed(monkeypatch):
    out = _broadcasts(monkeypatch)
    station = _station()
    cap = _capture(station)
    diag.on_result(
        station,
        {
            "type": "result",
            "request_id": diag.request_id(cap),
            "ok": False,
            "error": {"code": "timeout", "message": ""},
        },
    )
    cap.refresh_from_db()
    assert cap.state == Cap.FAILED and cap.error == "timeout"
    assert out == [
        (station.pk, {"v": 1, "type": "sstv_diag", "id": str(cap.pk), "state": "failed"})
    ]


@pytest.mark.django_db
def test_failed_result_with_odd_code_is_sanitised(monkeypatch):
    _broadcasts(monkeypatch)
    station = _station()
    cap = _capture(station)
    diag.on_result(
        station,
        {"request_id": diag.request_id(cap), "ok": False, "error": {"code": "<b>me@x.org</b>"}},
    )
    cap.refresh_from_db()
    assert cap.state == Cap.FAILED and cap.error == "error"


@pytest.mark.django_db
def test_ok_result_and_results_of_done_captures_change_nothing(monkeypatch):
    _broadcasts(monkeypatch)
    station = _station()
    cap = _capture(station)
    diag.on_result(station, {"request_id": diag.request_id(cap), "ok": True})
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING
    done = _capture(station, state=Cap.DONE)
    diag.on_result(
        station, {"request_id": diag.request_id(done), "ok": False, "error": {"code": "timeout"}}
    )
    done.refresh_from_db()
    assert done.state == Cap.DONE


@pytest.mark.django_db
def test_result_of_another_station_or_bad_id_is_ignored(monkeypatch):
    _broadcasts(monkeypatch)
    station = _station("a")
    other = _station("b")
    cap = _capture(station)
    bad = {"ok": False, "error": {"code": "timeout"}}
    diag.on_result(other, {"request_id": diag.request_id(cap), **bad})
    diag.on_result(station, {"request_id": "sstv-diag-nothex", **bad})
    diag.on_result(station, {"request_id": "sstv-rx-stop", **bad})
    diag.on_result(station, {"request_id": None, **bad})
    cap.refresh_from_db()
    assert cap.state == Cap.PENDING


def _agent(station_id):
    return WebsocketCommunicator(
        application, f"/ws/agent/control/{station_id}/?signature=x&timestamp=0"
    )


def _browser(user, station_id):
    comm = WebsocketCommunicator(application, f"/ws/control/{station_id}/")
    comm.scope["user"] = user
    return comm


async def _drain(comm, timeout=0.3):
    out = []
    while not await comm.receive_nothing(timeout=timeout):
        out.append(await comm.receive_json_from())
    return out


@pytest.mark.django_db(transaction=True)
def test_agent_failed_result_over_the_socket_fails_the_capture(control_agent_auth):
    from channels.db import database_sync_to_async

    station = Station.objects.create(name="ws-diag", status="online")
    admin = _admin("ws-adm")
    cap = _capture(station, user=admin)

    async def go():
        agent = _agent(station.id)
        assert (await agent.connect())[0] is True
        browser = _browser(admin, station.id)
        assert (await browser.connect())[0] is True
        await _drain(browser)
        await agent.send_json_to(
            {
                "type": "result",
                "request_id": f"sstv-diag-{cap.pk.hex}",
                "ok": False,
                "error": {"code": "not_running", "message": ""},
            }
        )
        frames = await _drain(browser, timeout=0.5)
        # The result itself never reaches a browser; the small update does.
        assert not any(f.get("type") == "result" for f in frames)
        assert {"v": 1, "type": "sstv_diag", "id": str(cap.pk), "state": "failed"} in frames
        row = await database_sync_to_async(SstvDiagnosticCapture.objects.get)(pk=cap.pk)
        assert row.state == Cap.FAILED and row.error == "not_running"
        await browser.disconnect()
        await agent.disconnect()

    asyncio.run(go())


@pytest.mark.django_db(transaction=True)
def test_browser_can_never_trigger_a_dump(control_agent_auth):
    station = Station.objects.create(name="ws-nodump", status="online")
    StationModule.objects.create(
        station=station, slot="1", module_id="fm0", type="fm_transceiver", online=True
    )
    admin = _admin("ws-adm2")

    async def go():
        agent = _agent(station.id)
        assert (await agent.connect())[0] is True
        browser = _browser(admin, station.id)
        assert (await browser.connect())[0] is True
        await browser.send_json_to({"type": "lock_acquire"})
        await _drain(browser)
        await _drain(agent)
        # A raw sstv_rx_dump frame from a browser is never relayed.
        await browser.send_json_to(
            {"type": "sstv_rx_dump", "request_id": "sstv-diag-x", "capture_id": "x", "slot": 1}
        )
        assert not any(f.get("type") == "sstv_rx_dump" for f in await _drain(agent))
        # And the reserved prefix is refused on a command.
        await browser.send_json_to(
            {"type": "command", "request_id": "sstv-diag-1", "slot": 1, "module": "fm0",
             "capability": "rx_frequency", "op": "get"}
        )  # fmt: skip
        frames = await _drain(browser)
        errs = [f for f in frames if f.get("type") == "error"]
        assert errs and errs[0]["error"]["code"] == "invalid_request_id"
        assert not any(f.get("type") == "command" for f in await _drain(agent))
        await browser.disconnect()
        await agent.disconnect()

    asyncio.run(go())


# -- list / download / delete ----------------------------------------------------------


@pytest.mark.django_db
def test_list_partial_shows_captures_newest_first(client):
    station = _station()
    admin = _admin()
    _capture(station, state=Cap.DONE, user=admin, audio=_wav(), age=timedelta(minutes=2))
    failed = _capture(station, state=Cap.FAILED, user=admin)
    SstvDiagnosticCapture.objects.filter(pk=failed.pk).update(error="timeout")
    _capture(_station("other"), state=Cap.DONE, audio=_wav())
    client.force_login(admin)
    resp = client.get(reverse("sstv:diag", args=[station.pk]))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert html.count('class="sd-row') == 2
    assert "timeout" in html
    assert reverse("sstv:diag_capture", args=[station.pk]) in html


@pytest.mark.django_db
def test_list_marks_stale_pending_as_expired(client):
    station = _station()
    _capture(station, age=timedelta(minutes=6))
    client.force_login(_admin())
    html = client.get(reverse("sstv:diag", args=[station.pk])).content.decode()
    assert "No answer" in html


@pytest.mark.django_db
def test_download_streams_the_wav(client):
    station = _station()
    body = _wav()
    cap = _capture(station, state=Cap.DONE, audio=body)
    client.force_login(_admin())
    resp = client.get(reverse("sstv:diag_download", args=[station.pk, cap.pk]))
    assert resp.status_code == 200
    assert resp["Content-Type"] == "audio/wav"
    assert resp["Cache-Control"] == "no-store"
    assert "attachment" in resp["Content-Disposition"] and ".wav" in resp["Content-Disposition"]
    assert b"".join(resp.streaming_content) == body


@pytest.mark.django_db
@pytest.mark.parametrize("state", [Cap.PENDING, Cap.FAILED])
def test_download_404_unless_done(client, state):
    station = _station()
    cap = _capture(station, state=state)
    client.force_login(_admin())
    assert client.get(reverse("sstv:diag_download", args=[station.pk, cap.pk])).status_code == 404


@pytest.mark.django_db
def test_download_404_for_another_station(client):
    station = _station("a")
    other = _station("b")
    cap = _capture(station, state=Cap.DONE, audio=_wav())
    client.force_login(_admin())
    assert client.get(reverse("sstv:diag_download", args=[other.pk, cap.pk])).status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("level", ["member", "staff"])
def test_download_list_delete_admin_only(client, level):
    station = _station()
    cap = _capture(station, state=Cap.DONE, audio=_wav())
    user = User.objects.create_user(username=f"x-{level}", password="x", membership_level=level)
    client.force_login(user)
    assert client.get(reverse("sstv:diag_download", args=[station.pk, cap.pk])).status_code == 403
    assert client.get(reverse("sstv:diag", args=[station.pk])).status_code == 403
    assert client.post(reverse("sstv:diag_delete", args=[station.pk, cap.pk])).status_code == 403
    assert SstvDiagnosticCapture.objects.filter(pk=cap.pk).exists()


@pytest.mark.django_db
def test_delete_removes_row_and_file(client, django_capture_on_commit_callbacks):
    station = _station()
    cap = _capture(station, state=Cap.DONE, audio=_wav())
    name = cap.audio.name
    client.force_login(_admin())
    with django_capture_on_commit_callbacks(execute=True):
        resp = client.post(
            reverse("sstv:diag_delete", args=[station.pk, cap.pk]), HTTP_HX_REQUEST="true"
        )
    assert resp.status_code == 200
    assert 'id="sstv-diag"' in resp.content.decode()
    assert not SstvDiagnosticCapture.objects.filter(pk=cap.pk).exists()
    assert not default_storage.exists(name)


@pytest.mark.django_db
def test_station_delete_cascades_with_file(django_capture_on_commit_callbacks):
    station = _station()
    cap = _capture(station, state=Cap.DONE, audio=_wav())
    name = cap.audio.name
    with django_capture_on_commit_callbacks(execute=True):
        station.delete()
    assert not default_storage.exists(name)


# -- control page ----------------------------------------------------------------------


def _control_page(client, station):
    return client.get(reverse("control:station_control", args=[station.pk])).content.decode()


@pytest.mark.django_db
def test_control_page_has_diag_section_for_admins_only(client):
    station = _station()
    # The SSTV section needs an advertised feature to render its full body.
    client.force_login(_admin())
    assert reverse("sstv:diag", args=[station.pk]) in _control_page(client, station)
    client.logout()
    staff = User.objects.create_user(username="stf", password="x", membership_level="staff")
    client.force_login(staff)
    assert reverse("sstv:diag", args=[station.pk]) not in _control_page(client, station)


def test_diag_frame_json_is_small():
    frame = diag.update_frame("00000000-0000-0000-0000-000000000000", "done")
    assert json.loads(json.dumps(frame)) == frame
    assert set(frame) == {"v", "type", "id", "state"}
