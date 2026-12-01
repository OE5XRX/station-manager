"""Station-side SSTV TX session (SSTV spec §5.4, plan Task 6).

Real broker + pty fake firmware; fake HTTP download, fake player process. Every unkey path
asserts the PTT ends low and the session reports aborted/error.
"""

import array
import asyncio
import hashlib
import time

import pytest

from station_agent import sstv_tx
from station_agent.broker import Broker
from station_agent.slot_control import SlotControl
from tests.fake_fw import FakeFirmware

FM_CAPS = [
    {
        "name": "frequency",
        "kind": "setting",
        "type": "float",
        "ranges": [{"name": "vhf", "min": 134.0, "max": 174.0}],
    },
    {"name": "ptt", "kind": "action", "type": "bool"},
]
FM = {"schema": 1, "module": "fm", "identity": {"type": "fm_transceiver"}, "capabilities": FM_CAPS}
SERVER = "https://sm.example"
AUDIO = bytes(range(256)) * 64  # 16 KiB "PCM"
SHA = hashlib.sha256(AUDIO).hexdigest()
PATH = "/api/v1/stations/sstv/tx/t1/audio/"


class Collector:
    def __init__(self):
        self.sent = []

    async def __call__(self, msg):
        self.sent.append(msg)

    def states(self, tx_id="t1"):
        return [
            (m["state"], m["detail"])
            for m in self.sent
            if m["type"] == "sstv_tx_state" and m["tx_id"] == tx_id
        ]

    def result(self, rid):
        return next(m for m in self.sent if m["type"] == "result" and m["request_id"] == rid)


class FakeResponse:
    def __init__(self, body, status=200, headers=None, chunk=4096):
        self._body, self.status_code, self._chunk = body, status, chunk
        self.headers = headers if headers is not None else {"Content-Length": str(len(body))}
        self.closed = False

        self.raw = self  # requests' urllib3 response; the agent reads it with read1()
        self._pos = 0
        self.trickle_s = None  # set: one byte per read1, after this delay (a stalling server)

    def read1(self, amt):
        if self.trickle_s is not None:
            time.sleep(self.trickle_s)
            amt = 1
        out = self._body[self._pos : self._pos + min(amt, self._chunk)]
        self._pos += len(out)
        return out

    def close(self):
        self.closed = True


class FakeHttp:
    def __init__(self, body=AUDIO, **kw):
        self.body, self.kw, self.paths, self.responses = body, kw, [], []
        self.headers = []
        self.block = None  # threading.Event: the GET blocks until it is set

    def get(self, path, headers, timeout):
        assert timeout <= 30
        self.paths.append(path)
        self.headers.append(headers)
        if self.block is not None:
            self.block.wait(5)
        resp = FakeResponse(self.body, **self.kw)
        resp.trickle_s = getattr(self, "trickle_s", None)
        self.responses.append(resp)
        return resp


class FakeProc:
    def __init__(self, mode, run_s):
        self.mode, self.run_s = mode, run_s
        self.returncode = None
        self.killed = False
        self._done = asyncio.Event()
        if mode != "hang":
            asyncio.get_running_loop().call_later(run_s, self._exit, 0 if mode == "ok" else 1)

    def _exit(self, rc):
        if self.returncode is None:
            self.returncode = rc
            self._done.set()

    async def wait(self):
        await self._done.wait()
        return self.returncode

    def kill(self):
        self.killed = True
        self._exit(-9)


class FakePlayer:
    def __init__(self, mode="ok", run_s=0.1):
        self.mode, self.run_s = mode, run_s
        self.argvs, self.procs, self.played = [], [], []

    async def spawn(self, argv):
        self.argvs.append(argv)
        with open(argv[-1], "rb") as f:
            self.played.append(f.read())
        proc = FakeProc(self.mode, self.run_s)
        self.procs.append(proc)
        return proc


@pytest.fixture
def fw():
    f = FakeFirmware({"fm": FM})
    f.start()
    yield f
    f.stop()


def _manager(tmp_path, http=None, player=None, **kw):
    kw.setdefault("hard_stop_margin_s", 5.0)
    kw.setdefault("progress_interval_s", 0.05)
    kw.setdefault("tx_lead_s", 0.0)  # the TX-lead tests set their own
    return sstv_tx.SstvTxManager(
        http_get=(http or FakeHttp()).get,
        server_url=SERVER,
        ceiling_dbfs=lambda: -6.0,
        tx_node=lambda slot: f"alsa_output.slot{slot}",
        runtime_dir=str(tmp_path / "rt"),
        spawn=(player or FakePlayer()).spawn,
        **kw,
    )


def _broker(fw, mgr, dead_man_timeout=1.5):
    col = Collector()
    b = Broker(
        col,
        transport_factory=lambda p: SlotControl(p, timeout=2.0),
        dead_man_timeout=dead_man_timeout,
        now=lambda: 1.0,
        sstv_tx=mgr,
    )
    b.set_inventory(
        [
            {
                "slot": 1,
                "control": fw.control_path,
                "modules": [{"id": "fm", "identity": FM["identity"], "capabilities": FM_CAPS}],
            }
        ]
    )
    return b, col


def _start(rid="r1", tx_id="t1", **over):
    msg = {
        "v": 1,
        "type": "sstv_tx_start",
        "request_id": rid,
        "tx_id": tx_id,
        "slot": 1,
        "module": "fm",
        "url": SERVER + PATH,
        "sha256": SHA,
        "size": len(AUDIO),
        "duration_s": 0.1,
    }
    msg.update(over)
    return msg


