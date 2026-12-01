"""Streaming SSTV decoder (numpy). Station only — server code never imports this.

Pipeline, per block of audio:

1. **FM discriminator.** Mix to complex baseband around 1700 Hz (the middle of
   the 1100..2300 Hz SSTV band), low-pass FIR, then the phase step between
   consecutive samples is the instantaneous frequency. Output is aligned to
   the input sample index (FIR group delay removed).
2. **Leader/VIS detection** — always running, also during a picture (a new
   VIS ends the running picture). A VIS = a 1200 Hz start and stop bit and
   seven data bits with correct even parity of a known mode, all at the
   nominal 30 ms bit timing. On air the start of the header is regularly
   missing (the sender keys and plays at once, squelch swallows ~0.3-0.6 s),
   so the first leader half and the break are not required: from idle, a VIS
   right after at least 60 ms of 1900 Hz leader is accepted at once (while a
   picture runs, a VIS after less than a whole leader half needs the sync
   confirmation below). The leader yields the receiver's frequency offset,
   which is removed from everything that follows. A VIS without that leader
   (its start bit may be cut, too) counts only once the syncs of lines 1 and
   2 of its mode follow on time.
3. **Acquisition.** Some senders put seconds of extra tones between the VIS
   and line 0. The first position with good syncs three lines in a row (up
   to 10 s after the VIS) is the picture's sync train; off the VIS's line
   grid, line 0 moves there.
4. **Line decoding** (picture). Each line's 1200 Hz sync pulse is searched in
   a small window around its predicted position (matched filter on "below
   1350 Hz"). A linear regression over the recent good syncs predicts the next
   one and places the pixels — this tracks sample-rate offsets (slant).
   Pixel values are the mean frequency over each pixel's time span.
5. **Loss handling.** Lines with a missing sync are held back; a later good
   sync confirms them. After ~3 s without a good sync the picture ends
   incomplete with only the confirmed rows.
"""

import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass

import numpy as np

from .modes import (
    BLACK_HZ,
    BREAK_MS,
    BY_VIS,
    LEADER_HZ,
    LEADER_MS,
    SYNC_HZ,
    VIS_BIT_MS,
    VIS_BITS,
    VIS_ONE_HZ,
    VIS_ZERO_HZ,
    WHITE_HZ,
    Mode,
    line_segments,
    sync_offset_ms,
)

logger = logging.getLogger(__name__)

# Tests set this: an internal invariant failure raises instead of being survived.
STRICT = False


class _BufferError(RuntimeError):
    """Internal invariant: audio requested outside the kept buffer."""


@dataclass(frozen=True)
class Start:
    mode: Mode


@dataclass(frozen=True)
class Row:
    index: int
    rgb: bytes


@dataclass(frozen=True)
class End:
    complete: bool
    rows: int


Event = Start | Row | End

_MIX_HZ = 1700.0
_LP_CUTOFF_HZ = 700.0
_LP_TAPS = 97
_BLOCK_MS = 100.0  # demodulate/decode in blocks of at least this much audio

_SMOOTH_MS = 5.0  # tone detection smoothing (VIS)
_LEADER_TOL_HZ = 100.0
_LEADER_MIN_FRAC = 0.7
_LEADER_WALK_FRAC = 0.5  # a 10 ms block still counts as leader (weak signals)
_BIT_TOL_HZ = 60.0  # start/stop bit
_BIT_MIN_SPLIT_HZ = 25.0  # data bit: at least this far from 1200 Hz ...
_BIT_MAX_SPLIT_HZ = 160.0  # ... and no further than this
_MAX_OFFSET_HZ = 100.0
_MIN_LEADER_MS = 60.0  # leader needed right before a VIS (else: syncs must confirm it)
_NEAR_SYNC_HZ = 150.0  # a bare VIS candidate: start or data bit right after the edge
_BARE_START_MS = (18.0, VIS_BIT_MS - 3)  # the start bit's tail: its head may be cut
_BARE_MAX_OFFSET_HZ = 50.0
_EDGE_SLACK_MS = 2.0  # the header edge is placed rather late than early
_BARE_FLAT_HZ = 10.0  # bit-grid score within this of the best: equally good
_CONFIRM_LINES = 2
_ACQUIRE_LINES = 3  # good syncs in a row that make a picture's sync train
_ACQUIRE_DRIFT = 0.012  # sync-train spacing tolerance (sender clock offset)
_ACQUIRE_MS = 10000.0  # how long after the VIS a picture may start
_GRID_MIN_QUALITY = 0.35  # sync evidence that keeps the VIS's line grid
_DEFER = object()

_SYNC_THRESHOLD_HZ = (SYNC_HZ + BLACK_HZ) / 2  # 1350
_SYNC_MIN_QUALITY = 0.7  # a one-sided frequency step scores only ~0.5
_WIDE_SYNC_WINDOW_MS = 10.0
_FIT_POINTS = 32
_FIT_MIN_POINTS = 4
_LOSS_MS = 3000.0
_LOSS_MIN_LINES = 5
_RELOCK_LINES = 3

