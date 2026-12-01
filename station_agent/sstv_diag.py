"""SSTV diagnostic capture: ``sstv_rx_dump`` -> unit ring buffer -> signed upload.

The server (admin action) sends ``sstv_rx_dump{request_id, capture_id, slot}`` while an SSTV
RX runs on *slot*. The agent asks the SSTV decoder plugin for the unit's buffered raw input
(``SstvDecoderPlugin.request_dump``, a verified WAV, in memory only — no temp file) and POSTs
it over the DeviceKey-signed HTTP client (the signature covers the body hash) to
``/api/v1/stations/sstv/diag/<capture_id>/audio/`` with ``Content-Type: audio/wav``.

Reply: ``result{request_id, ok}``; on failure ``error.code`` is the ``DumpError`` code
(``not_running``/``busy``/``timeout``/``bad_dump``/``too_large``) or ``upload_failed`` /
``unsupported`` (no SSTV plugin or no uploader) / ``bad_request`` (malformed frame).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor

from station_agent import protocol as proto
from station_agent.decoders.sstv import DumpError

logger = logging.getLogger(__name__)

UPLOAD_TIMEOUT_S = 60  # per HTTP operation (connect / each read), as requests applies it
# Whole upload: ~2.9 MB must also get through a slow uplink (~100 kbit/s). The server
# accepts this upload's signature for 300 s and keeps the capture uploadable for 5 min.
UPLOAD_TOTAL_S = 240.0
UPLOAD_WORKERS = 3
DUMP_TIMEOUT_S = 20.0
REQUEST_PREFIX = "sstv-"
BAD_REQUEST = "bad_request"
UNSUPPORTED = "unsupported"
UPLOAD_FAILED = "upload_failed"

# (path, body, headers, timeout) -> response with .status_code/.close(), or None
HttpPost = Callable[[str, bytes, dict, float], object]
Send = Callable[[dict], Awaitable[None]]


def upload_path(capture_id: str) -> str:
    return f"/api/v1/stations/sstv/diag/{capture_id}/audio/"


def _capture_id(value) -> str | None:
    """Canonical UUID string (it goes into the URL path) or None."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _valid_slot(slot) -> bool:
    return isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot <= 255


class SstvDiagUploader:
    """Process-lifetime: owns the upload thread (a slow upload never ties up the default
    executor that serves serial I/O)."""

    def __init__(self, http_post: HttpPost):
        self._http_post = http_post
        # A few workers: an upload abandoned after UPLOAD_TOTAL_S keeps its thread until the
        # socket times out; the next capture must not queue behind it (server allows one
        # capture per minute, so this stays bounded).
        self._executor = ThreadPoolExecutor(
            max_workers=UPLOAD_WORKERS, thread_name_prefix="sstv-diag"
        )

    @staticmethod
    def parse(msg: dict) -> tuple[str, int] | None:
        """(capture_id, slot) of a well-formed frame, else None."""
        rid, slot = msg.get("request_id"), msg.get("slot")
        capture_id = _capture_id(msg.get("capture_id"))
        if not (isinstance(rid, str) and rid.startswith(REQUEST_PREFIX)):
            return None
        if capture_id is None or not _valid_slot(slot):
            return None
        return capture_id, slot

    async def handle(self, send: Send, decoder_host, msg: dict) -> None:
        rid = msg.get("request_id")

        async def fail(code: str) -> None:
            await send(proto.build_result(rid, False, error=(code, "")))

        parsed = self.parse(msg)
        if parsed is None:
            await fail(BAD_REQUEST)
            return
        capture_id, slot = parsed
        plugin = decoder_host.plugin("sstv") if decoder_host is not None else None
        if plugin is None or not hasattr(plugin, "request_dump"):
            await fail(UNSUPPORTED)
            return
        try:
            wav = await plugin.request_dump(slot, timeout=DUMP_TIMEOUT_S)
        except DumpError as exc:
            logger.warning("sstv diag %s: dump on slot %s failed: %s", capture_id, slot, exc.code)
            await fail(exc.code)
            return
        if not await self._upload(capture_id, wav):
            await fail(UPLOAD_FAILED)
            return
        logger.info("sstv diag %s: uploaded %d bytes from slot %s", capture_id, len(wav), slot)
        await send(proto.build_result(rid, True))

    async def _upload(self, capture_id: str, wav: bytes) -> bool:
        loop = asyncio.get_running_loop()
        path = upload_path(capture_id)
        fut = loop.run_in_executor(self._executor, self._post, path, wav)
        try:
            # The HTTP timeout bounds each operation of the thread; this one bounds our
            # wait (a stuck thread is abandoned, its late result discarded).
            return await asyncio.wait_for(asyncio.shield(fut), UPLOAD_TOTAL_S)
        except TimeoutError:
            logger.warning("sstv diag %s: upload timed out", capture_id)
            fut.cancel()  # still queued behind stalled uploads: never send it late
            fut.add_done_callback(_retrieve)
            return False

    def _post(self, path: str, wav: bytes) -> bool:
        try:
            resp = self._http_post(path, wav, {"Content-Type": "audio/wav"}, UPLOAD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - requests/IO errors
            logger.exception("sstv diag upload to %s failed", path)
            return False
        if resp is None:
            return False
        try:
            status = getattr(resp, "status_code", None)
            if not isinstance(status, int) or not 200 <= status < 300:
                logger.warning("sstv diag upload to %s: HTTP %s", path, status)
                return False
            return True
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 - best-effort
                pass


def _retrieve(fut) -> None:
    if not fut.cancelled():
        fut.exception()