def _ptt(fw, value):
    return sum(1 for line in fw.received if line == f"module fm do ptt {value}".encode())


async def _until_keyed(col, tx_id="t1", timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while ("keyed", None) not in col.states(tx_id):
        assert loop.time() < end, f"never keyed: {col.states(tx_id)}"
        await asyncio.sleep(0.01)


def _assert_low(fw):
    assert fw.state["fm"].get("ptt") == "false"
    assert _ptt(fw, "false") >= 1


def test_happy_path(fw, tmp_path):
    http, player = FakeHttp(), FakePlayer("ok", 0.1)
    mgr = _manager(tmp_path, http, player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.result("r1")["ok"] is True
    states = [s for s, _ in col.states()]
    assert states[0] == "downloading" and states[-1] == "done" and "keyed" in states
    assert states.index("keyed") < len(states) - 1
    assert _ptt(fw, "true") == 1 and _ptt(fw, "false") == 1
    assert fw.state["fm"]["ptt"] == "false"
    assert http.paths == [PATH]
    assert http.headers == [{"Accept-Encoding": "identity"}]
    assert http.responses[0].closed
    argv = player.argvs[0]
    assert argv[argv.index("--target") + 1] == "alsa_output.slot1"
    assert argv[-1].startswith(str(tmp_path / "rt") + "/")
    # The ceiling is applied to the samples before keying, never by the player.
    want = array.array("h", AUDIO)
    gain = sstv_tx.tx_gain(-6.0)
    assert array.array("h", player.played[0]).tolist() == [round(v * gain) for v in want]
    assert list((tmp_path / "rt").iterdir()) == []  # temp file deleted
    done = [m for m in col.sent if m["type"] == "sstv_tx_state"][-1]
    assert done["progress"] == 1.0
    assert not b.slot_busy(1)


def test_checksum_mismatch_never_keys(fw, tmp_path):
    mgr = _manager(tmp_path, FakeHttp(body=b"x" * len(AUDIO)))
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "checksum_mismatch")
    assert _ptt(fw, "true") == 0
    assert list((tmp_path / "rt").iterdir()) == []


@pytest.mark.parametrize(
    "body,headers,detail",
    [
        (AUDIO + b"extra", {}, "size_mismatch"),  # more bytes than declared
        (AUDIO[:-2], {}, "size_mismatch"),  # fewer bytes than declared
        (AUDIO, {"Content-Length": str(len(AUDIO) + 1)}, "size_mismatch"),
    ],
)
def test_oversize_never_keys(fw, tmp_path, body, headers, detail):
    mgr = _manager(tmp_path, FakeHttp(body=body, headers=headers))
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", detail)
    assert _ptt(fw, "true") == 0


def test_oversize_frame_refused(fw, tmp_path):
    http = FakeHttp()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(size=sstv_tx.MAX_AUDIO_BYTES + 1))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.result("r1")["error"]["code"] == "bad_request"
    assert http.paths == [] and _ptt(fw, "true") == 0


def test_download_http_error_never_keys(fw, tmp_path):
    mgr = _manager(tmp_path, FakeHttp(status=403))
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "http_403")
    assert _ptt(fw, "true") == 0


def test_hard_stop_at_duration_plus_5(fw, tmp_path):
    assert sstv_tx.HARD_STOP_MARGIN_S == 5.0
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player, hard_stop_margin_s=0.2)
    b, col = _broker(fw, mgr)

    async def scenario():
        loop = asyncio.get_running_loop()
        await b.handle(_start(duration_s=0.1))
        await _until_keyed(col)
        t0 = loop.time()
        await mgr.wait_idle()
        return loop.time() - t0

    elapsed = asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "hard_stop")
    assert 0.2 <= elapsed < 1.5
    assert player.procs[0].killed
    _assert_low(fw)


def test_default_hard_stop_deadline_is_duration_plus_5(tmp_path):
    mgr = _manager(tmp_path, hard_stop_margin_s=sstv_tx.HARD_STOP_MARGIN_S)
    assert mgr.hard_stop_after(114.0) == 119.0


def test_default_tx_lead_counts_into_the_hard_stop(tmp_path):
    assert sstv_tx.TX_LEAD_S == 2.5
    mgr = sstv_tx.SstvTxManager(
        http_get=FakeHttp().get,
        server_url=SERVER,
        ceiling_dbfs=lambda: -6.0,
        tx_node=lambda slot: "n",
        runtime_dir=str(tmp_path / "rt"),
    )
    assert mgr.tx_lead_s == sstv_tx.TX_LEAD_S
    assert mgr.hard_stop_after(114.0) == pytest.approx(121.5)


def _record_key_time(b):
    """Wrap the broker's key_session to note (loop time) when the PTT is confirmed up."""
    keyed_at = []
    key = b.key_session

    async def key_session(slot, module):
        err = await key(slot, module)
        keyed_at.append(asyncio.get_running_loop().time())
        return err

    b.key_session = key_session
    return keyed_at


class TimedPlayer(FakePlayer):
    async def spawn(self, argv):
        self.spawned_at = asyncio.get_running_loop().time()
        return await super().spawn(argv)


