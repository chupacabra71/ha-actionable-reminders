"""Nothing prompts or announces until HA has finished starting and settled.

Pinned after the 2026-12-09 reboot: the A/C salt-rinse reminder fired 25 s into
startup, before presence and the Echo were back. unified_notifications called
everyone "away", logged it as missed, and its wait for an answer was a task the
bootstrap waited on - HA reported "started" only at the 300 s setup timeout, and
Zigbee2MQTT (started after Core) stayed down the whole time.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import date, datetime

from conftest import const, init_mod, make_runner

MONDAY = date(2026, 8, 17)
CoreState = sys.modules["homeassistant.core"].CoreState


def _due_runner():
    r = make_runner(schedule_type="daily")
    r._refresh_display = lambda: None
    r._is_due = lambda now: True
    fired = []

    async def handle(now):
        fired.append(now)

    async def noop(now):
        return None

    r._handle_due_reminder = handle
    r._tick_lock = asyncio.Lock()
    r._check_daily_reset = noop
    r._check_condition_resolved = noop
    r._maybe_send_lead_announcement = noop
    return r, fired


def test_tick_holds_while_starting(frozen_time):
    frozen_time.set(MONDAY)
    r, fired = _due_runner()
    r.hass.data[const.DOMAIN][const.DATA_STARTUP_SETTLED] = False

    asyncio.run(r._on_timer_tick(datetime(2026, 8, 17, 9, 30)))

    assert fired == []
    assert r.hass.services.calls == []


def test_tick_fires_once_settled(frozen_time):
    frozen_time.set(MONDAY)
    r, fired = _due_runner()
    r.hass.data[const.DOMAIN][const.DATA_STARTUP_SETTLED] = True

    asyncio.run(r._on_timer_tick(datetime(2026, 8, 17, 9, 30)))

    assert len(fired) == 1


def test_missing_flag_means_already_running():
    # The hub unload pops hass.data[DOMAIN]; a later reload must not stay muted.
    class H:
        data = {const.DOMAIN: {}}

    assert const.startup_settled(H()) is True


def test_hold_flag_lifecycle(monkeypatch):
    started_cbs, later = [], []
    monkeypatch.setattr(init_mod, "async_at_started",
                        lambda hass, cb: started_cbs.append(cb))
    monkeypatch.setattr(init_mod, "async_call_later",
                        lambda hass, delay, cb: later.append((delay, cb)))

    class H:
        state = CoreState.starting
        data = {const.DOMAIN: {}}

    hass = H()
    init_mod._hold_until_startup_settled(hass)
    assert const.startup_settled(hass) is False

    started_cbs[0](hass)
    assert later[0][0] == const.STARTUP_SETTLE_SECONDS
    assert const.startup_settled(hass) is False

    later[0][1](None)
    assert const.startup_settled(hass) is True


def test_reload_on_running_ha_is_settled_at_once(monkeypatch):
    monkeypatch.setattr(init_mod, "async_at_started",
                        lambda *a: (_ for _ in ()).throw(AssertionError("not needed")))

    class H:
        state = CoreState.running
        data = {const.DOMAIN: {}}

    hass = H()
    init_mod._hold_until_startup_settled(hass)
    assert const.startup_settled(hass) is True
