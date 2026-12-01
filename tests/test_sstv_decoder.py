"""SSTV streaming decoder (station_agent/sstv/decoder.py).

Signals are synthetic: ``encode()`` of a deterministic test picture, with
white noise, resampling and truncation applied before decoding. Exception: the
off-air recordings in ``fixtures/sstv/``.
"""

import lzma
import time
from pathlib import Path

import numpy as np
import pytest

from station_agent.sstv import decoder as decoder_module
from station_agent.sstv.decoder import End, Row, Start, StreamDecoder
from station_agent.sstv.encoder import encode
from station_agent.sstv.modes import MODES, sync_offset_ms

SR = 8000
CHUNK = SR // 50  # 20 ms


def _picture(w, h):
    """Colour bars on top, RGB gradients below."""
    x = np.arange(w)[None, :].repeat(h, 0)
    y = np.arange(h)[:, None].repeat(w, 1)
    bars = np.array(
        [
            (191, 191, 191),
            (191, 191, 0),
            (0, 191, 191),
            (0, 191, 0),
            (191, 0, 191),
            (191, 0, 0),
            (0, 0, 191),
            (16, 16, 16),
        ]
    )
    img = np.zeros((h, w, 3), dtype=np.int64)
    img[:] = bars[(x * 8) // w]
    lower = y >= h // 2
    img[lower, 0] = (x * 255 // (w - 1))[lower]
    img[lower, 1] = ((y - h // 2) * 255 // (h - h // 2 - 1))[lower]
    img[lower, 2] = 255 - (x * 255 // (w - 1))[lower]
    return img.astype(np.uint8)


_PCM_CACHE = {}


def _clean(key):
    if key not in _PCM_CACHE:
        m = MODES[key]
        pic = _picture(m.width, m.height)
        pcm = np.frombuffer(encode(m, pic.tobytes()), dtype="<i2").astype(np.float64)
        _PCM_CACHE[key] = (pic, pcm)
    return _PCM_CACHE[key]


def _awgn(signal, snr_db, rng):
    power = np.mean(signal**2)
    return signal + rng.normal(0.0, np.sqrt(power / 10 ** (snr_db / 10)), len(signal))


def _noise(seconds, rng, std=0.3 * 32767):
    return rng.normal(0.0, std, int(seconds * SR))


def _to_i16(x):
    return np.clip(np.round(x), -32768, 32767).astype(np.int16)


def _run(audio, chunk=CHUNK):
    dec = StreamDecoder(SR)
    audio = _to_i16(audio)
    events = []
    for i in range(0, len(audio), chunk):
        events += dec.feed(audio[i : i + chunk])
    events += dec.flush()
    return events


def _rows(events, mode):
    rows = [e for e in events if isinstance(e, Row)]
    return rows, np.frombuffer(b"".join(r.rgb for r in rows), dtype=np.uint8).reshape(
        len(rows), mode.width, 3
    )


def _assert_complete(events, key, max_err):
    m = MODES[key]
    pic, _ = _clean(key)
    starts = [e for e in events if isinstance(e, Start)]
    ends = [e for e in events if isinstance(e, End)]
    assert [s.mode for s in starts] == [m]
    assert ends == [End(complete=True, rows=m.height)]
    rows, got = _rows(events, m)
    assert [r.index for r in rows] == list(range(m.height))
    assert all(len(r.rgb) == m.width * 3 for r in rows)
    # Event order: Start, then rows, then End.
    assert isinstance(events[0], Start) and isinstance(events[-1], End)
    err = np.mean(np.abs(got.astype(np.int64) - pic.astype(np.int64)))
    assert err < max_err, f"{key}: mean abs pixel error {err:.1f}"


@pytest.mark.parametrize("key", sorted(MODES))
def test_roundtrip_every_mode(key):
    rng = np.random.default_rng(1)
    _, pcm = _clean(key)
    audio = np.concatenate([_noise(0.5, rng, 300), pcm, _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 12)


def _resample(x, factor):
    """Stretch ``x`` to ``len(x) * factor`` samples (a slow/fast sound card)."""
    n = int(len(x) * factor)
    return np.interp(np.arange(n) / factor, np.arange(len(x)), x)


@pytest.mark.parametrize("key", sorted(MODES))
def test_sample_rate_offset_tolerated(key):
    rng = np.random.default_rng(2)
    _, pcm = _clean(key)
    audio = np.concatenate([_noise(0.5, rng, 300), _resample(pcm, 1.001), _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 20)


@pytest.mark.parametrize(
    ("key", "factor"),
    [(k, f) for k in ("martin1", "scottie1", "pd90", "robot36") for f in (0.995, 1.005)]
    + [("martin1", 1.01), ("scottie1", 1.01), ("robot36", 1.01)],
)
def test_large_sample_rate_offset_tolerated(key, factor):
    # A sender whose sound card is off by up to 1 %: the sync train must
    # still be acquired (its spacing is not the nominal line length).
    rng = np.random.default_rng(23)
    _, pcm = _clean(key)
    audio = np.concatenate([_noise(0.5, rng, 300), _resample(pcm, factor), _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    assert [e.mode.key for e in events if isinstance(e, Start)] == [key]
    assert events[-1].rows >= MODES[key].height - 4


def test_sample_rate_offset_negative_tolerated():
    rng = np.random.default_rng(3)
    _, pcm = _clean("scottiedx")
    audio = np.concatenate([_noise(0.5, rng, 300), _resample(pcm, 0.999), _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), "scottiedx", 20)


def test_signal_loss_midpicture():
    rng = np.random.default_rng(4)
    m = MODES["martin1"]
    _, pcm = _clean("martin1")
    vis = int(0.91 * SR)
    cut = vis + int(0.4 * (len(pcm) - vis))
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[:cut], _noise(10.0, rng)])
    events = _run(_awgn(audio, 20, rng))
    starts = [e for e in events if isinstance(e, Start)]
    ends = [e for e in events if isinstance(e, End)]
    assert len(starts) == 1 and len(ends) == 1
    assert ends[0].complete is False
    assert abs(ends[0].rows - 0.4 * m.height) <= 5
    rows, _ = _rows(events, m)
    assert len(rows) == ends[0].rows
    assert isinstance(events[-1], End)


def test_flush_mid_picture_ends_incomplete():
    m = MODES["robot36"]
    _, pcm = _clean("robot36")
    half = int(0.91 * SR) + (len(pcm) - int(0.91 * SR)) // 2
    dec = StreamDecoder(SR)
    events = dec.feed(_to_i16(pcm[:half]))
    events += dec.flush()
    end = events[-1]
    assert isinstance(end, End) and end.complete is False
    assert abs(end.rows - m.height // 2) <= 4
    assert dec.flush() == []


def test_two_pictures_back_to_back():
    rng = np.random.default_rng(5)
    _, a = _clean("robot36")
    _, b = _clean("martin2")
    audio = np.concatenate([_noise(0.5, rng, 300), a, b, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    kinds = [type(e).__name__ for e in events if not isinstance(e, Row)]
    assert kinds == ["Start", "End", "Start", "End"]
    starts = [e.mode.key for e in events if isinstance(e, Start)]
    assert starts == ["robot36", "martin2"]
    assert [e for e in events if isinstance(e, End)] == [
        End(complete=True, rows=240),
        End(complete=True, rows=256),
    ]


def _speech_like(seconds, rng):
    """Voice stand-in: three formant tones hopping every 50-250 ms, syllabic envelope."""
    n = int(seconds * SR)
    out = np.zeros(n)
    pos = 0
    phases = np.zeros(3)
    while pos < n:
        seg = min(n - pos, int(rng.uniform(0.05, 0.25) * SR))
        freqs = (rng.uniform(250, 900), rng.uniform(900, 2500), rng.uniform(2000, 3500))
        amps = (1.0, rng.uniform(0.3, 0.8), rng.uniform(0.1, 0.4))
        t = np.arange(seg)
        for i, (f, a) in enumerate(zip(freqs, amps, strict=True)):
            out[pos : pos + seg] += a * np.sin(phases[i] + 2 * np.pi * f * t / SR)
            phases[i] += 2 * np.pi * f * seg / SR
        pos += seg
    env = 0.5 + 0.5 * np.sin(2 * np.pi * 4.0 * np.arange(n) / SR)
    return 9000 * out * env + rng.normal(0, 300, n)


def test_noise_and_voice_never_start():
    rng = np.random.default_rng(6)
    dec = StreamDecoder(SR)
    events = []
    # 30 min of white noise, fed in 20 ms chunks, generated 60 s at a time.
    for _ in range(30):
        block = _to_i16(_noise(60.0, rng))
        for i in range(0, len(block), CHUNK):
            events += dec.feed(block[i : i + CHUNK])
    voice = _to_i16(_speech_like(60.0, rng))
    for i in range(0, len(voice), CHUNK):
        events += dec.feed(voice[i : i + CHUNK])
    events += dec.flush()
    assert events == []


def _tone(hz, ms):
    t = np.arange(int(ms * SR / 1000))
    return 0.9 * 32767 * np.sin(2 * np.pi * hz * t / SR)


def test_bad_vis_parity_rejected():
    rng = np.random.default_rng(7)
    _, pcm = _clean("martin1")
    bad = pcm.copy()
    # Parity bit = 9th VIS bit (start bit at 610 ms): 850..880 ms. Martin M1
    # (VIS 44 = 0101100b) has odd weight, so parity is 1 (1100 Hz); send 0.
    a, b = int(0.850 * SR), int(0.880 * SR)
    bad[a:b] = _tone(1300, 30)[: b - a]
    audio = np.concatenate([_noise(0.5, rng, 300), bad, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 30, rng))
    assert not [e for e in events if isinstance(e, Start)]
    # ...while the unmodified signal is accepted (the test is not vacuous).
    good = np.concatenate([_noise(0.5, rng, 300), pcm, _noise(1.0, rng, 300)])
    assert [e for e in _run(_awgn(good, 30, rng)) if isinstance(e, Start)]


# The VIS header of encode(): leader 300 ms, break 10 ms, leader 300 ms, then
# the start bit at 610 ms. On air the first part is regularly missing: the
# sender keys and plays at the same time, transmitter and receiver squelch
# swallow ~0.3-0.6 s.
_VIS_AT_S = 0.61


@pytest.mark.parametrize("key", sorted(MODES))
@pytest.mark.parametrize("leader_ms", [300, 60])
def test_vis_after_a_partial_leader_starts(key, leader_ms):
    rng = np.random.default_rng(8)
    _, pcm = _clean(key)
    cut = pcm[int((_VIS_AT_S - leader_ms / 1000) * SR) :]
    audio = np.concatenate([_noise(0.5, rng, 300), cut, _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 12)


@pytest.mark.parametrize("key", sorted(MODES))
@pytest.mark.parametrize("cut_ms", [0, 10])  # no leader at all / start bit cut, too
def test_bare_vis_confirmed_by_the_syncs_starts(key, cut_ms):
    rng = np.random.default_rng(15)
    _, pcm = _clean(key)
    cut = pcm[int(_VIS_AT_S * SR) + int(cut_ms * SR / 1000) :]
    audio = np.concatenate([_noise(0.5, rng, 300), cut, _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 12)


@pytest.mark.parametrize(
    ("key", "other"), [("pd120", "pd90"), ("martin1", "scottie1"), ("robot36", "robot72")]
)
def test_bare_vis_without_its_syncs_rejected(key, other):
    # Without a leader the VIS alone is not enough: the syncs of the mode it
    # announces must follow. Here: noise, or a picture of a similar mode.
    rng = np.random.default_rng(16)
    vis = slice(int(_VIS_AT_S * SR), int(0.91 * SR))
    _, pcm = _clean(key)
    _, body = _clean(other)
    for tail in (_noise(5.0, rng, 300), body[int(0.91 * SR) :]):
        audio = np.concatenate([_noise(0.5, rng, 300), pcm[vis], tail, _noise(1.0, rng, 300)])
        events = _run(_awgn(audio, 20, rng))
        assert not [e for e in events if isinstance(e, Start)]
    # ...while the same bare VIS with its own picture is accepted.
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[vis.start :], _noise(1.0, rng, 300)])
    assert [e.mode.key for e in _run(_awgn(audio, 20, rng)) if isinstance(e, Start)] == [key]


def _iphone_preamble():
    """What an iPhone SSTV app sends before the VIS: ~2 s of 600 Hz, then one
    ~600 ms 1900 Hz leader without a break."""
    return np.concatenate([_tone(600, 2000), _tone(1900, 600)])


def test_vis_after_an_iphone_app_preamble_starts():
    rng = np.random.default_rng(18)
    _, pcm = _clean("pd120")
    body = pcm[int(_VIS_AT_S * SR) :]
    audio = np.concatenate(
        [_noise(0.5, rng, 300), _iphone_preamble(), body, _noise(1.0, rng, 300)]
    )
    _assert_complete(_run(_awgn(audio, 20, rng)), "pd120", 12)


def _extra_tones(last_hz):
    """What the same app sends between the VIS and line 0 (as heard on air):
    ~3 s of 1500/1900 Hz alternation, then ~1.3 s of one tone (340 Hz)."""
    alternation = np.concatenate([_tone(1500 if i % 2 else 1900, 100) for i in range(30)])
    return np.concatenate([alternation, _tone(last_hz, 1300)])


@pytest.mark.parametrize("key", ["pd90", "pd120", "martin1", "scottie1", "robot36"])
@pytest.mark.parametrize("last_hz", [340, 1200])  # 1200: line 0's sync runs on from it
def test_picture_after_extra_tones_decodes(key, last_hz):
    # The picture is not on the VIS's line grid: the sync train must be
    # acquired where it really starts.
    rng = np.random.default_rng(19)
    _, pcm = _clean(key)
    audio = np.concatenate(
        [
            _noise(0.5, rng, 300),
            _iphone_preamble(),
            pcm[int(_VIS_AT_S * SR) : int(0.91 * SR)],
            _extra_tones(last_hz),
            pcm[int(0.91 * SR) :],
            _noise(1.0, rng, 300),
        ]
    )
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 12)


@pytest.mark.parametrize("key", ["pd90", "robot36", "martin1"])
@pytest.mark.parametrize("lines", [2, 6])  # exactly 1 line: indistinguishable from a weak line 0
@pytest.mark.parametrize("shift_ms", [-3, 0, 3])
def test_picture_delayed_by_whole_lines_decodes(key, lines, shift_ms):
    # A delay of (about) whole lines puts the picture back on the VIS's line
    # grid: it must still start at its real line 0, not at the VIS's.
    rng = np.random.default_rng(24)
    m = MODES[key]
    _, pcm = _clean(key)
    gap = _noise(lines * m.line_ms / 1000 + shift_ms / 1000, rng, 300)
    vis = int(0.91 * SR)
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[:vis], gap, pcm[vis:], _noise(1.0, rng)])
    _assert_complete(_run(_awgn(audio, 20, rng)), key, 12)


@pytest.mark.parametrize("shift_ms", [-9, -7, 7])
def test_picture_delayed_just_off_whole_lines_decodes(shift_ms):
    # The train extended back to the VIS's line 0 lands at the edge of the
    # kept audio: must not read outside it (and lose the picture).
    rng = np.random.default_rng(25)
    m = MODES["pd90"]
    _, pcm = _clean("pd90")
    gap = _noise(12 * m.line_ms / 1000 + shift_ms / 1000, rng, 300)
    vis = int(0.91 * SR)
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[:vis], gap, pcm[vis:], _noise(1.0, rng)])
    _assert_complete(_run(_awgn(audio, 20, rng)), "pd90", 12)


@pytest.mark.parametrize("key", ["robot36", "martin1", "pd90"])
@pytest.mark.parametrize("seed", [1, 5])
def test_weak_first_syncs_keep_the_vis_line_grid(key, seed):
    # At 3 dB the first syncs are often too weak for the sync train: the
    # picture must still start at the VIS's line 0 (Robot 36: a one-line
    # shift swaps the chroma lines -> mean error ~90).
    rng = np.random.default_rng(seed)
    m = MODES[key]
    pic, pcm = _clean(key)
    audio = np.concatenate([_noise(0.5, rng, 300), pcm, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 3, rng))
    rows, got = _rows(events, m)
    assert len(rows) >= m.height - 4
    err = np.abs(got.astype(int) - pic[[r.index for r in rows]].astype(int)).mean()
    assert err < 60, f"{key}: {err:.0f}"


def test_leader_tone_gap_after_the_vis_is_not_a_line():
    # A 1900 Hz gap after the VIS: the stop bit's edge must not be taken for
    # line 0's sync (the picture would start inside the VIS).
    rng = np.random.default_rng(26)
    _, pcm = _clean("pd90")
    vis = int(0.91 * SR)
    audio = np.concatenate(
        [_noise(0.5, rng, 300), pcm[:vis], _tone(1900, 683.04), pcm[vis:], _noise(1.0, rng, 300)]
    )
    _assert_complete(_run(_awgn(audio, 20, rng)), "pd90", 12)


@pytest.mark.parametrize(
    ("key", "factor"),
    [("martin1", 0.992), ("martin1", 1.008), ("pd90", 0.995), ("pd90", 1.005)],
)
def test_bare_vis_with_a_sample_rate_offset(key, factor):
    # The sync confirmation of a bare VIS allows the same clock drift as the
    # acquisition (PD 90's line tracking itself ends near 0.8 %).
    rng = np.random.default_rng(27)
    _, pcm = _clean(key)
    cut = _resample(pcm[int(_VIS_AT_S * SR) :], factor)
    audio = np.concatenate([_noise(0.5, rng, 300), cut, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    assert [e.mode.key for e in events if isinstance(e, Start)] == [key]
    assert events[-1].rows >= MODES[key].height - 4


def test_two_pictures_in_one_chunk():
    # Everything arrives in one feed(): the first picture's acquisition must
    # not be cut off by the second VIS that the same scan already found.
    _, a = _clean("pd90")
    _, b = _clean("robot36")
    gap = np.concatenate([_extra_tones(340)])
    vis = int(0.91 * SR)
    audio = np.concatenate([a[:vis], gap, a[vis:], b, np.zeros(SR)])
    events = _run(audio, chunk=len(audio))
    assert [e for e in events if isinstance(e, End)] == [
        End(complete=True, rows=256),
        End(complete=True, rows=240),
    ]


@pytest.mark.parametrize("key", ["pd120", "martin1"])
def test_bare_vis_at_stream_start(key):
    _, pcm = _clean(key)
    audio = np.concatenate([pcm[int(_VIS_AT_S * SR) :], np.zeros(SR)])
    _assert_complete(_run(audio), key, 12)


def test_vis_without_a_picture_gives_up():
    rng = np.random.default_rng(21)
    _, pcm = _clean("pd90")
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[: int(0.91 * SR)], _noise(20.0, rng)])
    dec = StreamDecoder(SR)
    events = []
    audio = _to_i16(audio)
    for i in range(0, len(audio), CHUNK):
        events += dec.feed(audio[i : i + CHUNK])
    # Ended while the stream still runs (~10 s after the VIS), nothing decoded.
    assert events == [Start(MODES["pd90"]), End(complete=False, rows=0)]


def _cpu_ratio(audio):
    """Decoder CPU time / audio duration (process time, so a busy runner only
    slows the wall clock)."""
    dec = StreamDecoder(SR)
    audio = _to_i16(audio)
    t = time.process_time()
    for i in range(0, len(audio), CHUNK):
        dec.feed(audio[i : i + CHUNK])
    dec.flush()
    return (time.process_time() - t) / (len(audio) / SR)


def test_cpu_stays_low_on_hard_signals():
    # The station runs the decoder with a CPU quota on a CM4 (~10-20x slower
    # than a CI runner): sync loss, relocks, acquisition and garbage must stay
    # far below real time. Typical here: ~0.005.
    rng = np.random.default_rng(22)
    _, pd = _clean("pd90")
    _, m1 = _clean("martin1")
    vis = int(0.91 * SR)
    jumpy = np.concatenate([m1[i : i + 18360] for i in range(0, len(m1), 18400)])
    bursts = pd.copy()
    for at in range(2 * SR, len(bursts), int(2.5 * SR)):  # 400 ms noise every 2.5 s
        bursts[at : at + int(0.4 * SR)] = _noise(0.4, rng)
    signals = {
        "vis then noise": np.concatenate([pd[:vis], _noise(20.0, rng)]),
        "lost mid picture": np.concatenate([pd[: len(pd) // 3], _noise(30.0, rng)]),
        "timing jumps": jumpy,
        "noise bursts": bursts,
        "extra tones": np.concatenate([pd[:vis], _extra_tones(340), pd[vis:]]),
        "voice": _speech_like(60.0, rng),
    }
    for name, sig in signals.items():
        ratio = _cpu_ratio(_awgn(np.concatenate([_noise(0.5, rng, 300), sig]), 20, rng))
        assert ratio < 0.05, f"{name}: {ratio:.3f} x real time"


def test_vis_after_a_short_leader_at_stream_start():
    _, pcm = _clean("pd120")
    audio = np.concatenate([pcm[int((_VIS_AT_S - 0.06) * SR) :], np.zeros(SR)])
    _assert_complete(_run(audio), "pd120", 12)


@pytest.mark.parametrize("leader_ms", [0, 60, 300, 320, 610])
@pytest.mark.parametrize(("first", "second"), [("robot36", "pd120"), ("martin1", "robot36")])
def test_cut_header_vis_ends_a_running_picture(first, second, leader_ms):
    # A new picture with a cut header interrupts a running one: the old one
    # ends incomplete with all its rows up to the new header, the new one is
    # decoded completely.
    rng = np.random.default_rng(17)
    m = MODES[first]
    _, a = _clean(first)
    _, b = _clean(second)
    line = m.line_ms * SR / 1000
    cut = int(0.91 * SR + m.start_ms * SR / 1000 + 100.5 * line)  # mid line 100
    audio = np.concatenate(
        [
            _noise(0.5, rng, 300),
            a[:cut],
            b[int((_VIS_AT_S - leader_ms / 1000) * SR) :],
            _noise(1.0, rng, 300),
        ]
    )
    events = _run(_awgn(audio, 20, rng))
    summary = [
        (type(e).__name__, e.mode.key if isinstance(e, Start) else None)
        for e in events
        if not isinstance(e, Row)
    ]
    assert summary == [("Start", first), ("End", None), ("Start", second), ("End", None)]
    ends = [e for e in events if isinstance(e, End)]
    assert ends[0] == End(complete=False, rows=100 * m.rows_per_line)
    assert ends[1] == End(complete=True, rows=MODES[second].height)


@pytest.mark.parametrize("leader_ms", [0, 60, 300])
@pytest.mark.parametrize(("first", "second"), [("robot36", "pd120"), ("martin1", "robot36")])
def test_cut_header_vis_right_after_a_complete_picture(first, second, leader_ms):
    # Back to back: the first picture's last line ends right where the new
    # (cut) header begins. It must stay complete with all its rows.
    rng = np.random.default_rng(20)
    _, a = _clean(first)
    _, b = _clean(second)
    audio = np.concatenate(
        [
            _noise(0.5, rng, 300),
            a,
            b[int((_VIS_AT_S - leader_ms / 1000) * SR) :],
            _noise(1.0, rng, 300),
        ]
    )
    events = _run(_awgn(audio, 20, rng))
    assert [e for e in events if isinstance(e, End)] == [
        End(complete=True, rows=MODES[first].height),
        End(complete=True, rows=MODES[second].height),
    ]


# Real off-air recordings (8 kHz, int8 = s16 scaled to the peak, xz):
# rec6: station -> handheld, PD 120 with the full header from 0.819 s (VIS at
# ~1.427 s), the whole picture. rec5: a real cut header, only ~70 ms of the
# second leader before the VIS (~2.03 s), the first ~20 s of the picture (72 rows).
# rxcap_pd90_iphone: PD 90 from an iPhone app received on the station, 100 s.
# rxcap_pd120_iphone_low_level: two PD 120 sends from an iPhone app received on
# the station at a low level (~-46 dBFS), 169 s; both cut short by the sender.
_FIXTURES = Path(__file__).parent / "fixtures" / "sstv"
_REC6_HEADER_S = 0.819


def _recording(name):
    q = np.frombuffer(lzma.decompress((_FIXTURES / name).read_bytes()), dtype=np.int8)
    return q.astype(np.float64) * 256


@pytest.mark.parametrize("mute_ms", [0, 300, 450, 550, 620])
def test_recording_with_a_cut_header_starts(mute_ms):
    audio = _recording("rec6_pd120.s8.xz")
    a = int(_REC6_HEADER_S * SR)
    audio[a : a + int(mute_ms * SR / 1000)] = 0.0
    events = _run(audio)
    assert [e.mode.key for e in events if isinstance(e, Start)] == ["pd120"]
    rows = [e for e in events if isinstance(e, Row)]
    assert len(rows) >= 480
    if mute_ms == 0:
        assert events[-1] == End(complete=True, rows=496)


def test_recording_of_an_iphone_app_decodes():
    # Off-air PD 90 from an iPhone SSTV app on the station (preamble of
    # 600 Hz + one leader, extra tones after the VIS).
    events = _run(_recording("rxcap_pd90_iphone.s8.xz"))
    assert [e.mode.key for e in events if isinstance(e, Start)] == ["pd90"]
    assert events[-1] == End(complete=True, rows=256)


def test_recording_at_a_low_level_starts_both_pictures():
    events = _run(_recording("rxcap_pd120_iphone_low_level.s8.xz"))
    assert [e.mode.key for e in events if isinstance(e, Start)] == ["pd120", "pd120"]
    ends = [e for e in events if isinstance(e, End)]
    assert len(ends) == 2 and ends[0].rows >= 100 and ends[1].rows >= 60


def test_recording_with_a_short_leader_starts():
    events = _run(_recording("rec5_pd120_cut_header.s8.xz"))
    assert [e.mode.key for e in events if isinstance(e, Start)] == ["pd120"]
    assert len([e for e in events if isinstance(e, Row)]) >= 60


@pytest.mark.parametrize("chunk", [7, 4099])
def test_chunking_does_not_matter(chunk):
    m = MODES["robot36"]
    _, pcm = _clean("robot36")
    events = _run(pcm, chunk=chunk)
    assert events[-1] == End(complete=True, rows=240)
    _, got = _rows(events, m)
    _, ref = _rows(_run(pcm), m)
    assert got.shape == ref.shape == (240, 320, 3)
    # Same pixels as the 20 ms reference (float rounding may flip a level).
    assert np.max(np.abs(got.astype(int) - ref.astype(int))) <= 1


def _shift(x, hz):
    """Shift every frequency in ``x`` by ``hz`` (mistuned SSB receiver)."""
    n = len(x)
    h = np.zeros(n)
    h[0] = 1
    h[1 : (n + 1) // 2] = 2
    if n % 2 == 0:
        h[n // 2] = 1
    analytic = np.fft.ifft(np.fft.fft(x) * h)
    return np.real(analytic * np.exp(2j * np.pi * hz * np.arange(n) / SR))


@pytest.mark.parametrize("hz", [-60, 60])
def test_receiver_frequency_offset_tolerated(hz):
    rng = np.random.default_rng(9)
    _, pcm = _clean("martin1")
    audio = np.concatenate([_noise(0.5, rng, 300), _shift(pcm, hz), _noise(1.0, rng, 300)])
    _assert_complete(_run(_awgn(audio, 20, rng)), "martin1", 12)


@pytest.mark.parametrize("gap_s", [0.0, 1.0, 2.0])
def test_new_picture_right_after_a_lost_one(gap_s):
    # Signal dies mid-picture and a new picture starts before the old one is
    # declared lost (~3 s): the new one must still be found.
    rng = np.random.default_rng(10)
    _, a = _clean("martin1")
    _, b = _clean("robot36")
    vis = int(0.91 * SR)
    cut = vis + int(0.3 * (len(a) - vis))
    audio = np.concatenate(
        [_noise(0.5, rng, 300), a[:cut], _noise(gap_s, rng, 300), b, _noise(1.0, rng, 300)]
    )
    events = _run(_awgn(audio, 20, rng))
    summary = [
        (type(e).__name__, e.mode.key if isinstance(e, Start) else None)
        for e in events
        if not isinstance(e, Row)
    ]
    assert summary == [("Start", "martin1"), ("End", None), ("Start", "robot36"), ("End", None)]
    ends = [e for e in events if isinstance(e, End)]
    assert ends[0].complete is False and abs(ends[0].rows - 0.3 * 256) <= 5
    assert ends[1] == End(complete=True, rows=240)


@pytest.mark.parametrize("key", ["martin1", "scottie1"])
@pytest.mark.parametrize("drop", [32, 64])  # 4 ms, 8 ms
def test_relock_after_a_timing_jump_keeps_decoding(key, drop):
    # A sound-card glitch drops audio mid-picture: syncs jump, the decoder must
    # relock (not lose the picture) and keep the rest of the picture clean.
    rng = np.random.default_rng(11)
    m = MODES[key]
    pic, pcm = _clean(key)
    vis = int(0.91 * SR)
    line = m.line_ms * SR / 1000
    jump = vis + int(100.5 * line)
    sig = np.concatenate([pcm[:jump], pcm[jump + drop :]])
    audio = np.concatenate([_noise(0.5, rng, 300), _resample(sig, 1.001), _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    assert events[-1] == End(complete=True, rows=256)
    _, got = _rows(events, m)
    err = np.abs(got.astype(int) - pic.astype(int)).mean(axis=(1, 2))
    # Row 100 holds the jump itself (its audio is broken). The rows after it
    # were decoded while the relock was still unconfirmed; they are rendered
    # again at the corrected timing, so they must be clean too.
    assert err[95:100].max() < 12
    assert err[101:110].max() < 12
    assert err[110:].mean() < 12


@pytest.mark.parametrize("shift", [-4, 0, 4])
def test_same_mode_picture_aligned_with_a_lost_one(shift):
    # The second picture's syncs land exactly where the lost one's would be:
    # its VIS must still end the old picture instead of being glued into it.
    rng = np.random.default_rng(12)
    m = MODES["martin1"]
    _, pcm = _clean("martin1")
    line = m.line_ms * SR / 1000
    # The first picture is cut so that the second one's line 0 starts exactly
    # where the first one's line 76 would (VIS blocks have the same length).
    cut = round(76 * line) + shift
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[:cut], pcm, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    kinds = [(type(e).__name__) for e in events if not isinstance(e, Row)]
    assert kinds == ["Start", "End", "Start", "End"]
    ends = [e for e in events if isinstance(e, End)]
    assert ends[0].complete is False and ends[0].rows <= 76 - 2
    assert ends[1] == End(complete=True, rows=256)


@pytest.mark.parametrize("key", ["scottie1", "robot36"])
@pytest.mark.parametrize("shift", [-6, 0, 6])
def test_new_vis_break_on_the_old_sync_grid_is_not_a_sync(key, shift):
    # The new picture's 10 ms break (1200 Hz) lands where the lost picture's
    # line-60 sync (9 ms) is expected: it must not confirm leader-gray rows.
    rng = np.random.default_rng(13)
    m = MODES[key]
    pic, pcm = _clean(key)
    vis = 0.91 * SR
    line = m.line_ms * SR / 1000
    sync_at = vis + m.start_ms * SR / 1000 + 60 * line + sync_offset_ms(m) * SR / 1000
    cut = round(sync_at - 0.300 * SR) + shift  # new leader 1 (300 ms), then the break
    audio = np.concatenate([_noise(0.5, rng, 300), pcm[:cut], pcm, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    kinds = [(type(e).__name__) for e in events if not isinstance(e, Row)]
    assert kinds == ["Start", "End", "Start", "End"]
    first = []
    for e in events:
        if isinstance(e, Row):
            first.append(e)
        if isinstance(e, End):
            break
    assert first, "lost picture yielded no rows"
    got = np.frombuffer(b"".join(r.rgb for r in first), np.uint8).reshape(len(first), m.width, 3)
    idx = [r.index for r in first]
    err = np.abs(got.astype(int) - pic[idx].astype(int)).mean(axis=(1, 2))
    assert err.max() < 25, f"rows {np.array(idx)[err >= 25]} are not picture content"
    assert [e for e in events if isinstance(e, End)][1] == End(complete=True, rows=m.height)


@pytest.fixture(autouse=True)
def _strict_decoder(monkeypatch):
    # In tests an internal invariant failure must fail loudly, not be survived.
    monkeypatch.setattr(decoder_module, "STRICT", True)


def test_internal_error_ends_picture_and_decoding_continues(monkeypatch, caplog):
    monkeypatch.setattr(decoder_module, "STRICT", False)
    _, a = _clean("robot36")
    _, b = _clean("martin2")
    dec = StreamDecoder(SR)
    real = StreamDecoder._levels
    calls = {"n": 0}

    def flaky(self, *args):
        calls["n"] += 1
        if calls["n"] == 50:  # once, mid-picture
            raise decoder_module._BufferError("boom")
        return real(self, *args)

    monkeypatch.setattr(StreamDecoder, "_levels", flaky)
    audio = _to_i16(np.concatenate([a, b, np.zeros(SR)]))
    events = []
    for i in range(0, len(audio), CHUNK):
        events += dec.feed(audio[i : i + CHUNK])
    events += dec.flush()
    kinds = [type(e).__name__ for e in events if not isinstance(e, Row)]
    assert kinds == ["Start", "End", "Start", "End"]
    ends = [e for e in events if isinstance(e, End)]
    assert ends[0].complete is False
    assert ends[1] == End(complete=True, rows=256)
    assert "invariant failed" in caplog.text


@pytest.mark.parametrize("key", ["martin1", "scottie1", "robot36", "pd180"])
@pytest.mark.parametrize("factor", [0.999, 1.001])
def test_back_to_back_with_sample_rate_offset(key, factor):
    # No gap, slightly fast/slow sound card: the last line of the first picture
    # must still be decoded before the second picture's leader ends it.
    rng = np.random.default_rng(14)
    m = MODES[key]
    _, pcm = _clean(key)
    sig = _resample(np.concatenate([pcm, pcm]), factor)
    audio = np.concatenate([_noise(0.5, rng, 300), sig, _noise(1.0, rng, 300)])
    events = _run(_awgn(audio, 20, rng))
    assert [e for e in events if isinstance(e, End)] == [End(complete=True, rows=m.height)] * 2


def test_internal_error_while_draining_before_a_new_vis_keeps_the_new_picture(monkeypatch):
    monkeypatch.setattr(decoder_module, "STRICT", False)
    _, a = _clean("robot36")
    _, b = _clean("martin2")
    real = StreamDecoder._decode_line

    def flaky(self, events):
        if self._barrier is not None:  # only in the drain before a new VIS
            raise decoder_module._BufferError("boom")
        return real(self, events)

    monkeypatch.setattr(StreamDecoder, "_decode_line", flaky)
    events = _run(np.concatenate([a, b, np.zeros(SR)]))
    summary = [
        (type(e).__name__, e.mode.key if isinstance(e, Start) else None)
        for e in events
        if not isinstance(e, Row)
    ]
    assert summary == [("Start", "robot36"), ("End", None), ("Start", "martin2"), ("End", None)]
    assert events[-1] == End(complete=True, rows=256)
