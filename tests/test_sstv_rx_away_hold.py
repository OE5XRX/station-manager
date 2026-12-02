"""SSTV RX survives the holder's browser going away (SSTV RX robustness plan, Part A).

A lapsed reconnect grace does not release the lock while an SSTV receive session of the
holder runs and no transmission is on the air (``lock.register_away_hold`` +
``apps.sstv.control.away_hold``). A transmission keeps today's behaviour: released after
the grace, the release hook unkeys. Async scenarios run via asyncio.run()."""

import asyncio
from datetime import timedelta

import pytest
from channels.db import database_sync_to_async
from django.utils import timezone

from apps.accounts.models import User
from apps.control import lock, lock_hooks
from apps.control.models import ControlLock
from apps.sstv import control as sstv_control
from apps.sstv.models import ActiveSstvRx, SstvImage, SstvTransmission
from tests.test_sstv_rx_server import (
    _browser,
    connect,
    drain,
    image_frame,
    is_ack,
    is_decoder,
    is_state,
    setup_station,
    started,
    until,
)
from tests.test_sstv_tx_server import _draft

pytestmark = pytest.mark.django_db(transaction=True)
State = ActiveSstvRx.State
TxState = SstvTransmission.State


def _lock_row(station):
    return ControlLock.objects.get(station=station, scope="station")


def _held_away(station, user, lapsed_s=5):
    """``user`` holds the lock, their browser left and the reconnect grace lapsed."""
    assert lock.acquire(station, user)
    assert lock.holder_disconnected(station, user, grace_seconds=0) is True
    then = timezone.now() - timedelta(seconds=lapsed_s)
    ControlLock.objects.filter(station=station).update(pending_release_at=then)
    return then


def _rx(station, user, state=State.RUNNING, age_s=0):
    row = ActiveSstvRx.objects.create(station=station, slot=1, user=user, state=state)
    if age_s:
        then = timezone.now() - timedelta(seconds=age_s)
        ActiveSstvRx.objects.filter(pk=row.pk).update(started_at=then)
    return row


def _sending(station, user):
    draft = _draft(station, user)
    SstvTransmission.objects.filter(pk=draft.pk).update(state=TxState.SENDING)
    return draft


def _sweep(station):
    return lock.sweep_lock(station, timezone.now(), idle_seconds=300)


# -- lock.holder_disconnected / holder_reconnected return values -------------------


def test_holder_disconnected_reports_whether_the_grace_was_armed():
    station, user = setup_station("ah-ret")
    other = User.objects.create(username="ah-ret-o", membership_level="member")
    assert lock.holder_disconnected(station, user, grace_seconds=12) is False  # free
    lock.acquire(station, user)
    assert lock.holder_disconnected(station, other, grace_seconds=12) is False
    assert lock.holder_disconnected(station, user, grace_seconds=12) is True


def test_holder_reconnected_reports_whether_it_cleared_a_pending_release():
    station, user = setup_station("ah-rec")
    lock.acquire(station, user)
    assert lock.holder_reconnected(station, user) is False  # nothing pending
    lock.holder_disconnected(station, user, grace_seconds=12)
    assert lock.holder_reconnected(station, user) is True
    assert _lock_row(station).pending_release_at is None


# -- sweep ------------------------------------------------------------------------


def test_running_rx_holds_the_lock_after_the_grace():
    station, user = setup_station("ah-run")
    pending = _held_away(station, user)
    ControlLock.objects.filter(station=station).update(
        last_activity=timezone.now() - timedelta(seconds=900)
    )
    _rx(station, user)
    assert _sweep(station) is False
    row = _lock_row(station)
    assert row.holder_id == user.pk and row.pending_release_at == pending
    assert (timezone.now() - row.last_activity).total_seconds() < 5
    assert ActiveSstvRx.objects.get(station=station).state == State.RUNNING


@pytest.mark.parametrize("state", [State.PAUSED, State.STARTING])
def test_paused_and_fresh_starting_rx_hold_too(state):
    station, user = setup_station(f"ah-{state}")
    _held_away(station, user)
    _rx(station, user, state=state)
    assert _sweep(station) is False