_LEVEL_PER_HZ = 255.0 / (WHITE_HZ - BLACK_HZ)


def _lowpass(cutoff_hz: float, sample_rate: int, taps: int) -> np.ndarray:
    n = np.arange(taps) - (taps - 1) / 2
    fc = cutoff_hz / sample_rate
    h = 2 * fc * np.sinc(2 * fc * n) * np.hamming(taps)
    return h / h.sum()


def _smooth3(x: np.ndarray) -> np.ndarray:
    """[1 2 1]/4 horizontal smoothing (edges replicated)."""
    p = np.concatenate([x[:1], x, x[-1:]])
    return (p[:-2] + 2 * p[1:-1] + p[2:]) / 4


def _yuv_to_rgb(y: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Inverse of the encoder's BT.601 studio-range conversion -> (w, 3) uint8.

    Chroma is smoothed first: it amplifies noise ~2x into RGB, and SSTV sends
    it at (at most) luminance resolution anyway."""
    y = 1.164 * (y - 16.0)
    u = _smooth3(u) - 128.0
    v = _smooth3(v) - 128.0
    rgb = np.stack([y + 1.596 * v, y - 0.813 * v - 0.391 * u, y + 2.018 * u], axis=1)
    return np.clip(np.rint(rgb), 0, 255).astype(np.uint8)


def _rgb(r: np.ndarray, g: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(np.stack([r, g, b], axis=1)), 0, 255).astype(np.uint8)


class StreamDecoder:
    """Feed s16 mono audio; get ``Start``/``Row``/``End`` events back."""

    def __init__(self, sample_rate: int = 8000):
        if sample_rate < 2 * WHITE_HZ + 1000:
            raise ValueError(f"sample rate {sample_rate} too low for SSTV")
        self.sample_rate = sample_rate
        self._spm = sample_rate / 1000.0  # samples per millisecond
        self._block = int(_BLOCK_MS * self._spm)
        self._taps = _lowpass(_LP_CUTOFF_HZ, sample_rate, _LP_TAPS)
        self._smooth = int(_SMOOTH_MS * self._spm) | 1  # odd => centred
        self._reset()

    # -- public API -------------------------------------------------------

    def feed(self, samples) -> list[Event]:
        """Decode a chunk of int16 samples; returns the events it completed."""
        chunk = np.asarray(samples)
        if chunk.size:
            self._pending.append(chunk.astype(np.float64).ravel() / 32768.0)
            self._pending_n += chunk.size
        if self._pending_n < self._block:
            return []
        return self._process()

    def flush(self) -> list[Event]:
        """End of stream: decode what is buffered, end a running picture
        (incomplete, confirmed rows only) and reset to idle."""
        # Drain the FIR delay line so the last input samples reach the buffer.
        self._pending.append(np.zeros((_LP_TAPS - 1) // 2))
        events = self._process()
        if self._mode is not None:
            # Decode the lines whose audio is complete: pad with black so the
            # sync search window and the FIR tail do not need audio after EOF.
            self._final_end = self._n_in - (_LP_TAPS - 1) // 2
            pad = math.ceil(2 * self._line_len + self._ms(50))
            self._f = np.concatenate([self._f, np.full(pad, BLACK_HZ + self._offset)])
            with self._survive(events):
                while self._mode is not None and self._decode_line(events):
                    pass
        if self._mode is not None:
            events.append(End(complete=False, rows=self._emitted))
        self._reset()
        return events

    # -- state --------------------------------------------------------------

    def _reset(self) -> None:
        self._hist = np.zeros(_LP_TAPS - 1, dtype=np.complex128)
        self._mix_phase = 0.0
        self._prev_z = complex(0.0)
        self._pending: list[np.ndarray] = []
        self._pending_n = 0
        self._n_in = 0
        self._f = np.zeros(0)
        self._f0 = -((_LP_TAPS - 1) // 2)  # absolute index of self._f[0]
        self._vis_cursor = self._f0
        self._mode: Mode | None = None
        self._final_end: int | None = None
        self._barrier: int | None = None  # a new VIS: decode only lines ending before it
        self._keep_from: float = self._f0  # oldest audio the running picture still needs

    @property
    def _end(self) -> int:
        return self._f0 + len(self._f)

    def _seg(self, a: int, b: int) -> np.ndarray:
        if a < self._f0 or b > self._end:
            # A negative slice start would wrap silently: this is a bug, not noise.
            raise _BufferError(f"audio [{a}, {b}) outside buffer [{self._f0}, {self._end})")
        return self._f[a - self._f0 : b - self._f0]

    def _trim(self, keep_from: int) -> None:
        if keep_from > self._f0:
            self._f = self._f[keep_from - self._f0 :]
            self._f0 = keep_from

    # -- demodulation -------------------------------------------------------

    def _process(self) -> list[Event]:
        if self._pending:
            x = np.concatenate(self._pending)
            self._pending = []
            self._pending_n = 0
            self._demodulate(x)
        events: list[Event] = []
        with self._survive(events):
            self._decode_available(events)
        self._trim_buffer()
        return events

    @contextmanager
    def _survive(self, events: list[Event]):
        """An internal bug (triggered by whatever audio came in) must not kill
        the decoder unit: end the running picture incomplete and keep going."""
        try:
            yield
        except _BufferError:
            if STRICT:
                raise
            logger.exception("sstv decoder invariant failed; picture ended")
            self._barrier = None
            if self._mode is not None:
                self._finish(events, complete_ok=False)

    def _decode_available(self, events: list[Event]) -> None:
        while True:
            found = self._scan_vis()
            if found is not None:
                mode, p, offset, header = found
                if self._mode is not None:
                    # Lines that end before the new header (as far as it was
                    # found) still belong to the running picture; then it ends
                    # (incomplete if cut short).
                    self._barrier = p - header
                    # Own guard: a failure here must not also lose the new picture.
                    with self._survive(events):
                        while self._mode is not None and self._decode_line(events):
                            pass
                    self._barrier = None
                    if self._mode is not None:
                        self._finish(events, complete_ok=False)
                self._start_picture(mode, p, offset)
                events.append(Start(mode))
            while self._mode is not None and self._decode_line(events):
                pass
            if found is None:
                break

    def _demodulate(self, x: np.ndarray) -> None:
        step = 2 * math.pi * _MIX_HZ / self.sample_rate
        phase = self._mix_phase + step * np.arange(len(x))
        self._mix_phase = (self._mix_phase + step * len(x)) % (2 * math.pi)
        full = np.concatenate([self._hist, x * np.exp(-1j * phase)])
        self._hist = full[-(_LP_TAPS - 1) :]
        z = np.convolve(full, self._taps, mode="valid")
        prev = np.concatenate([[self._prev_z], z[:-1]])
        self._prev_z = z[-1]
        hz = _MIX_HZ + np.angle(z * np.conj(prev)) * self.sample_rate / (2 * math.pi)
        self._f = np.concatenate([self._f, hz])
        self._n_in += len(x)

    # -- VIS ----------------------------------------------------------------

    def _ms(self, ms: float) -> int:
        return round(ms * self._spm)

    def _vis_span(self) -> tuple[int, int, int]:
        h = self._smooth // 2
        pre = self._ms(LEADER_MS)  # p - pre .. p: the leader before the VIS
        post = self._ms(VIS_BITS * VIS_BIT_MS + 10)  # p .. p + post: the VIS bits
        return h, pre, post

    def _scan_vis(self):
        """Search the not yet scanned audio for a VIS -> (mode, p, offset,
        header in front of p) or None."""
        h, pre, post = self._vis_span()
        # At stream start a candidate may come right away (a bare VIS at
        # sample 0); every look-back is clamped to the buffer.
        p_lo = max(self._f0 + h + 1, self._vis_cursor)
        p_hi = self._end - post - h
        if p_hi <= p_lo:
            return None
        base = max(self._f0 + h, p_lo - pre)  # absolute index of fs[0]
        f = self._seg(base - h, p_hi + post + h)
        c = np.concatenate([[0.0], np.cumsum(f)])
        fs = (c[self._smooth :] - c[: -self._smooth]) / self._smooth
        ind = np.concatenate([[0], np.cumsum(np.abs(fs - LEADER_HZ) < _LEADER_TOL_HZ)])
        near = np.concatenate([[0], np.cumsum(np.abs(fs - SYNC_HZ) < _NEAR_SYNC_HZ)])

        j = np.arange(p_lo - base, p_hi - base)
        mid = (LEADER_HZ + SYNC_HZ) / 2
        lead_a, lead_b = self._ms(_MIN_LEADER_MS), self._ms(5)
        after = self._ms(10)
        crossing = (fs[j - 1] >= mid) & (fs[j] < mid)

        def leader_frac(a: int) -> np.ndarray:  # stream start: only a whole window counts
            frac = (ind[j - lead_b] - ind[np.maximum(j - a, 0)]) / (a - lead_b)
            return (j >= a) & (frac >= _LEADER_MIN_FRAC)

        # The minimum leader, or a whole leader half (weak signals: over 300 ms
        # the leader is still clear where 60 ms may be noisy).
        leader = leader_frac(lead_a) | leader_frac(self._ms(LEADER_MS - 5))
        # Without a leader the VIS may follow anything, e.g. black picture content.
        low = _SYNC_THRESHOLD_HZ
        crossing_low = (fs[j - 1] >= low) & (fs[j] < low)
        # The stream may start inside a start bit: nothing above to cross from.
        crossing_low |= (base + j == -((_LP_TAPS - 1) // 2) + h + 1) & (fs[j] < low)
        tone_after = (near[j + after] - near[j]) / after >= _LEADER_MIN_FRAC
        for jj in j[(crossing & leader) | (crossing_low & tone_after)]:
            jj = int(jj)
            if crossing[jj - j[0]] and leader[jj - j[0]]:
                found = self._check_vis(jj, base, fs, ind)
            else:
                found = self._check_bare_vis(jj, base, fs)
            if found is _DEFER:
                # Not enough audio yet to confirm it: scan from here again.
                self._vis_cursor = base + jj
                return None
            if found is not None:
                # Past the candidate and the start bit: never re-detect it.
                self._vis_cursor = max(base + jj, found[1] + self._ms(VIS_BIT_MS)) + 1
                return found
        self._vis_cursor = p_hi
        return None

    def _trim_buffer(self) -> None:
        """Drop audio that neither the VIS scan nor the running picture needs."""
        h, pre, _ = self._vis_span()
        keep = self._vis_cursor - pre - h - 1
        if self._mode is not None:
            keep = min(keep, math.floor(self._keep_from) - 4)
        self._trim(keep)

    def _check_vis(self, j: int, base: int, fs: np.ndarray, ind: np.ndarray):
        """Validate a candidate start-bit edge at fs index ``j`` after a leader.

        Only the last ``_MIN_LEADER_MS`` of the leader are required: squelch
        and transmitter keying regularly swallow the first leader and the break.
        While a picture runs, a VIS after less than a whole leader half ends it
        only once the new mode's syncs confirm it (a false hit would lose it)."""
        ms = self._ms
        # The leader as far back as it reaches (at most one leader half).
        step, start = ms(10), j - ms(_MIN_LEADER_MS)
        full = True
        while start - step >= j - ms(LEADER_MS - 5):
            if start - step < 0 or ind[start] - ind[start - step] < _LEADER_WALK_FRAC * step:
                full = False
                break
            start -= step
        offset = float(np.median(fs[start : j - ms(10)])) - LEADER_HZ
        if abs(offset) > _MAX_OFFSET_HZ:
            return None
        # Refine the edge with the offset-corrected midpoint, then read raw medians.
        mid = (LEADER_HZ + SYNC_HZ) / 2 + offset
        k = j
        while k > j - 8 and fs[k - 1] < mid:
            k -= 1
        while k < j + 8 and fs[k] >= mid:
            k += 1
        p = base + k
        mode = self._read_vis(p, offset, (5, VIS_BIT_MS - 5))
        if mode is None:
            return None
        if self._mode is not None and not full:
            confirmed = self._syncs_follow(mode, p, offset)
            if not confirmed:
                return _DEFER if confirmed is None else None
        return mode, p, offset, self._header_extent(p, offset)

    def _check_bare_vis(self, j: int, base: int, fs: np.ndarray):
        """A VIS without (enough) leader in front: its start bit may be cut, too.

        Accepted only once the first lines' syncs confirm it -> (mode, p,
        offset, header), ``_DEFER`` (audio for that not there yet) or None."""
        ms = self._ms
        # Place the bit grid: the start bit begins up to one bit before the edge.
        ks = np.arange(max(0, j - ms(VIS_BIT_MS)), j + ms(5) + 1)
        c = np.concatenate([[0.0], np.cumsum(fs)])

        def mean(a_ms: float, b_ms: float) -> np.ndarray:
            a, b = ks + ms(a_ms), ks + ms(b_ms)
            return (c[b] - c[a]) / (b - a)

        score = np.abs(mean(*_BARE_START_MS) - SYNC_HZ)
        score += np.abs(mean(9 * VIS_BIT_MS + 5, 10 * VIS_BIT_MS - 5) - SYNC_HZ)
        for i in range(1, VIS_BITS - 1):
            hz = mean(i * VIS_BIT_MS + 5, (i + 1) * VIS_BIT_MS - 5)
            score += np.minimum(np.abs(hz - VIS_ONE_HZ), np.abs(hz - VIS_ZERO_HZ))
        # The score is flat while every window stays inside its bit: take the
        # middle of the flat stretch around the minimum, not its edge.
        best = int(np.argmin(score))
        flat = score <= score[best] + _BARE_FLAT_HZ
        lo = hi = best
        while lo > 0 and flat[lo - 1]:
            lo -= 1
        while hi < len(ks) - 1 and flat[hi + 1]:
            hi += 1
        p = base + int(ks[(lo + hi) // 2])

        def raw(a_ms: float, b_ms: float) -> float:
            return float(np.median(self._seg(p + ms(a_ms), p + ms(b_ms))))

        stop = (9 * VIS_BIT_MS + 5, 10 * VIS_BIT_MS - 5)
        offset = (raw(*_BARE_START_MS) + raw(*stop)) / 2 - SYNC_HZ
        if abs(offset) > _BARE_MAX_OFFSET_HZ:
            return None
        mode = self._read_vis(p, offset, _BARE_START_MS)
        if mode is None:
            return None
        confirmed = self._syncs_follow(mode, p, offset)
        if confirmed is None:
            return _DEFER
        return (mode, p, offset, self._header_extent(p, offset)) if confirmed else None

    def _header_extent(self, p: int, offset: float) -> int:
        """How far the header (leader, break, leader) in front of ``p`` reaches,
        as far as it is there: the running picture's audio ends before it.

        Rather short than long: a picture that ends right where the header
        begins must keep its last line, so the edge is refined to ~1 ms and
        then moved ``_EDGE_SLACK_MS`` towards ``p`` (past it without a leader:
        a bare VIS's ``p`` is only known to ~1 ms)."""
        ms, step, fine = self._ms, self._ms(10), self._ms(1)

        def is_leader(a: int, b: int) -> bool:
            return abs(float(np.median(self._seg(a, b))) - offset - LEADER_HZ) < _LEADER_TOL_HZ

        def leader_from(end: int) -> int:  # where the leader ending at ``end`` begins
            lo = max(self._f0, end - ms(LEADER_MS))
            a = end
            while a - step >= lo and is_leader(a - step, a):
                a -= step
            # The block in front was mostly not leader: find its edge.
            while a - 2 * fine >= lo and is_leader(a - 2 * fine, a):
                a -= fine
            return a

        end = p - ms(5)  # the start-bit edge itself is smeared
        start = leader_from(end)
        slack = ms(_EDGE_SLACK_MS)
        if start == end:
            return -slack
        brk = (p - ms(LEADER_MS + BREAK_MS) + 2, p - ms(LEADER_MS) - 2)
        if p - start >= ms(LEADER_MS - 15) and brk[0] >= self._f0:
            if abs(float(np.median(self._seg(*brk))) - offset - SYNC_HZ) < _BIT_TOL_HZ:
                start = leader_from(p - ms(LEADER_MS + BREAK_MS))
        return min(max(-slack, p - start - slack), ms(2 * LEADER_MS + BREAK_MS))

    def _read_vis(self, p: int, offset: float, start_bit: tuple[float, float]) -> Mode | None:
        """The mode of the VIS whose start bit begins at ``p``, if it is valid."""
        ms = self._ms

        def tone(a_ms: float, b_ms: float) -> float:
            return float(np.median(self._seg(p + ms(a_ms), p + ms(b_ms)))) - offset

        bits = [tone(*start_bit)]
        bits += [tone(i * VIS_BIT_MS + 5, (i + 1) * VIS_BIT_MS - 5) for i in range(1, VIS_BITS)]
        if abs(bits[0] - SYNC_HZ) > _BIT_TOL_HZ or abs(bits[-1] - SYNC_HZ) > _BIT_TOL_HZ:
            return None
        # Data bits by side of 1200 Hz: in weak signals the discriminator pulls
        # 1100/1300 towards the band centre, so fixed windows would miss them.
        data = []
        for hz in bits[1:-1]:
            if abs(hz - SYNC_HZ) < _BIT_MIN_SPLIT_HZ or abs(hz - SYNC_HZ) > _BIT_MAX_SPLIT_HZ:
                return None
            data.append(1 if hz < SYNC_HZ else 0)
        if sum(data) % 2:
            return None
        return BY_VIS.get(sum(bit << i for i, bit in enumerate(data[:7])))

    def _syncs_follow(self, mode: Mode, p: int, offset: float) -> bool | None:
        """Do the syncs of lines 1.._CONFIRM_LINES of ``mode`` follow a VIS at
        ``p``? None: the audio is not there yet. (Line 0 does not count: in
        PD/Robot its sync runs on from the stop bit, so it is no clean pulse.)"""
        spm = self._spm
        line = mode.line_ms * spm
        first = p + (VIS_BITS * VIS_BIT_MS + mode.start_ms + sync_offset_ms(mode)) * spm
        sync_len = max(2, round(mode.sync_ms * spm))
        guard = max(2, sync_len // 2)

        # The same clock drift as the acquisition allows.
        def window(k: int) -> int:
            return self._ms(_WIDE_SYNC_WINDOW_MS) + math.ceil(_ACQUIRE_DRIFT * k * line)

        last = _CONFIRM_LINES
        if self._end < round(first + last * line) + window(last) + sync_len + guard + 1:
            return None
        pos = []
        for k in range(1, last + 1):
            x, quality = self._sync_score(first + k * line, window(k), sync_len, guard, offset)
            if quality < _SYNC_MIN_QUALITY:
                return False
            pos.append(x)
        tol = max(self._ms(2), _ACQUIRE_DRIFT * line)
        return all(abs(x - pos[0] - k * line) <= tol for k, x in enumerate(pos))

    # -- picture ------------------------------------------------------------

    def _start_picture(self, mode: Mode, p: int, offset: float) -> None:
        spm = self._spm
        self._mode = mode
        self._offset = offset
        self._line = 0
        self._line_len = mode.line_ms * spm
        self._sync_off = sync_offset_ms(mode) * spm
        self._sync_len = max(2, round(mode.sync_ms * spm))
        self._guard = max(2, self._sync_len // 2)
        # Absolute (fractional) start of line 0.
        self._t0 = p + VIS_BITS * VIS_BIT_MS * spm + mode.start_ms * spm
        self._good: list[tuple[int, float]] = []
        self._outliers: list[tuple[int, float]] = []
        self._missing = 0
        self._miss_limit = max(_LOSS_MIN_LINES, math.ceil(_LOSS_MS / mode.line_ms))
        self._emitted = 0
        self._unconfirmed: list[Row] = []
        # Lines rendered into _unconfirmed: (line, Robot 36 held state before it),
        # so a relock can render them again at the corrected timing.
        self._pending_lines: list[tuple[int, object]] = []
        self._held: tuple[np.ndarray, np.ndarray] | None = None  # Robot 36 even line
        self._keep_from = self._t0 - self._ms(_WIDE_SYNC_WINDOW_MS) - 2 * self._guard
        # Until the sync train is found (some senders put seconds of extra
        # tones between the VIS and line 0): where to look for line 0 next.
        self._acquiring = True
        self._acq_from = self._t0 + self._sync_off - self._ms(_WIDE_SYNC_WINDOW_MS)
        self._acq_until = self._t0 + self._ms(_ACQUIRE_MS)
        self._layouts = []
        for parity in (0, 1):
            layout, off = [], 0.0
            for seg in line_segments(mode, parity):
                if seg.channel:
                    layout.append((seg.channel, off * spm, seg.ms * spm))
                off += seg.ms
            self._layouts.append(layout)

    def _fit(self, k: int) -> tuple[float, float] | None:
        """Regression over the recent good syncs -> (position of line k, line length)."""
        pts = self._good[-_FIT_POINTS:]
        if len(pts) < _FIT_MIN_POINTS:
            return None
        ks = np.array([p[0] for p in pts], dtype=np.float64)
        xs = np.array([p[1] for p in pts])
        km = ks.mean()
        slope = float(np.sum((ks - km) * (xs - xs.mean())) / np.sum((ks - km) ** 2))
        return float(xs.mean() + slope * (k - km)), slope

    def _predict(self, k: int) -> float:
        fit = self._fit(k)
        if fit is not None:
            return fit[0]
        if self._good:
            k0, x0 = self._good[-1]
            return x0 + (k - k0) * self._line_len
        return self._t0 + self._sync_off + k * self._line_len

    def _find_sync(self, pred: float, window: int) -> tuple[float, float]:
        """Matched filter for the sync pulse around ``pred`` -> (position, quality)."""
        return self._sync_score(pred, window, self._sync_len, self._guard, self._offset)

    def _sync_score(
        self, pred: float, window: int, s: int, g: int, offset: float
    ) -> tuple[float, float]:
        lo = round(pred) - window
        f = self._seg(lo - g, round(pred) + window + s + g + 1)
        low = (f - offset < _SYNC_THRESHOLD_HZ).astype(np.float64)
        c = np.concatenate([[0.0], np.cumsum(low)])
        x = np.arange(g, len(low) - s - g + 1)
        score = 2 * c[x + s] - 2 * c[x] - (c[x + s + g] - c[x - g])
        best = score.max()
        at = x[score == best].mean()
        return lo - g + float(at), float(best) / s

    def _acquire(self, events: list[Event]) -> bool:
        """Find the picture's sync train after the VIS: the first position
        with good syncs ``_ACQUIRE_LINES`` lines in a row, searched one line
        length at a time. The k-th sync may drift by ``_ACQUIRE_DRIFT`` of
        its distance (the sender's sound card is not exact). If the earlier
        lines of the VIS's grid show sync evidence, that grid stays; else line
        0 moves to the train. Gives up after ``_ACQUIRE_MS``."""
        line, s, g = self._line_len, self._sync_len, self._guard
        lo = round(self._acq_from)
        span = math.ceil(line)
        drift = [math.ceil(_ACQUIRE_DRIFT * k * line) + 1 for k in range(_ACQUIRE_LINES)]
        last = lo + span + (_ACQUIRE_LINES - 1) * line + drift[-1]
        need = math.ceil(last) + s + 2 * g + 2
        limit = self._barrier if self._barrier is not None else self._final_end
        if limit is not None:
            # Draining before a new VIS / at the end of the stream: search only
            # the audio before it, no need to wait for the VIS scan.
            if need > limit:
                self._finish(events, complete_ok=False)
                return True
            if self._end < need:
                return False
        elif self._end < need or need + self._ms(2 * LEADER_MS + BREAK_MS) > self._vis_cursor:
            return False
        f = self._seg(lo - g, need)
        low = (f - self._offset < _SYNC_THRESHOLD_HZ).astype(np.float64)
        c = np.concatenate([[0.0], np.cumsum(low)])
        quality = np.full(span, np.inf)
        shifts = []  # per line: where (relative to nominal) its best sync is
        for k in range(_ACQUIRE_LINES):
            d = drift[k] if k else 0
            xk = np.arange(-d, span + d) + g + round(k * line)  # sync starts in f
            q = (2 * c[xk + s] - 2 * c[xk] - (c[xk + s + g] - c[xk - g])) / s
            # Best sync within +-d of the nominal spacing.
            win = np.lib.stride_tricks.sliding_window_view(q, 2 * d + 1)
            shifts.append(win.argmax(axis=1) - d)
            quality = np.minimum(quality, win.max(axis=1))
        best = int(np.argmax(quality))
        if quality[best] < _SYNC_MIN_QUALITY:
            self._acq_from += span
            if self._acq_from > self._acq_until:
                self._finish(events, complete_ok=False)
            return True
        pos = lo + best
        window = self._ms(_WIDE_SYNC_WINDOW_MS)
        pred0 = self._t0 + self._sync_off
        n = round((pos - pred0) / line)
        on_grid = n >= 0 and abs(pos - (pred0 + n * line)) <= window + drift[min(n, 2)]
        # The train's measured line length (sender clock).
        spacing = line + (shifts[-1][best] - shifts[0][best]) / (_ACQUIRE_LINES - 1)
        if on_grid and self._grid_lines_present(n, pos, spacing):
            # The usual start: line 0 is where the VIS says (its sync may be
            # weak, or run on from the stop bit) - keep that grid.
            self._acquiring = False
            return True
        # A delayed start: line 0 is here, or one line earlier if its sync ran
        # on from a low tone before it and only its trailing edge is left
        # (searched within the drift of line 1's sync).
        e0, d = round(pos - line) + s, drift[1]
        # Only if line 0's sync search fits in the kept audio, and never back
        # before the VIS's own line 0 (e.g. onto the stop bit's edge).
        if e0 - d - s - window - 2 * g - 2 >= self._f0 and e0 - s >= pred0 - window:
            lw = self._seg(e0 - d - g, e0 + d + g) - self._offset < _SYNC_THRESHOLD_HZ
            cl = np.concatenate([[0], np.cumsum(lw)])
            at = np.arange(g, g + 2 * d + 1)  # edge candidates in lw
            before = (cl[at] - cl[at - g]) / g
            after = (cl[at + g] - cl[at]) / g
            ok = (before >= 0.8) & (after <= 0.2)
            if ok.any():
                best_edge = int(at[ok][np.argmax((before - after)[ok])])
                pos = e0 - d - g + best_edge - s
        self._t0 = pos - self._sync_off
        self._keep_from = self._t0 - window - 2 * g
        self._acquiring = False
        return True

    def _grid_lines_present(self, n: int, pos: float, spacing: float) -> bool:
        """Does the picture run back from the found train at ``pos`` to the
        VIS's line 0, ``n`` lines earlier?

        A normal start often misses the first syncs (weak, or run on from the
        stop bit), so with n <= 1 the VIS's grid always stays. Further back,
        the mean sync quality of the train extended back by n lines (+-2 ms,
        at its measured ``spacing``) must reach ``_GRID_MIN_QUALITY``; a
        sender's extra tones or noise there score ~0. (A delay of exactly one
        line is therefore not found.)"""
        if n <= 1:
            return True
        s, g, w = self._sync_len, self._guard, self._ms(2)
        q = [
            # Before the kept audio (earlier than the VIS's line 0): no evidence.
            self._sync_score(x, w, s, g, self._offset)[1] if round(x) - w - g >= self._f0 else 0.0
            for x in (pos - j * spacing for j in range(1, n + 1))
        ]
        return float(np.mean(q)) >= _GRID_MIN_QUALITY

    def _decode_line(self, events: list[Event]) -> bool:
        if self._acquiring:
            return self._acquire(events)
        mode, k = self._mode, self._line
        pred = self._predict(k)
        # Wide window until locked and while syncs are missing (so a timing
        # jump, e.g. a dropped audio buffer, can be re-acquired), tight otherwise.
        window = (
            self._ms(_WIDE_SYNC_WINDOW_MS)
            if not self._good or self._missing or self._outliers
            else max(self._ms(2), round(0.005 * self._line_len))
        )
        line_end = pred - self._sync_off + self._line_len
        need = max(line_end, pred + self._sync_len) + window + self._sync_len + 2 * self._guard + 2
        if self._end < need:
            return False
        # Does the line fit before EOF / a new leader? Use the measured line
        # length (a fast sound card makes lines shorter) plus 1 ms of slack.
        est_start, est_scale = self._placement(k, pred)
        fits_before = est_start + self._line_len * est_scale - self._ms(1)
        if self._final_end is not None and fits_before > self._final_end:
            return False
        if self._barrier is not None:
            if fits_before > self._barrier:
                return False
        elif (
            self._final_end is None
            and need + self._ms(2 * LEADER_MS + BREAK_MS) > self._vis_cursor
        ):
            # Not until the VIS scan has passed this line: a new picture's leader
            # or break inside its sync window must end the picture, not be
            # mistaken for a sync (costs ~0.9 s of live latency).
            return False

        pos, quality = self._find_sync(pred, window)
        good = quality >= _SYNC_MIN_QUALITY
        relocked = False
        if good:
            tol = max(4.0, 0.002 * self._line_len)
            if self._fit(k) is not None and abs(pos - pred) > tol:
                good = relocked = self._relock(k, pos - pred, tol)
            else:
                self._outliers = []
            if good:
                self._good.append((k, pos))
        if relocked:
            # The held-back lines were placed with the old timing: redo them.
            self._render_pending()

        start, scale = self._placement(k, pred if not good else pos)
        self._pending_lines.append((k, self._held))
        self._unconfirmed.extend(self._rows(k, start, scale))
        if good:
            self._confirm(events)
            self._missing = 0
        else:
            self._missing += 1

        self._line += 1
        if self._missing >= self._miss_limit:
            self._finish(events, complete_ok=False)
            return True
        if self._line == mode.lines:
            if self._missing <= 2:
                self._confirm(events)
            self._finish(events, complete_ok=True)
            return True
        # Audio still needed: the next line's sync search, and every held-back
        # line (a relock renders them again).
        keep = start + self._line_len * scale - self._ms(_WIDE_SYNC_WINDOW_MS) - 2 * self._guard
        if self._pending_lines:
            first = self._pending_lines[0][0]
            keep = min(keep, self._placement(first, self._predict(first))[0])
        # A relock may move a held-back line by up to the wide sync window.
        self._keep_from = keep - self._ms(_WIDE_SYNC_WINDOW_MS) - 2 * self._guard
        return True

    def _placement(self, k: int, fallback: float) -> tuple[float, float]:
        """Line start and time scale of line ``k`` (regression if available)."""
        fit = self._fit(k)
        if fit is None:
            return fallback - self._sync_off, 1.0
        # Measured line length -> time scale of the sender (sample-rate offset).
        scale = min(max(fit[1] / self._line_len, 0.98), 1.02)
        return fit[0] - self._sync_off * scale, scale

    def _render_pending(self) -> None:
        if not self._pending_lines:
            return
        self._held = self._pending_lines[0][1]
        rows: list[Row] = []
        for k, _ in self._pending_lines:
            start, scale = self._placement(k, self._predict(k))
            rows.extend(self._rows(k, start, scale))
        self._unconfirmed = rows

    def _relock(self, k: int, residual: float, tol: float) -> bool:
        """A sync far from the fit: accept only after several agreeing lines."""
        if self._outliers and (
            self._outliers[-1][0] != k - 1 or abs(self._outliers[-1][1] - residual) > tol
        ):
            self._outliers = []
        self._outliers.append((k, residual))
        if len(self._outliers) < _RELOCK_LINES:
            return False
        # The sender jumped: keep the slant estimate, shift the history by the
        # agreed offset and accept the agreeing outliers.
        shift = float(np.mean([r for _, r in self._outliers]))
        self._good = [(kk, x + shift) for kk, x in self._good[-_FIT_POINTS:]]
        self._good += [(kk, self._predict(kk) + r - shift) for kk, r in self._outliers[:-1]]
        self._outliers = []
        return True

    def _confirm(self, events: list[Event]) -> None:
        events.extend(self._unconfirmed)
        self._emitted += len(self._unconfirmed)
        self._unconfirmed = []
        self._pending_lines = []

    def _finish(self, events: list[Event], complete_ok: bool) -> None:
        complete = complete_ok and self._emitted == self._mode.height
        events.append(End(complete=complete, rows=self._emitted))
        self._mode = None

    def _levels(self, start: float, offset: float, length: float) -> np.ndarray:
        """Mean frequency of each pixel of a scan -> levels 0..255."""
        w = self._mode.width
        edges = start + offset + np.arange(w + 1) * (length / w)
        i0 = math.floor(edges[0]) - 1
        i1 = math.ceil(edges[-1]) + 2
        f = self._seg(i0, i1)
        c = np.concatenate([[0.0], np.cumsum(f)])
        # f[j] covers [i0 + j - 0.5, i0 + j + 0.5).
        ci = np.interp(edges - (i0 - 0.5), np.arange(len(c)), c)
        hz = np.diff(ci) / np.diff(edges) - self._offset
        return np.clip((hz - BLACK_HZ) * _LEVEL_PER_HZ, 0.0, 255.0)

    def _rows(self, k: int, start: float, scale: float) -> list[Row]:
        mode = self._mode
        ch = {
            name: self._levels(start, off * scale, length * scale)
            for name, off, length in self._layouts[k % 2]
        }
        rpl = mode.rows_per_line
        if mode.color in ("gbr", "rgb_scottie"):
            pixels = [_rgb(ch["r"], ch["g"], ch["b"])]
        elif mode.color == "yuv_robot72":
            pixels = [_yuv_to_rgb(ch["y"], ch["u"], ch["v"])]
        elif mode.color == "yuv_pd":
            pixels = [
                _yuv_to_rgb(ch["y0"], ch["u"], ch["v"]),
                _yuv_to_rgb(ch["y1"], ch["u"], ch["v"]),
            ]
        else:  # yuv_robot36: even line Y + V, odd line Y + U; the pair shares chroma
            if k % 2 == 0:
                self._held = (ch["y"], ch["v"])
                return []
            y0, v = self._held
            self._held = None
            return [
                Row(k - 1, _yuv_to_rgb(y0, ch["u"], v).tobytes()),
                Row(k, _yuv_to_rgb(ch["y"], ch["u"], v).tobytes()),
            ]
        return [Row(k * rpl + i, px.tobytes()) for i, px in enumerate(pixels)]
