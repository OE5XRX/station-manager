# SSTV RX robustness — plan

Branch `feat/sstv-rx-robustness`, one PR. Spec: `docs/superpowers/specs/2026-11-24-sstv-design.md`
(§5.2 changes, new §5.8 "Diagnostic capture"). User decisions 2026-12-01.

Do NOT touch `station_agent/sstv/decoder.py` (another PR works on it).

Conventions: tests top-level `tests/test_*.py`, `python -m pytest -q`, `uvx ruff@0.16.8 check . && uvx ruff@0.16.8 format --check .`,
`{% comment %}` rule, i18n: English msgids + German (Du-Form) in `locale/de/LC_MESSAGES/*.po`, `scripts/i18n.sh make && scripts/i18n.sh check`.
Server code never imports `station_agent.sstv.decoder`/`rx_unit`. The agent plugin `station_agent/decoders/sstv.py` stays stdlib-only.

## Part A — RX survives the holder's browser going away

Today: holder browser disconnects → `lock.holder_disconnected` arms `pending_release_at = now + 12 s`
→ `sweep_lock` clears → release hook ends RX + aborts TX.

New rule: while an SSTV **RX** session of the holder runs (`ActiveSstvRx` running/paused within
`RX_MAX_S`, or starting within `START_GRACE_S`, `row.user_id == lock.holder_id`) and **no SSTV
transmission is on the air** (`sending_transmissions(station)` empty), the lapsed reconnect grace does
not release the lock. TX keeps today's behaviour (release after grace → unkey).

### A1 `apps/control/lock.py`
- New registry like `register_activity_check`: `register_away_hold(fn)`; `fn(station, holder_id) -> str | None`
  returns a short reason code (e.g. `"sstv_rx"`) or None. `_away_hold(station, holder_id)` returns the first reason.
- `sweep_lock`: if `grace_lapsed` (pending_release_at set and passed) and `_away_hold(...)` → refresh
  `last_activity = now`, keep `pending_release_at` unchanged, return False (also blocks the idle path).
  When the hold ends (RX stopped / max runtime / TX started) the next sweep releases (grace already lapsed).
- `holder_disconnected` returns True iff the user was the holder (grace armed); `holder_reconnected`
  returns True iff it cleared a pending release.
- `status_with_drain` adds `holder_offline: bool` (= `pending_release_at is not None`) and
  `away_hold: str | None` (only computed when holder_offline). `lock_status(lock)` adds
  `holder_offline` too (free → False); `away_hold` default None. Keep every existing key.
- Preempt / transfer / release / force_free unchanged (they already clear `pending_release_at`;
  preempt by another user ends RX via the existing acquire hook).

### A2 `apps/sstv/control.py`
- `away_hold(station, holder_id)`: the RX condition above → `"sstv_rx"`, else None. Register in
  `apps/sstv/apps.py` `ready()` next to `register_activity_check`.

### A3 `apps/control/consumers.py` (browser consumer)
- On disconnect: if `_holder_disconnected` returned True → broadcast `control.lock` status (others
  see "holder offline" right away). On connect: if `_holder_reconnected` returned True → broadcast.
  Agent sweep loop unchanged (freed → hooks + broadcast as today).

### A4 UI (`static/js/control-logic.js` / `control-panel.js`, lock banner) — invoke `Skill("frontend-design")`
- For viewers who are not the holder: when `lock.holder_offline` show "(offline)" next to the holder;
  when `lock.away_hold === "sstv_rx"` show "SSTV reception running — holder offline". Preempt/request
  buttons stay as they are. Node tests for the logic part if the file has them.

### A5 Tests (`tests/test_sstv_rx_away_hold.py` + extend existing lock tests)
- holder disconnect during running RX → sweep after grace does NOT free; RX row unchanged; an
  `sstv_image` ingested afterwards is stored for the holder.
- disconnect during TX (`sending`) → freed after grace, release hook aborts TX (as before).
- RX ends while holder offline → next sweep frees (hooks run, passive can start after that).
- preempt by another user while held away → RX stopped (`lock preempted`), new holder.
- holder reconnects → pending cleared, broadcast, nothing ended.
- starting RX older than START_GRACE_S / RX older than RX_MAX_S → no hold.
- lock frame contains `holder_offline` / `away_hold`.

### A6 Docs
- Spec §5.2 "Holder's browser gone": replace with the new rule (user decision 2026-12-01, RX only).
- `CLAUDE.md` SSTV section: the sentence "Jeder Lock-Wechsel (… Holder-Disconnect-Grace) beendet RX"
  → mention the away hold.

## Part B — admin diagnostic capture of RX audio

### B1 `station_agent/sstv/rx_unit.py` (numpy side, unit)
- Ring buffer of the last `RING_SECONDS = 180` s of raw s16le input (`rate*2*180` bytes, 2.88 MB at
  8 kHz). Appended **in the event-loop thread** after each `_step` (return the raw usable bytes from
  `_step`), so a dump never races the executor.
- Client→unit commands: one JSON line per command on the existing connection (today input is
  ignored). `{"t":"dump"}` → the unit streams, interleaved with normal events (line protocol intact):
  `{"t":"dump_begin","bytes":N,"rate":R,"seconds":S}`, then `{"t":"dump_chunk","data":"<b64>"}`
  (≤ 24 KiB raw per chunk, `await writer.drain()` between chunks so `MAX_CLIENT_BUFFER` is never hit),
  then `{"t":"dump_end","sha256":"<hex of the WAV bytes>"}`. Payload = a complete WAV (RIFF, PCM 16-bit
  mono, `rate`) of the buffered audio, oldest first. No filesystem, no path (nothing to inject). Unknown
  / malformed / over-long (> 1 KiB) command lines are ignored. One dump at a time; a second request
  while streaming is ignored. Event lines (`row` etc.) can appear between chunks.
