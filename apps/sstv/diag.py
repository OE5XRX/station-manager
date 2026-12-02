"""SSTV diagnostic capture (SSTV spec §5.8): an admin saves the last 3 min of a station's
SSTV receive audio as a WAV for later analysis.

The decoder unit on the station keeps a ring of its raw input; on ``sstv_rx_dump`` the
agent streams it out of the unit and uploads the WAV (``api_views.DiagAudioView``). The
server only ever stores what the agent uploads for a capture it asked for: the row is
``pending`` until the upload (``done``) or the agent's refusal (``failed``, its error
code). Never audited with the admin's note (free text).
"""

import io
import re
import uuid
import wave
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from . import control
from .models import ActiveSstvRx, SstvDiagnosticCapture

State = SstvDiagnosticCapture.State

REQUEST_PREFIX = f"{control.REQUEST_PREFIX}diag-"
# 180 s of 8 kHz s16le mono is 2.88 MB; the agent refuses anything above this as well.
MAX_AUDIO_BYTES = 4 * 1024 * 1024
# The agent must upload within this window (older pending rows are shown as "no answer").
UPLOAD_WINDOW = timedelta(minutes=5)
# One capture at a time per station: a pending one blocks a new request this long.
BUSY_WINDOW = timedelta(seconds=60)
NOTE_MAX = 200
LIST_LIMIT = 20

_ERROR_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


class CaptureError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def request_id(capture):
    return f"{REQUEST_PREFIX}{capture.pk.hex}"


def update_frame(capture_id, state):
    """Small browser update (no user, no note): admins reload their list on it."""
    return control._frame("sstv_diag", id=str(capture_id), state=str(state))


def request_capture(station, user, note=""):
    """Ask the station's agent for the RX ring (only while an RX session is ``running``).

    Raises ``CaptureError`` with ``no_active_sstv``, ``agent_offline`` or ``busy``."""
    note = str(note or "").strip()[:NOTE_MAX]
    with transaction.atomic():
        row = (
            ActiveSstvRx.objects.select_for_update()
            .filter(station=station, state=ActiveSstvRx.State.RUNNING)
            .first()
        )
        if row is None:
            raise CaptureError("no_active_sstv")
        if not control.supported(station):
            raise CaptureError("agent_offline")
        if SstvDiagnosticCapture.objects.filter(
            station=station,
            state=State.PENDING,
            created_at__gte=timezone.now() - BUSY_WINDOW,
        ).exists():
            raise CaptureError("busy")
        capture = SstvDiagnosticCapture.objects.create(
            station=station, created_by=user, state=State.PENDING, note=note
        )
        control._audit(
            station,
            user,
            f"{user.username} requested an SSTV diagnostic capture (slot {row.slot})",
        )
        control.send_to_agent(
            station.pk,
            control._frame(
                "sstv_rx_dump",
                request_id=request_id(capture),
                capture_id=str(capture.pk),
                slot=row.slot,
            ),
        )
    return capture


def on_result(station, msg):
    """Agent ``result`` of our ``sstv_rx_dump``: a refusal fails the (still pending)
    capture with the agent's error code; ``ok`` changes nothing (the upload did)."""
    rid = msg.get("request_id")
    if not isinstance(rid, str) or not rid.startswith(REQUEST_PREFIX):
        return
    if msg.get("ok") is True:
        return
    try:
        capture_id = uuid.UUID(hex=rid[len(REQUEST_PREFIX) :])
    except ValueError:
        return
    error = msg.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    code = code if isinstance(code, str) and _ERROR_RE.fullmatch(code) else "error"
    with transaction.atomic():
        updated = SstvDiagnosticCapture.objects.filter(
            pk=capture_id, station=station, state=State.PENDING
        ).update(state=State.FAILED, error=code)
        if updated:
            control.broadcast(station.pk, update_frame(capture_id, State.FAILED))


def wav_duration(body):
    """Duration (s) of a PCM 16-bit mono WAV, ``None`` if ``body`` is not one."""
    if len(body) < 44 or body[:4] != b"RIFF" or body[8:12] != b"WAVE":
        return None
    try:
        with wave.open(io.BytesIO(body), "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() <= 0:
                return None
            # The data chunk may declare more frames than the body carries: count only
            # the frames that are really there.
            frames = min(w.getnframes(), (len(body) - 44) // 2)
            return frames / w.getframerate()
    except (wave.Error, EOFError, ValueError):
        return None


def uploadable(capture, station):
    """The agent of ``station`` may upload ``capture`` (its own, pending, fresh)."""
    return (
        capture is not None
        and station is not None
        and capture.station_id == station.pk
        and capture.state == State.PENDING
        and capture.created_at >= timezone.now() - UPLOAD_WINDOW
    )


def store_upload(capture_id, station, body, duration_s):
    """Save the uploaded WAV of a pending capture. False if it is no longer uploadable."""
    with transaction.atomic():
        capture = SstvDiagnosticCapture.objects.select_for_update().filter(pk=capture_id).first()
        if not uploadable(capture, station):
            return False
        capture.audio.save(f"{capture.pk.hex}.wav", ContentFile(body), save=False)
        stored = capture.audio.name
        try:
            capture.size = len(body)
            capture.duration_s = duration_s
            capture.state = State.DONE
            capture.save(update_fields=["audio", "size", "duration_s", "state"])
            control._audit(station, None, f"SSTV diagnostic capture saved ({round(duration_s)} s)")
        except Exception:
            # The row rolls back; without this the file would be orphaned (retention
            # only deletes files of rows).
            capture.audio.storage.delete(stored)
            raise
        control.broadcast(station.pk, update_frame(capture.pk, State.DONE))
    return True


def recent(station):
    """The station's latest captures for the admin list; a pending one past the upload
    window is shown as ``expired`` (the agent never answered)."""
    rows = list(
        SstvDiagnosticCapture.objects.filter(station=station)
        .select_related("created_by")
        .order_by("-created_at")[:LIST_LIMIT]
    )
    stale = timezone.now() - UPLOAD_WINDOW
    for row in rows:
        row.expired = row.state == State.PENDING and row.created_at < stale
    return rows