def test_without_rx_the_lapsed_grace_releases():
    station, user = setup_station("ah-none")
    _held_away(station, user)
    assert _sweep(station) is True
    assert _lock_row(station).holder_id is None


def test_grace_not_lapsed_is_unaffected():
    station, user = setup_station("ah-early")
    lock.acquire(station, user)
    lock.holder_disconnected(station, user, grace_seconds=60)
    _rx(station, user)
    assert _sweep(station) is False
    assert _lock_row(station).holder_id == user.pk


def test_idle_window_running_out_inside_the_grace_does_not_kill_rx():
    # Review #241 r1: last_activity 301 s old + grace armed but not lapsed — the idle
    # path must consult the hold as well, or RX ends before the grace even lapses.
    station, user = setup_station("ah-idle-grace")
    lock.acquire(station, user)
    lock.holder_disconnected(station, user, grace_seconds=60)
    ControlLock.objects.filter(station=station).update(
        last_activity=timezone.now() - timedelta(seconds=301)
    )
    _rx(station, user)
    assert _sweep(station) is False
    row = _lock_row(station)
    assert row.holder_id == user.pk and row.pending_release_at is not None
    assert ActiveSstvRx.objects.get(station=station).state == State.RUNNING


def test_idle_inside_the_grace_without_rx_still_releases():
    station, user = setup_station("ah-idle-norx")
    lock.acquire(station, user)
    lock.holder_disconnected(station, user, grace_seconds=60)
    ControlLock.objects.filter(station=station).update(
        last_activity=timezone.now() - timedelta(seconds=301)
    )
    assert _sweep(station) is True


def test_away_hold_refresh_is_throttled():
    station, user = setup_station("ah-throttle")
    _held_away(station, user)
    recent = timezone.now() - timedelta(seconds=10)
    ControlLock.objects.filter(station=station).update(last_activity=recent)
    _rx(station, user)
    assert _sweep(station) is False
    assert _lock_row(station).last_activity == recent  # no write within the minute


def test_holder_deactivated_or_demoted_while_away_gets_no_hold():
    # Review #241 r2: a holder who lost access while away must not keep the station.
    station, user = setup_station("ah-demote")
    _held_away(station, user)
    _rx(station, user)
    User.objects.filter(pk=user.pk).update(is_active=False)
    assert _sweep(station) is True

    station2, user2 = setup_station("ah-demote2")
    _held_away(station2, user2)
    _rx(station2, user2)
    User.objects.filter(pk=user2.pk).update(membership_level=User.MembershipLevel.APPLICANT)
    assert _sweep(station2) is True


def test_rx_of_another_user_does_not_hold():
    station, user = setup_station("ah-other")
    other = User.objects.create(username="ah-other-o", membership_level="member")
    _held_away(station, user)
    _rx(station, other)
    assert _sweep(station) is True


def test_stale_starting_rx_does_not_hold():
    station, user = setup_station("ah-stalestart")
    _held_away(station, user)
    _rx(station, user, state=State.STARTING, age_s=sstv_control.START_GRACE_S + 1)
    assert _sweep(station) is True


def test_rx_beyond_its_max_runtime_does_not_hold():
    station, user = setup_station("ah-old")
    _held_away(station, user)
    _rx(station, user, age_s=sstv_control.RX_MAX_S + 1)
    assert _sweep(station) is True


def test_stopping_rx_does_not_hold():
    station, user = setup_station("ah-stopping")
    _held_away(station, user)
    _rx(station, user, state=State.STOPPING)
    assert _sweep(station) is True


def test_transmission_on_the_air_releases_and_the_hook_aborts_it():
    station, user = setup_station("ah-tx")
    _held_away(station, user)
    _rx(station, user, state=State.PAUSED)
    tx = _sending(station, user)
    assert sstv_control.away_hold(station, user.pk) is None
    assert _sweep(station) is True
    asyncio.run(lock_hooks.on_lock_released(station, "expired"))
    assert SstvTransmission.objects.get(pk=tx.pk).state == TxState.ABORTED
    assert not ActiveSstvRx.objects.filter(state__in=sstv_control._LIVE_STATES).exists()