- Tests (`tests/test_sstv_rx_unit*.py` style, need numpy): ring size capped at 180 s, dump = exactly the
  last N s (byte-exact, wrap-around), valid WAV header, sha256, rows still delivered during a dump,
  garbage command ignored.

### B2 `station_agent/decoders/sstv.py` (plugin, stdlib-only)
- Keep the current session's writer per slot. `async def request_dump(slot, timeout=20.0) -> bytes`:
  writes `{"t":"dump"}\n`, collects chunks (from `_handle`; dump lines must bypass the `_finalizing`
  early-return only as far as needed — a dump during stop may fail), verifies size ≤ `MAX_DUMP_BYTES`
  (4 MiB) during collection, sha256 and `RIFF…WAVE` header. Errors → `DumpError(code)` with codes
  `not_running` (no live session on that slot), `busy`, `timeout`, `bad_dump`, `too_large`.
  A session reconnect fails a pending dump (`bad_dump`).

### B3 Agent frame + upload
- Server→agent frame `sstv_rx_dump{request_id, capture_id, slot}` (`request_id` starts with `sstv-`).
  Dispatch where `decoder_*` frames are handled (DecoderHost lives in `ControlClient`); find the
  SSTV plugin instance, `request_dump`, then upload with the existing DeviceKey-signed HTTP client
  (the one `sstv_tx` uses for downloads; signature covers the body hash):
  `POST /api/v1/stations/sstv/diag/<capture_id>/audio/`, `Content-Type: audio/wav`, body = WAV.
  Upload runs in an executor with a timeout (60 s); the WAV is only held in memory (no temp file —
  if a temp file is unavoidable, delete it in `finally`).
- Reply `result{request_id, ok}`; failure `ok:false, error:{code, message:""}` with the DumpError code or
  `upload_failed` / `unsupported` (no SSTV plugin) / `bad_request`.
- Tests: frame → plugin fake → fake HTTP client receives the exact bytes + correct path/headers; every
  error path returns the right code; a second concurrent dump → `busy`.

### B4 Server model + migration (`apps/sstv`)
`SstvDiagnosticCapture`: `id` UUID pk, `station` FK CASCADE, `created_at` auto, `created_by` FK
SET_NULL, `state` (`pending`/`done`/`failed`), `error` CharField(64, blank), `audio` FileField
(`upload_to` under `sstv/diagnostics/`, same storage as SstvImage), `size` int, `note` CharField(200, blank).
File deleted via `post_delete` signal on_commit (like the existing SSTV files).

### B5 Permission
New area in `apps/accounts/permissions.py`: `"sstv_diagnostics": Area(_("SSTV diagnostics"), manage=AD,
verb_labels={"manage": _("Record and download SSTV receive audio")})`. Update the permission matrix
test (it must assert only admins pass) and whatever UI-applicability map exists.

### B6 Server views
- `POST` (web, CSRF, `sstv_diagnostics.manage`) "capture": only when the station's `ActiveSstvRx` is
  `running` (else 409 `no_active_sstv`), agent connected, no other pending capture < 60 s for the
  station (429/409 `busy`). Creates the row (pending), sends `sstv_rx_dump` to the agent via
  `control.send_to_agent`, audits ("SSTV diagnostic capture requested", no free text from the note in
  the audit — or scrubbed), returns JSON / HTMX partial.
- Agent upload API (`apps/sstv/api_views.py`, DeviceKey, `login_not_required`): 403 unless the capture
  belongs to the device's station and is `pending` and younger than 5 min; 413 if
  `Content-Length` > 4 MiB or the read body exceeds it (read at most limit+1); 400 unless
  `RIFF....WAVE`. Stores file, `size`, state `done`, audit "SSTV diagnostic capture saved (N s)",
  broadcast a small `sstv_diag` update to the station browsers (admins see it in the list).
- Agent `result` for a `sstv-diag-` request with `ok:false` → capture `failed` + `error` code (via the
  existing `_sstv_result` routing in the consumer / `apps/sstv/control.py` result handling).
- Download view: `sstv_diagnostics.manage` only, `FileResponse` `audio/wav`, attachment,
  `Cache-Control: no-store`; 404 for non-`done`. Delete view (admin) optional.
- UI: in the SSTV section, admins only: button "Save diagnostic recording (last 3 min)" with an
  optional note, enabled while RX is running, plus a list of the station's captures (time, user,
  size, state, download). Invoke `Skill("frontend-design")`. German strings Du-Form
  ("Diagnose-Mitschnitt sichern (letzte 3 min)").

### B7 Retention (`apps/audit/retention.py`)
Step `sstv_diagnostic_captures`: delete captures older than `SstvSettings`/setting
`SSTV_DIAG_RETENTION_DAYS` (default 14; `< 1` counts as 1), and `pending`/`failed` older than 1 h.
Batched, idempotent, `RETENTION_ENFORCE`/`--dry-run` respected, legal hold (`held_user_ids`) respected
for `created_by`. Tests like the existing sstv retention steps.

### B8 E2E light (`tests/test_sstv_diag_e2e.py`)
Real `RxUnit` fed with synthetic audio over a pipe + real plugin over localhost TCP → `request_dump`
→ agent upload handler with a fake HTTP client that calls the real Django upload view (test client,
signed) → capture `done`, file bytes == last 180 s of input as WAV. Skip if numpy missing.

### B9 Docs
Spec new §5.8 "Diagnostic capture (admin)"; CLAUDE.md SSTV section: one bullet (ring 180 s in the
unit, streamed over the socket, admin-only, 14 d retention, privacy-policy note).
