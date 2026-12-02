"""Admin-only SSTV diagnostic recordings (SSTV spec §5.8): list partial, request,
download, delete. All views need ``sstv_diagnostics.manage``.

The request view answers HTMX with the re-rendered list (status 200, the outcome as a
notice) and everything else with JSON and a real status code (202/409/429)."""

from datetime import UTC

from django.conf import settings
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views import View

from apps.accounts.permissions import AreaPermissionMixin
from apps.stations.models import Station

from . import diag
from .models import SstvDiagnosticCapture

_ERRORS = {
    "no_active_sstv": (409, lambda: _("No SSTV reception is running. Start receiving first.")),
    "agent_offline": (409, lambda: _("The station is offline.")),
    "busy": (429, lambda: _("A recording is already on its way. Try again in a minute.")),
}


def _is_htmx(request):
    return request.headers.get("HX-Request") == "true"


def render_list(request, station, notice=None, notice_ok=True):
    return TemplateResponse(
        request,
        "sstv/_diag.html",
        {
            "station": station,
            "captures": diag.recent(station),
            "retention_days": max(1, int(settings.SSTV_DIAG_RETENTION_DAYS)),
            "note_max": diag.NOTE_MAX,
            "notice": notice,
            "notice_ok": notice_ok,
        },
    )


class _DiagView(AreaPermissionMixin, View):
    area = "sstv_diagnostics"
    verb = "manage"


class DiagListView(_DiagView):
    """``GET``: the station's latest recordings plus the request form (partial)."""

    def get(self, request, pk):
        return render_list(request, get_object_or_404(Station, pk=pk))


class DiagCaptureView(_DiagView):
    """``POST`` (optional ``note``): ask the agent for the last 3 min of RX audio."""

    def post(self, request, pk):
        station = get_object_or_404(Station, pk=pk)
        try:
            capture = diag.request_capture(station, request.user, request.POST.get("note", ""))
        except diag.CaptureError as exc:
            status, text = _ERRORS[exc.code]
            if _is_htmx(request):
                return render_list(request, station, notice=text(), notice_ok=False)
            return JsonResponse({"error": exc.code, "message": text()}, status=status)
        if _is_htmx(request):
            return render_list(
                request,
                station,
                notice=_("Recording requested. It appears here in a few seconds."),
            )
        return JsonResponse({"id": str(capture.pk), "state": capture.state}, status=202)


def download_filename(capture):
    """``<station-slug>-<YYYYMMDD-HHMMSS>Z-sstv-rx.wav`` (UTC, header-safe)."""
    station = capture.station
    slug = slugify(station.name) or f"station-{station.pk}"
    stamp = capture.created_at.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    return f"{slug}-{stamp}Z-sstv-rx.wav"


class DiagDownloadView(_DiagView):
    """``GET``: the WAV of a saved recording (attachment, never cached)."""

    def get(self, request, pk, capture_id):
        capture = get_object_or_404(
            SstvDiagnosticCapture.objects.select_related("station"),
            pk=capture_id,
            station_id=pk,
            state=SstvDiagnosticCapture.State.DONE,
        )
        if not capture.audio:
            raise Http404("recording missing")
        try:
            fh = capture.audio.open("rb")
        except (FileNotFoundError, ValueError) as exc:
            raise Http404("recording file missing") from exc
        resp = FileResponse(
            fh,
            content_type="audio/wav",
            as_attachment=True,
            filename=download_filename(capture),
        )
        resp["Cache-Control"] = "no-store"
        return resp


class DiagDeleteView(_DiagView):
    """``POST``: delete a recording (the file goes with the row)."""

    def post(self, request, pk, capture_id):
        station = get_object_or_404(Station, pk=pk)
        with transaction.atomic():
            # Row-locked like diag.store_upload: a delete racing an upload waits for it,
            # so the delete signal sees the stored file name (no orphaned WAV).
            capture = get_object_or_404(
                SstvDiagnosticCapture.objects.select_for_update(), pk=capture_id, station=station
            )
            capture.delete()
        return render_list(request, station)