def test_rx_ending_while_away_frees_on_the_next_sweep():
    station, user = setup_station("ah-end")
    _held_away(station, user)
    row = _rx(station, user)
    assert _sweep(station) is False
    row.delete()  # the agent's max-runtime stop / an error ended the session
    assert _sweep(station) is True
    released = _lock_row(station)
    assert released.holder_id is None and released.released_at is not None


def test_tx_starting_while_away_ends_the_hold():
    station, user = setup_station("ah-txlater")
    _held_away(station, user)
    _rx(station, user)
    assert _sweep(station) is False
    _sending(station, user)
    assert _sweep(station) is True


def test_preempt_while_held_away_stops_rx():
    station, user = setup_station("ah-pre")
    admin = User.objects.create(username="ah-pre-admin", membership_level="staff")
    _held_away(station, user)
    _rx(station, user)
    assert _sweep(station) is False
    assert lock.preempt(station, admin) is True
    asyncio.run(
        lock_hooks.on_lock_acquired(station, admin, "preempted", previous_holder_lost=True)
    )
    row = _lock_row(station)
    assert row.holder_id == admin.pk and row.pending_release_at is None
    assert ActiveSstvRx.objects.get(station=station).state == State.STOPPING


def test_away_hold_registered_and_reports_the_reason():
    station, user = setup_station("ah-reg")
    assert sstv_control.away_hold in lock._away_holds
    assert sstv_control.away_hold(station, user.pk) is None
    _rx(station, user)
    assert sstv_control.away_hold(station, user.pk) == "sstv_rx"
    assert lock._away_hold(station, user.pk) == "sstv_rx"