def test_player_starts_only_after_the_tx_lead(fw, tmp_path):
    # Carrier without audio first: SA818 TX ramp-up + the receiver's squelch would eat the
    # VIS leader otherwise (receivers then never detect the mode).
    player = TimedPlayer("ok", 0.1)
    mgr = _manager(tmp_path, player=player, tx_lead_s=0.3)
    b, col = _broker(fw, mgr)
    keyed_at = _record_key_time(b)

    async def scenario():
        await b.handle(_start(duration_s=0.1))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("done", None)
    assert player.spawned_at - keyed_at[0] >= 0.3
    _assert_low(fw)


def test_progress_counts_from_the_audio_start_not_the_key(fw, tmp_path):
    # Lead 0.5 s, then 0.2 s of a 1 s picture: ~20 %, not the ~70 % a key-based clock says.
    player = TimedPlayer("hang")
    mgr = _manager(tmp_path, player=player, tx_lead_s=0.5)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=1.0))
        while not player.argvs:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "stopped")
    final = [m for m in col.sent if m["type"] == "sstv_tx_state"][-1]
    assert 0.1 <= final["progress"] < 0.5
    _assert_low(fw)


@pytest.mark.parametrize("how", ["stop", "disconnect", "shutdown", "cancel"])
def test_abort_during_tx_lead_unkeys_without_playing(fw, tmp_path, how):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player, tx_lead_s=30.0)
    b, col = _broker(fw, mgr)

    async def scenario():
        loop = asyncio.get_running_loop()
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        assert fw.state["fm"]["ptt"] == "true"
        t0 = loop.time()
        if how == "stop":
            await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
            await mgr.wait_idle()
        elif how == "disconnect":
            await b.on_disconnect()
        elif how == "shutdown":
            await mgr.shutdown()
        else:
            mgr.active.task.cancel()
            await mgr.wait_idle()
        return loop.time() - t0

    elapsed = asyncio.run(scenario())
    assert elapsed < 2.0  # not after the 30 s lead
    assert player.argvs == []  # pw-play never started
    want = {
        "stop": ("aborted", "stopped"),
        "disconnect": ("aborted", "ws_disconnect"),
        "shutdown": ("aborted", "shutdown"),
        "cancel": ("aborted", "cancelled"),
    }[how]
    assert col.states()[-1] == want
    final = [m for m in col.sent if m["type"] == "sstv_tx_state"][-1]
    assert final["progress"] == 0.0
    assert list((tmp_path / "rt").iterdir()) == []
    _assert_low(fw)


def test_hard_stop_deadline_includes_the_tx_lead(fw, tmp_path):
    # Audio that plays its full duration after the lead must not be cut by the hard stop
    # (PD180/Scottie DX would lose their last lines otherwise).
    # Player ends ~0.9 s after the key: past the lead-less deadline (0.3 + 0.5), well
    # inside the real one (0.5 + 0.3 + 0.5).
    player = FakePlayer("ok", 0.4)  # duration 0.3 + a little player overhead
    mgr = _manager(tmp_path, player=player, tx_lead_s=0.5, hard_stop_margin_s=0.5)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=0.3))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("done", None)
    _assert_low(fw)


def test_hard_stop_with_tx_lead_fires_after_lead_plus_duration_plus_margin(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player, tx_lead_s=0.4, hard_stop_margin_s=0.2)
    b, col = _broker(fw, mgr)
    keyed_at = _record_key_time(b)

    async def scenario():
        loop = asyncio.get_running_loop()
        await b.handle(_start(duration_s=0.1))
        await mgr.wait_idle()
        return loop.time() - keyed_at[0]

    elapsed = asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "hard_stop")
    assert 0.7 <= elapsed < 2.0
    assert player.procs[0].killed
    _assert_low(fw)


def test_tx_stop_frame(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "other"})
        await asyncio.sleep(0.05)
        assert fw.state["fm"]["ptt"] == "true"  # a foreign tx_id stops nothing
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "stopped")
    assert player.procs[0].killed
    _assert_low(fw)
    final = [m for m in col.sent if m["type"] == "sstv_tx_state"][-1]
    assert 0.0 < final["progress"] < 1.0  # where it was stopped, not 0


def test_tx_stop_during_download_never_keys(fw, tmp_path):
    import threading

    http = FakeHttp()
    http.block = threading.Event()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await asyncio.sleep(0.05)
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()
        http.block.set()
        await asyncio.sleep(0.1)  # the download thread finishes late; still no key

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "stopped")
    assert _ptt(fw, "true") == 0
    assert list((tmp_path / "rt").iterdir()) == []


def test_tx_stop_while_scaling_never_keys(fw, tmp_path, monkeypatch, caplog):
    import gc
    import threading

    started, release = threading.Event(), threading.Event()
    real = sstv_tx.scale_pcm_file

    def slow_scale(path, gain):
        started.set()
        release.wait(5)
        real(path, gain)

    monkeypatch.setattr(sstv_tx, "scale_pcm_file", slow_scale)
    player = FakePlayer()
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        while not started.is_set():
            await asyncio.sleep(0.01)
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()
        release.set()
        await asyncio.sleep(0.1)  # the scaling thread finishes late; still no key

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "stopped")
    assert _ptt(fw, "true") == 0 and player.argvs == []
    assert list((tmp_path / "rt").iterdir()) == []
    # The late scale hits the already-unlinked file; that error is expected and must not
    # surface as asyncio's "exception was never retrieved" in the journal.
    gc.collect()
    assert "never retrieved" not in caplog.text


