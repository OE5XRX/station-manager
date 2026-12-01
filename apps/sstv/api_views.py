"""Agent-facing SSTV endpoints (DeviceKey-signed)."""

from django.contrib.auth.decorators import login_not_required
from django.http import FileResponse, JsonResponse
from django.utils.decorators import method_decorator
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api.authentication import DeviceKeyAuthentication
from apps.api.permissions import IsDevice

from . import diag
from .models import SstvDiagnosticCapture, SstvTransmission


@method_decorator(login_not_required, name="dispatch")
class TxAudioView(APIView):
    """The audio of a transmission on the air, for the agent of its station only.

    403 unless the transmission belongs to the requesting device's station and is still
    ``sending``: an aborted/finished transmission can never be fetched (and keyed) again."""

    authentication_classes = [DeviceKeyAuthentication]
    permission_classes = [IsDevice]
    permission_exempt = "device-key"

    @extend_schema(responses={200: OpenApiTypes.BINARY})
    def get(self, request, tx_id):
        station = getattr(request.auth, "station", None)
        tx = SstvTransmission.objects.filter(pk=tx_id).first()
        if (
            station is None
            or tx is None
            or tx.station_id != station.pk
            or tx.state != SstvTransmission.State.SENDING
            or not tx.audio
        ):
            return Response({"detail": "Not available."}, status=403)
        response = FileResponse(tx.audio.open("rb"), content_type="application/octet-stream")
        response["Content-Length"] = str(tx.size)
        response["Cache-Control"] = "no-store"
        return response


def _too_large():
    return JsonResponse({"detail": "Recording too large."}, status=413)


class _SlowUploadDeviceKeyAuthentication(DeviceKeyAuthentication):
    """DeviceKey auth whose timestamp may be up to 300 s old: the signature is made before
    a ~2.9 MB body goes over a possibly slow station uplink and checked only after it has
    arrived. A replay gains nothing — a capture accepts exactly one upload (pending → done)
    within its 5-min upload window."""

    TIMESTAMP_TOLERANCE = 300


@method_decorator(login_not_required, name="dispatch")
class DiagAudioView(APIView):
    """The agent uploads the WAV of a diagnostic capture (SSTV spec §5.8): raw body,
    ``Content-Type: audio/wav``, at most ``diag.MAX_AUDIO_BYTES``.

    The body is read here (bounded) before DRF authenticates: the DeviceKey signature
    covers its hash, and Django's ``DATA_UPLOAD_MAX_MEMORY_SIZE`` (2.5 MiB) would refuse
    a 3-min recording. 413 above the limit, 403 unless the capture belongs to the
    device's station and is still pending and fresh, 400 unless it is a PCM 16-bit mono
    WAV."""

    authentication_classes = [_SlowUploadDeviceKeyAuthentication]
    permission_classes = [IsDevice]
    permission_exempt = "device-key"

    def dispatch(self, request, *args, **kwargs):
        if request.method == "POST":
            try:
                length = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                length = 0
            if length > diag.MAX_AUDIO_BYTES:
                return _too_large()
            # Cheap gate before reading up to 4 MiB: unsigned requests and unknown or
            # finished captures are refused unread (the capture id is an unguessable UUID).
            if not (
                request.META.get("HTTP_X_DEVICE_SIGNATURE")
                and request.META.get("HTTP_X_DEVICE_TIMESTAMP")
                and SstvDiagnosticCapture.objects.filter(
                    pk=kwargs.get("capture_id"), state=SstvDiagnosticCapture.State.PENDING
                ).exists()
            ):
                return JsonResponse({"detail": "Not available."}, status=403)
            body = request.read(diag.MAX_AUDIO_BYTES + 1)
            if len(body) > diag.MAX_AUDIO_BYTES:
                return _too_large()
            # Becomes request.body for the signature check (no second size check).
            request._body = body
        return super().dispatch(request, *args, **kwargs)

    @extend_schema(request=OpenApiTypes.BINARY, responses={201: OpenApiTypes.OBJECT})
    def post(self, request, capture_id):
        station = getattr(request.auth, "station", None)
        capture = SstvDiagnosticCapture.objects.filter(pk=capture_id).first()
        if not diag.uploadable(capture, station):
            return Response({"detail": "Not available."}, status=403)
        body = request.body
        duration = diag.wav_duration(body)
        if duration is None:
            return Response({"detail": "Not a PCM 16-bit mono WAV."}, status=400)
        if not diag.store_upload(capture_id, station, body, duration):
            return Response({"detail": "Not available."}, status=403)
        return Response({"ok": True}, status=201)