def test_a_failing_away_hold_check_does_not_hold(monkeypatch):
    station, user = setup_station("ah-fail")

    def broken(station, holder_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(lock, "_away_holds", [broken])
    _held_away(station, user)
    assert _sweep(station) is True


# -- lock frame ---------------------------------------------------------------------


def test_lock_status_fields():
    station, user = setup_station("ah-status")
    free = lock.status_with_drain(station)
    assert free["holder_offline"] is False and free["away_hold"] is None
    assert {"state", "holder_id", "holder_username", "since", "drain"} <= set(free)
    lock.acquire(station, user)
    held = lock.status_with_drain(station)
    assert held["holder_offline"] is False and held["away_hold"] is None
    _rx(station, user)
    assert lock.status_with_drain(station)["away_hold"] is None  # holder online
    lock.holder_disconnected(station, user, grace_seconds=12)
    away = lock.status_with_drain(station)
    assert away["holder_offline"] is True and away["away_hold"] == "sstv_rx"
    bare = lock.lock_status(_lock_row(station))
    assert bare["holder_offline"] is True and bare["away_hold"] is None


def test_lock_status_offline_without_hold():
    station, user = setup_station("ah-status2")
    lock.acquire(station, user)
    lock.holder_disconnected(station, user, grace_seconds=12)
    status = lock.status_with_drain(station)
    assert status["holder_offline"] is True and status["away_hold"] is None


# -- end to end over the consumers -------------------------------------------------


@pytest.fixture
def fast_sweep(monkeypatch):
    from apps.control import constants

    monkeypatch.setattr(constants, "LOCK_SWEEP_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(constants, "RECONNECT_GRACE_SECONDS", 0)


def _viewer(station, name):
    viewer = User.objects.create(username=name, membership_level="member")
    return _browser(viewer, station.id)


def _is_lock(**fields):
    return lambda m: m.get("type") == "lock" and all(m.get(k) == v for k, v in fields.items())


def test_rx_survives_the_holder_browser_going_away(control_agent_auth, fast_sweep):
    station, user = setup_station("ah-e2e")
    viewer = _viewer(station, "ah-e2e-v")

    async def go():
        agent, browser = await connect(station, user)
        assert (await viewer.connect())[0] is True
        await started(agent, browser)
        await drain(viewer)
        await browser.disconnect()
        offline = await until(viewer, _is_lock(state="held", holder_offline=True))
        assert offline["away_hold"] == "sstv_rx" and offline["you_hold"] is False
        await asyncio.sleep(0.5)  # ~10 sweeps past the (zero) grace
        frames = await drain(agent)
        assert not any(is_decoder("decoder_stop")(m) for m in frames)
        assert not any(_is_lock(state="free")(m) for m in await drain(viewer))
        # A picture finishing while the holder is away is stored for the holder.
        await agent.send_json_to(image_frame())
        await until(agent, is_ack(1))
        # The session ends (max runtime) -> the next sweep frees the lock.
        await agent.send_json_to(
            {"type": "decoder_state", "decoder": "sstv", "slot": 1, "state": "stopped"}
        )
        await until(viewer, _is_lock(state="free", holder_offline=False), tries=200)
        await viewer.disconnect()
        await agent.disconnect()

    asyncio.run(go())
    image = SstvImage.objects.get(station=station)
    assert image.user_id == user.pk and image.direction == "rx"
    released = _lock_row(station)
    assert released.holder_id is None and released.released_at is not None
    assert not ActiveSstvRx.objects.filter(state__in=sstv_control._LIVE_STATES).exists()


def test_holder_reconnect_clears_offline_and_keeps_rx(control_agent_auth, monkeypatch):
    from apps.control import constants

    monkeypatch.setattr(constants, "RECONNECT_GRACE_SECONDS", 60)
    station, user = setup_station("ah-back")
    viewer = _viewer(station, "ah-back-v")

    async def go():
        agent, browser = await connect(station, user)
        assert (await viewer.connect())[0] is True
        await started(agent, browser)
        await browser.disconnect()
        await until(viewer, _is_lock(holder_offline=True))
        again = _browser(user, station.id)
        assert (await again.connect())[0] is True
        back = await until(viewer, _is_lock(state="held", holder_offline=False))
        assert back["away_hold"] is None and back["holder_id"] == user.pk
        assert not any(is_decoder("decoder_stop")(m) for m in await drain(agent))
        row = await database_sync_to_async(ActiveSstvRx.objects.get)(station=station)
        assert row.state == State.RUNNING
        await again.disconnect()
        await viewer.disconnect()
        await agent.disconnect()

    asyncio.run(go())


def test_tx_holder_gone_still_releases_and_aborts(control_agent_auth, fast_sweep):
    station, user = setup_station("ah-e2e-tx")

    async def go():
        agent, browser = await connect(station, user)
        await started(agent, browser)
        tx = await database_sync_to_async(_sending)(station, user)
        await browser.disconnect()
        # Release hook: RX stop first, then the transmission abort (unkey).
        await until(agent, is_decoder("decoder_stop"), tries=200)
        await until(agent, lambda m: m.get("type") == "sstv_tx_stop", tries=200)
        await agent.disconnect()
        return tx

    tx = asyncio.run(go())
    assert _lock_row(station).holder_id is None
    assert SstvTransmission.objects.get(pk=tx.pk).state == TxState.ABORTED


def test_non_holder_disconnect_broadcasts_nothing(control_agent_auth):
    station, user = setup_station("ah-quiet")
    viewer_user = User.objects.create(username="ah-quiet-v", membership_level="member")

    async def go():
        agent, browser = await connect(station, user)
        viewer = _browser(viewer_user, station.id)
        assert (await viewer.connect())[0] is True
        await drain(browser)
        await viewer.disconnect()
        assert not any(m.get("type") == "lock" for m in await drain(browser))
        await browser.disconnect()
        await agent.disconnect()

    asyncio.run(go())


def test_state_helper_is_sstv_state():
    # Guards the helper import used above against silent renames.
    assert is_state("idle")({"type": "sstv_state", "state": "idle"})