def test_scaling_failure_never_keys(fw, tmp_path, monkeypatch):
    def boom(path, gain):
        raise OSError("disk")

    monkeypatch.setattr(sstv_tx, "scale_pcm_file", boom)
    player = FakePlayer()
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "internal")
    assert _ptt(fw, "true") == 0 and player.argvs == []
    assert list((tmp_path / "rt").iterdir()) == []


def test_download_deadline_never_keys(fw, tmp_path):
    import threading

    http = FakeHttp()
    http.block = threading.Event()
    mgr = _manager(tmp_path, http, download_deadline_s=0.1)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()
        assert not b.slot_busy(1) and mgr.active is None
        http.block.set()
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "download_timeout")
    assert _ptt(fw, "true") == 0


def test_key_timeout_still_drives_ptt_low(fw, tmp_path):
    class LandedButTimedOut:
        # The key reaches the module, but its reply is lost: the broker sees a timeout.
        def __init__(self, path):
            self._sc = SlotControl(path, timeout=2.0)

        def execute(self, module, op, cap, token=None, trace=False):
            result = self._sc.execute(module, op, cap, token, trace)
            if (op, cap, token) == ("do", "ptt", "true"):
                return {"ok": False, "error": "timeout"}
            return result

    player = FakePlayer("ok")
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)
    b._transport_factory = LandedButTimedOut

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()
        assert not b.slot_busy(1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "timeout")
    assert player.argvs == []
    _assert_low(fw)


def test_control_client_shuts_the_manager_down(tmp_path):
    from station_agent.control_client import ControlClient
    from tests.test_control_client import _FakeConfig, _gen_key

    class Mgr:
        shut = False

        async def shutdown(self):
            Mgr.shut = True

    cfg = _FakeConfig("http://127.0.0.1:9", 1, _gen_key(tmp_path), str(tmp_path))
    client = ControlClient(cfg, sstv_tx=Mgr())

    async def no_loop():
        return None

    client._run_loop = no_loop
    asyncio.run(client._run_async())
    assert Mgr.shut


def test_ws_disconnect_aborts(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        await b.on_disconnect()
        # on_disconnect returns only once the transmitter is low.
        assert fw.state["fm"]["ptt"] == "false"
        assert not b.slot_busy(1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "ws_disconnect")
    assert player.procs[0].killed
    _assert_low(fw)


def test_player_crash(fw, tmp_path):
    player = FakePlayer("crash", 0.05)
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await mgr.wait_idle()

    asyncio.run(scenario())
    state, detail = col.states()[-1]
    assert state == "error" and detail.startswith("player_failed")
    _assert_low(fw)


def test_player_spawn_failure(fw, tmp_path):
    async def boom(argv):
        raise FileNotFoundError("pw-play")

    mgr = _manager(tmp_path)
    mgr._spawn = boom
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "player_failed")
    _assert_low(fw)


def test_agent_shutdown(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        await mgr.shutdown()
        assert fw.state["fm"]["ptt"] == "false"
        # After shutdown no new session starts.
        await b.handle(_start(rid="r2", tx_id="t2"))

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "shutdown")
    assert col.result("r2")["ok"] is False
    assert _ptt(fw, "true") == 1
    _assert_low(fw)


def test_no_dead_man_during_session(fw, tmp_path):
    player = FakePlayer("ok", 0.5)
    mgr = _manager(tmp_path, player=player)
    b, col = _broker(fw, mgr, dead_man_timeout=0.1)

    async def scenario():
        await b.handle(_start(duration_s=0.5))
        await _until_keyed(col)
        await asyncio.sleep(0.3)  # 3× the dead-man timeout without any keepalive
        assert fw.state["fm"]["ptt"] == "true"
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert not [m for m in col.sent if m.get("event") == "ptt_auto_unkey"]
    assert col.states()[-1][0] == "done"
    assert _ptt(fw, "true") == 1 and _ptt(fw, "false") == 1


def test_second_start_refused_sstv_busy(fw, tmp_path):
    mgr = _manager(tmp_path, player=FakePlayer("hang"))
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await b.handle(_start(rid="r2", tx_id="t2"))  # while t1 downloads
        await _until_keyed(col)
        await b.handle(_start(rid="r3", tx_id="t3"))  # while t1 is keyed
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.result("r1")["ok"] is True
    assert col.result("r2")["error"]["code"] == "sstv_busy"
    assert col.result("r3")["error"]["code"] == "sstv_busy"
    assert col.states("t2") == [] and col.states("t3") == []
    assert _ptt(fw, "true") == 1 and _ptt(fw, "false") == 1


def test_slot_reserved_during_download(fw, tmp_path):
    import threading

    http = FakeHttp()
    http.block = threading.Event()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await asyncio.sleep(0.05)
        assert b.slot_busy(1)  # module OTA and the scanner see the slot as busy
        await b.handle(
            {
                "v": 1,
                "type": "apply_preset",
                "request_id": "p1",
                "slot": 1,
                "module": "fm",
                "values": {"tx_frequency": 145.8},
            }
        )
        await b.handle(
            {
                "v": 1,
                "type": "command",
                "request_id": "s1",
                "slot": 1,
                "module": "fm",
                "capability": "frequency",
                "op": "set",
                "value": 145.8,
            }
        )
        http.block.set()
        await mgr.wait_idle()
        assert not b.slot_busy(1)

    asyncio.run(scenario())
    assert col.result("p1")["ok"] is False
    assert col.result("s1")["error"]["code"] == "sstv_busy"
    assert not any(b"frequency" in line for line in fw.received)
    assert col.states()[-1][0] == "done"


def test_refused_while_slot_paused_for_module_ota(fw, tmp_path):
    from station_agent import slot_pause

    http = FakeHttp()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)
    slot_pause.pause(1, None)
    try:
        asyncio.run(b.handle(_start()))
    finally:
        slot_pause.resume(1)
    assert col.result("r1")["error"]["code"] == "updating"
    assert http.paths == []


def _failing_transport(fail):
    class Transport:
        calls: list = []

        def __init__(self, path):
            self._sc = SlotControl(path, timeout=2.0)

        def execute(self, module, op, cap, token=None, trace=False):
            Transport.calls.append((op, cap, token))
            return fail(self._sc, module, op, cap, token, trace)

    return Transport


def test_unconfirmed_unkey_reported_as_error(fw, tmp_path):
    def fail(sc, module, op, cap, token, trace):
        if (op, cap, token) == ("do", "ptt", "false"):
            return {"ok": False, "error": "timeout"}  # the module never confirms the unkey
        return sc.execute(module, op, cap, token, trace)

    transport = _failing_transport(fail)
    mgr = _manager(tmp_path, player=FakePlayer("ok", 0.05))
    b, col = _broker(fw, mgr)
    b._transport_factory = transport

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "unkey_unconfirmed")
    assert transport.calls.count(("do", "ptt", "false")) == 2  # one retry


def test_key_raising_still_drives_ptt_low(fw, tmp_path):
    def fail(sc, module, op, cap, token, trace):
        result = sc.execute(module, op, cap, token, trace)
        if (op, cap, token) == ("do", "ptt", "true"):
            raise OSError("line dropped after the key went out")
        return result

    mgr = _manager(tmp_path)
    b, col = _broker(fw, mgr)
    b._transport_factory = _failing_transport(fail)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()
        assert not b.slot_busy(1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "key_failed")
    _assert_low(fw)


def test_cancelled_session_still_unkeys(fw, tmp_path):
    mgr = _manager(tmp_path, player=FakePlayer("hang"))
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        mgr.active.task.cancel()
        await mgr.wait_idle()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert col.states()[-1] == ("aborted", "cancelled")
    _assert_low(fw)


def test_stalled_send_never_delays_hard_stop(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player, hard_stop_margin_s=0.2)
    sent = []
    stall = asyncio.Event()  # never set

    async def send(msg):
        if msg["type"] == "sstv_tx_state" and msg["state"] == "keyed":
            await stall.wait()  # the WebSocket is wedged for every keyed/progress frame
        sent.append(msg)

    b = Broker(
        send,
        transport_factory=lambda p: SlotControl(p, timeout=2.0),
        now=lambda: 1.0,
        sstv_tx=mgr,
    )
    b.set_inventory(
        [
            {
                "slot": 1,
                "control": fw.control_path,
                "modules": [{"id": "fm", "identity": FM["identity"], "capabilities": FM_CAPS}],
            }
        ]
    )

    async def scenario():
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await b.handle(_start(duration_s=0.1))
        await mgr.wait_idle()
        return loop.time() - t0

    elapsed = asyncio.run(scenario())
    assert elapsed < 1.5
    final = [m for m in sent if m["type"] == "sstv_tx_state"][-1]
    assert (final["state"], final["detail"]) == ("aborted", "hard_stop")
    _assert_low(fw)


def test_refused_while_voice_ptt_keyed(fw, tmp_path):
    http = FakeHttp()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr, dead_man_timeout=5.0)

    async def scenario():
        await b.handle(
            {
                "v": 1,
                "type": "command",
                "request_id": "k1",
                "slot": 1,
                "module": "fm",
                "capability": "ptt",
                "op": "do",
                "value": True,
            }
        )
        await b.handle(_start())
        await b.on_disconnect()

    asyncio.run(scenario())
    assert col.result("r1")["error"]["code"] == "slot_busy"
    assert http.paths == []


def test_voice_ptt_and_settings_refused_during_session(fw, tmp_path):
    mgr = _manager(tmp_path, player=FakePlayer("hang"))
    b, col = _broker(fw, mgr)

    def cmd(rid, cap, op, value):
        return {
            "v": 1,
            "type": "command",
            "request_id": rid,
            "slot": 1,
            "module": "fm",
            "capability": cap,
            "op": op,
            "value": value,
        }

    async def scenario():
        await b.handle(_start(duration_s=30))
        await _until_keyed(col)
        await b.handle(cmd("k1", "ptt", "do", True))
        await b.handle(cmd("s1", "frequency", "set", 145.5))
        # The release of the refused tap is acked but neither unkeys nor ends the session.
        await b.handle(cmd("k2", "ptt", "do", False))
        await asyncio.sleep(0.05)
        assert fw.state["fm"]["ptt"] == "true"
        assert mgr.active is not None
        await b.handle({"v": 1, "type": "sstv_tx_stop", "tx_id": "t1"})
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.result("k1")["error"]["code"] == "sstv_busy"
    assert col.result("s1")["error"]["code"] == "sstv_busy"
    assert col.result("k2")["ok"] is True
    assert _ptt(fw, "true") == 1 and _ptt(fw, "false") == 1
    assert not any(b"set frequency" in line for line in fw.received)
    assert col.states()[-1] == ("aborted", "stopped")
    assert not [m for m in col.sent if m.get("event") == "ptt_auto_unkey"]
    _assert_low(fw)


def test_reconnect_never_rekeys(fw, tmp_path):
    player = FakePlayer("hang")
    mgr = _manager(tmp_path, player=player)
    b1, col1 = _broker(fw, mgr)

    async def scenario():
        await b1.handle(_start(duration_s=30))
        await _until_keyed(col1)
        await b1.on_disconnect()
        b2, col2 = _broker(fw, mgr)  # the next connection's broker, same process
        await b2.handle(_start(rid="r9"))  # the server replays the old start
        await mgr.wait_idle()
        return col2

    col2 = asyncio.run(scenario())
    assert col2.result("r9")["ok"] is False
    assert col2.result("r9")["error"]["code"] == "bad_request"
    assert col2.states() == []
    assert _ptt(fw, "true") == 1
    _assert_low(fw)


@pytest.mark.parametrize(
    "over",
    [
        {"tx_id": ""},
        {"tx_id": 5},
        {"slot": True},
        {"module": 3},
        {"sha256": "abc"},
        {"sha256": SHA.upper()},
        {"size": 0},
        {"size": True},
        {"duration_s": 0},
        {"duration_s": float("nan")},
        {"duration_s": 10_000},
        {"url": "https://evil.example" + PATH},
        {"url": "//evil.example" + PATH},
        {"url": SERVER + "@evil.example/x"},
        {"url": 7},
    ],
)
def test_malformed_start_refused(fw, tmp_path, over):
    http = FakeHttp()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(**over))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.result("r1")["error"]["code"] == "bad_request"
    assert http.paths == [] and _ptt(fw, "true") == 0


def test_relative_url_accepted(fw, tmp_path):
    http = FakeHttp()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(url=PATH))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert http.paths == [PATH]
    assert col.states()[-1][0] == "done"


def test_unknown_module_errors_without_keying(fw, tmp_path):
    mgr = _manager(tmp_path)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start(module="nope"))
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1][0] == "error"
    assert _ptt(fw, "true") == 0


def test_without_manager_unsupported(fw):
    col = Collector()
    b = Broker(col, transport_factory=lambda p: SlotControl(p, timeout=2.0))
    asyncio.run(b.handle(_start()))
    assert col.result("r1")["error"]["code"] == "unsupported"


def test_play_argv_gain():
    gain = sstv_tx.tx_gain(-6.0)
    assert gain == pytest.approx(10 ** (-6 / 20) / 0.9)
    assert gain == pytest.approx(0.5569, abs=1e-4)
    # The ceiling is re-clamped: a hostile value never gets louder than the max ceiling.
    assert sstv_tx.tx_gain(0.0) == pytest.approx(10 ** (-3 / 20) / 0.9)
    argv = sstv_tx.build_play_argv("/run/x/a.pcm", "alsa_output.slot1")
    # pw-play, not gst-launch: filesrc ! … ! pipewiresink gets clock-slaved and skips/jumps
    # (measured on .211); pw-play feeds the graph at the exact 8 kHz rate. The gain is in
    # the samples: pw-play only sets --volume once the stream is already running.
    assert argv == [
        "pw-play",
        "--target",
        "alsa_output.slot1",
        "--rate",
        "8000",
        "--channels",
        "1",
        "--format",
        "s16",
        "--volume",
        "1.0",
        # Never fall back to the default sink: the tones would key another slot's audio.
        "-P",
        "node.dont-reconnect=true",
        "-P",
        "node.dont-fallback=true",
        "--raw",
        "/run/x/a.pcm",
    ]


def _pcm(path, values):
    path.write_bytes(array.array("h", values).tobytes())


def test_scale_pcm_file(tmp_path):
    f = tmp_path / "a.pcm"
    _pcm(f, [3000, -3000, 32767, -32768, 0, 1, -1, 101])
    sstv_tx.scale_pcm_file(str(f), 0.5)
    assert array.array("h", f.read_bytes()).tolist() == [
        1500, -1500, 16384, -16384, 0, 0, 0, 50
    ]  # fmt: skip


def test_scale_pcm_file_clamps_and_spans_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(sstv_tx, "_SCALE_CHUNK", 3)
    f = tmp_path / "a.pcm"
    values = [20000, -20000, 7, 32767, -32768, 1000, -5]
    _pcm(f, values)
    sstv_tx.scale_pcm_file(str(f), 2.0)
    assert array.array("h", f.read_bytes()).tolist() == [
        32767, -32768, 14, 32767, -32768, 2000, -10
    ]  # fmt: skip
    assert f.stat().st_size == 2 * len(values)


# --- scanner, never-sent key, disconnect order ---------------------------------------


def _scan_rig(tmp_path, http):
    """Broker over two fake slots with scanner-capable modules (1: SSTV, 2: elsewhere)."""
    from tests.test_scanner import FM_CAPS as SCAN_CAPS

    fws = {n: FakeFirmware({"fm": {**FM, "capabilities": SCAN_CAPS}}) for n in (1, 2)}
    for f in fws.values():
        f.start()
    mgr = _manager(tmp_path, http, player=FakePlayer("ok", 0.05))
    col = Collector()
    b = Broker(
        col,
        transport_factory=lambda p: SlotControl(p, timeout=2.0),
        dead_man_timeout=5.0,
        scan_poll_s=0.01,
        sstv_tx=mgr,
    )
    b.set_inventory(
        [
            {
                "slot": n,
                "control": f.control_path,
                "modules": [{"id": "fm", "identity": FM["identity"], "capabilities": SCAN_CAPS}],
            }
            for n, f in fws.items()
        ]
    )
    return fws, mgr, b, col


def _scan(slot, scan_id="s1"):
    from tests.test_scanner import _entry, _scan_start

    entries = [
        _entry("a", slot=slot, rx=145.6, tx=145.0),
        _entry("b", slot=slot, rx=145.7, tx=145.1),
    ]
    return _scan_start(entries, listen_s=0.02, hang_s=0.02, scan_id=scan_id)


def _scan_states(col):
    return [m["state"] for m in col.sent if m["type"] == "scan_state"]


def _retunes(f):
    return sum(1 for line in f.received if b" set rx_frequency " in line)


@pytest.mark.parametrize("scan_first", [True, False])
def test_scan_on_sstv_slot_never_retunes_before_the_key(tmp_path, scan_first):
    import threading

    http = FakeHttp()
    http.block = threading.Event()
    fws, mgr, b, col = _scan_rig(tmp_path, http)

    async def scenario():
        if scan_first:
            await b.handle(_scan(1))
            await asyncio.sleep(0.1)  # the scan is cycling slot 1
        await b.handle(_start())  # download blocks
        if not scan_first:
            await b.handle(_scan(1))
        await asyncio.sleep(0.1)
        assert "held" in _scan_states(col)
        before = _retunes(fws[1])
        await asyncio.sleep(0.2)
        assert _retunes(fws[1]) == before  # parked: no retune between ack and key
        http.block.set()
        await mgr.wait_idle()
        await b.stop()

    try:
        asyncio.run(scenario())
    finally:
        for f in fws.values():
            f.stop()
    assert col.states()[-1][0] == "done"


def test_download_does_not_park_a_scan_on_another_slot(tmp_path):
    import threading

    http = FakeHttp()
    http.block = threading.Event()
    fws, mgr, b, col = _scan_rig(tmp_path, http)

    async def scenario():
        await b.handle(_start())  # SSTV on slot 1, download blocks
        await b.handle(_scan(2))
        loop = asyncio.get_running_loop()
        end = loop.time() + 3.0
        while _retunes(fws[2]) < 3:  # still cycling slot 2
            assert loop.time() < end, "the scan on slot 2 was parked"
            await asyncio.sleep(0.01)
        assert "held" not in _scan_states(col)
        http.block.set()
        await mgr.wait_idle()
        await b.stop()

    try:
        asyncio.run(scenario())
    finally:
        for f in fws.values():
            f.stop()


def test_scan_update_adding_the_sstv_slot_is_parked(tmp_path):
    import threading

    from tests.test_scanner import _entry

    http = FakeHttp()
    http.block = threading.Event()
    fws, mgr, b, col = _scan_rig(tmp_path, http)

    async def scenario():
        await b.handle(_start())  # SSTV on slot 1, download blocks
        await b.handle(_scan(2))
        await asyncio.sleep(0.1)
        # The running slot-2 scan now also gets slot-1 entries.
        entries = [
            _entry("a", slot=2, rx=145.6, tx=145.0),
            _entry("c", slot=1, rx=145.65, tx=145.05),
        ]
        await b.handle({"v": 1, "type": "scan_update", "scan_id": "s1", "entries": entries})
        await asyncio.sleep(0.3)
        assert "held" in _scan_states(col)
        assert _retunes(fws[1]) == 0  # never retuned the SSTV slot before the key
        http.block.set()
        await mgr.wait_idle()
        await b.stop()

    try:
        asyncio.run(scenario())
    finally:
        for f in fws.values():
            f.stop()
    assert col.states()[-1][0] == "done"


def test_key_refused_before_device_open_writes_nothing(fw, tmp_path):
    import threading

    from station_agent import slot_pause

    http = FakeHttp()
    http.block = threading.Event()
    mgr = _manager(tmp_path, http)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await asyncio.sleep(0.05)
        slot_pause.pause(1, None)  # module OTA takes the slot after the ack
        try:
            http.block.set()
            await mgr.wait_idle()
        finally:
            slot_pause.resume(1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "updating")
    assert _ptt(fw, "true") == 0 and _ptt(fw, "false") == 0  # never touched the flasher's line


def test_disconnect_unkeys_voice_before_waiting_for_sstv(tmp_path, monkeypatch):
    # A player that ignores the kill makes the SSTV teardown slow (bounded by _KILL_WAIT_S);
    # the voice PTT on another slot must still be unkeyed right away, not after it.
    monkeypatch.setattr(sstv_tx, "_KILL_WAIT_S", 2.0)
    player = FakePlayer("hang")
    fws, mgr, b, _ = _scan_rig(tmp_path, FakeHttp())
    mgr._spawn = player.spawn
    stamps = {}

    async def send(msg):
        now = asyncio.get_running_loop().time()
        if msg.get("event") == "ptt_auto_unkey":
            stamps["voice"] = now
        if msg["type"] == "sstv_tx_state":
            if msg["state"] == "keyed":
                stamps.setdefault("keyed", now)
            elif msg["state"] == "aborted":
                stamps["sstv"] = now

    b._send = send

    async def scenario():
        await b.handle(_start(duration_s=30))
        while "keyed" not in stamps:
            await asyncio.sleep(0.01)
        player.procs[0].kill = lambda: None  # stubborn: survives the kill
        await b.handle(
            {
                "v": 1,
                "type": "command",
                "request_id": "k2",
                "slot": 2,
                "module": "fm",
                "capability": "ptt",
                "op": "do",
                "value": True,
            }
        )
        t0 = asyncio.get_running_loop().time()
        await b.on_disconnect()
        return t0

    try:
        t0 = asyncio.run(scenario())
    finally:
        for f in fws.values():
            f.stop()
    assert stamps["voice"] < stamps["sstv"]
    assert stamps["voice"] - t0 < 1.0
    assert stamps["sstv"] - t0 >= 1.5  # on_disconnect still waited for the SSTV teardown
    assert fws[1].state["fm"]["ptt"] == "false" and fws[2].state["fm"]["ptt"] == "false"


def test_trickling_download_releases_its_thread(fw, tmp_path):
    http = FakeHttp()
    http.trickle_s = 0.02  # one byte every 20 ms: never a full chunk, never a read timeout
    mgr = _manager(tmp_path, http, download_deadline_s=0.2)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()
        await asyncio.sleep(0.2)  # the worker notices the deadline on its next byte

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "download_timeout")
    resp = http.responses[0]
    assert resp.closed  # the download thread itself gave up and closed the response
    assert _ptt(fw, "true") == 0


def test_raising_unkey_attempt_is_retried(fw, tmp_path):
    def fail(sc, module, op, cap, token, trace):
        if (op, cap, token) == ("do", "ptt", "false") and not fail.raised:
            fail.raised = True
            raise OSError("line hiccup")
        return sc.execute(module, op, cap, token, trace)

    fail.raised = False
    transport = _failing_transport(fail)
    mgr = _manager(tmp_path, player=FakePlayer("ok", 0.05))
    b, col = _broker(fw, mgr)
    b._transport_factory = transport

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1][0] == "done"
    assert transport.calls.count(("do", "ptt", "false")) == 2
    _assert_low(fw)


def test_download_thread_honours_its_own_deadline(tmp_path):
    """The worker-side deadline check (no cancel flag set) ends a trickling body itself."""
    http = FakeHttp()
    http.trickle_s = 0.0
    mgr = _manager(tmp_path, http)
    frame = mgr._validate(_start())
    session = sstv_tx.SstvTxSession(mgr, None, None, frame)
    session._download_deadline = time.monotonic() - 1  # already past
    fd, path = sstv_tx.tempfile.mkstemp(dir=tmp_path)
    assert session._download(fd) == "download_timeout"
    assert http.responses[0].closed


def test_download_falls_back_to_read_without_read1(tmp_path):
    class OldRaw:
        def __init__(self, body):
            self._body, self._pos = body, 0

        def read(self, amt):
            out = self._body[self._pos : self._pos + amt]
            self._pos += len(out)
            return out

    http = FakeHttp()
    real_get = http.get

    def get(path, headers, timeout):
        resp = real_get(path, headers, timeout)
        resp.raw = OldRaw(AUDIO)
        return resp

    mgr = _manager(tmp_path, http)
    mgr._http_get = get
    frame = mgr._validate(_start())
    session = sstv_tx.SstvTxSession(mgr, None, None, frame)
    session._download_deadline = time.monotonic() + 10
    fd, path = sstv_tx.tempfile.mkstemp(dir=tmp_path)
    assert session._download(fd) is None


def test_key_timeout_and_unconfirmed_unkey_reported(fw, tmp_path):
    def fail(sc, module, op, cap, token, trace):
        result = sc.execute(module, op, cap, token, trace)
        if op == "do" and cap == "ptt":
            return {"ok": False, "error": "timeout"}  # key lands, nothing ever confirms
        return result

    transport = _failing_transport(fail)
    mgr = _manager(tmp_path)
    b, col = _broker(fw, mgr)
    b._transport_factory = transport

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "unkey_unconfirmed")
    assert transport.calls.count(("do", "ptt", "false")) == 2


def test_unsafe_runtime_dir_never_keys(fw, tmp_path):
    rt = tmp_path / "rt"
    rt.mkdir()
    rt.chmod(0o777)
    mgr = _manager(tmp_path)
    b, col = _broker(fw, mgr)

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "runtime_dir_unsafe")
    assert _ptt(fw, "true") == 0


def test_stale_artefacts_removed_at_startup(tmp_path):
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "tx-old.pcm").write_bytes(b"x")
    (rt / "keep.txt").write_bytes(b"x")
    _manager(tmp_path)
    assert sorted(p.name for p in rt.iterdir()) == ["keep.txt"]


def test_raising_key_and_unconfirmed_unkey_reported(fw, tmp_path):
    def fail(sc, module, op, cap, token, trace):
        if (op, cap, token) == ("do", "ptt", "true"):
            sc.execute(module, op, cap, token, trace)
            raise OSError("line dropped after the key went out")
        if (op, cap, token) == ("do", "ptt", "false"):
            return {"ok": False, "error": "timeout"}
        return sc.execute(module, op, cap, token, trace)

    transport = _failing_transport(fail)
    mgr = _manager(tmp_path)
    b, col = _broker(fw, mgr)
    b._transport_factory = transport

    async def scenario():
        await b.handle(_start())
        await mgr.wait_idle()
        assert not b.slot_busy(1)

    asyncio.run(scenario())
    assert col.states()[-1] == ("error", "unkey_unconfirmed")
    assert transport.calls.count(("do", "ptt", "false")) == 2
