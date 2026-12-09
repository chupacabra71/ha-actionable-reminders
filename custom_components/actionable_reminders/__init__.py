"""Actionable Reminders integration bootstrap & hub management.

This module handles:
- Integration setup and configuration
- Hub entry management (global defaults)
- Reminder entry lifecycle (setup, update, teardown)
- Service registration
"""

from __future__ import annotations

import logging
import os
from typing import Any

from types import MappingProxyType

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import Platform
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .const import (
    DATA_STARTUP_SETTLED,
    STARTUP_SETTLE_SECONDS,
    CONF_WINDOW_TEMPLATE,
    DOMAIN,
    CONF_TYPE_HUB,
    CONF_TYPE_REMINDER,
    SUBENTRY_TYPE_REMINDER,
    CONF_REMINDERS_CALENDAR,
    CONF_MASTER_ENABLED,
    CONF_VOICE_RESPONDERS,
    DEFAULT_MASTER_ENABLED,
    SERVICE_MARK_DONE,
    SERVICE_DISMISS,
    SERVICE_SKIP_TODAY,
    SERVICE_FORCE_PROMPT,
    SERVICE_SET_ACCUM_BASELINE,
    SERVICE_SNOOZE,
    SERVICE_RESCHEDULE,
    SERVICE_CALENDAR_ACK,
    SERVICE_CREATE,
    SERVICE_UPDATE,
    SERVICE_SET_MESSAGES,
    SIGNAL_REMINDERS_UPDATED,
    CONF_REMINDER_NAME,
    CONF_SCHEDULE_TYPE,
    CONF_SCHEDULE_TIME,
    CONF_PROMPT_MESSAGES,
    CONF_ACK_MESSAGES,
    CONF_DISMISS_MESSAGES,
    CONF_ONCE_DATE,
    CONF_ANNIVERSARY_DATE,
    CONF_INTERVAL_EVERY,
    CONF_INTERVAL_UNIT,
    CONF_INTERVAL_ANCHOR,
    CONF_SCHEDULE_DAYS,
    CONF_SCHEDULE_MONTHLY_TYPE,
    CONF_SCHEDULE_MONTHLY_DAY,
    CONF_CONDITION_MODE,
    CONF_DUE_TEMPLATE,
    CONF_MANDATORY,
    CONF_ANNOUNCE_WHEN_AWAY,
    CONF_ACTIONABLE,
    CONF_LEAD_TIMES,
    CONF_CATEGORY,
    DEFAULT_SCHEDULE_TIME,
    DEFAULT_ACK_MESSAGES,
    DEFAULT_DISMISS_MESSAGES,
    MONTHLY_WEEKS,
    WEEKDAYS,
)
from .reminder import ReminderRunner, STATE_STORAGE_VERSION, spoken_overrun
from .reminder_config import (
    CLEARABLE,
    CONDITION_MODES,
    INTERVAL_UNITS,
    SCHEDULE_TYPES,
    build_updated_config,
)
from .calendar_source import CalendarSource
from .card import async_register_card
from .categories import normalize_category
from .journal import ReminderJournal
from .labels import async_sync_category_labels
from .ws import async_register_websocket

_LOGGER = logging.getLogger(__name__)

# Platforms set up on a reminder entry (per-reminder switch) and on the hub
# entry (the aggregate to-do list), respectively.
PLATFORMS = [Platform.SWITCH]
HUB_PLATFORMS = [Platform.TODO, Platform.SWITCH, Platform.SENSOR]


# ═══════════════════════════════════════════════════════════════════════════════
# Integration Setup
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_responder_map(text: str) -> dict[str, list[str]]:
    """Parse 'person_id = name' pairs (comma or newline separated) into a dict.

    The value is a POOL of names, pipe-separated — 'person_id = Ida | Idita |
    Boss Lady' — one of which is picked per ack, so the house doesn't hear the
    same greeting every time. A plain 'person_id = Ida' is a pool of one, so
    existing maps parse unchanged.

    Pipe, not comma: commas already separate map entries (see the replace
    below), so a comma-separated pool would read as several bare person ids.
    """
    result: dict[str, list[str]] = {}
    for line in (text or "").replace(",", "\n").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            names = [n.strip() for n in v.split("|") if n.strip()]
            if k and names:
                result[k] = names
    return result


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Actionable Reminders integration (YAML not supported).
    
    Args:
        hass: Home Assistant instance
        config: Full Home Assistant configuration
        
    Returns:
        True (YAML configuration not used)
    """
    hass.data.setdefault(DOMAIN, {})
    _hold_until_startup_settled(hass)
    # Once per HA start, not per hub load: commands and static paths cannot be
    # registered twice, and the hub reloads on every reminder edit.
    async_register_websocket(
        hass, lambda data: update_reminder_schema()(data), async_update_reminder
    )
    await async_register_card(hass)
    return True


def _hold_until_startup_settled(hass: HomeAssistant) -> None:
    """Gate delivery until STARTUP_SETTLE_SECONDS after HA has started."""
    if hass.state is CoreState.running:
        hass.data[DOMAIN][DATA_STARTUP_SETTLED] = True
        return
    hass.data[DOMAIN][DATA_STARTUP_SETTLED] = False

    @callback
    def _settled(_now) -> None:
        hass.data.setdefault(DOMAIN, {})[DATA_STARTUP_SETTLED] = True
        _LOGGER.debug("Startup settled; reminders may deliver")

    @callback
    def _started(_hass: HomeAssistant) -> None:
        async_call_later(hass, STARTUP_SETTLE_SECONDS, _settled)

    async_at_started(hass, _started)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry (either hub or individual reminder).
    
    Args:
        hass: Home Assistant instance
        entry: The config entry to set up
        
    Returns:
        True if setup successful
    """
    entry_type = entry.data.get("type", CONF_TYPE_REMINDER)

    if entry_type == CONF_TYPE_HUB:
        # The hub owns everything: global defaults, services, and every
        # reminder (now a subentry of the hub rather than its own entry).
        return await _setup_hub(hass, entry)

    # Legacy standalone reminder entry (pre-subentries). Do nothing here — the
    # hub setup migrates these into subentries and removes them.
    _LOGGER.debug("Legacy reminder entry %s awaiting migration", entry.title)
    return True


async def _setup_hub(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the hub entry (global defaults).
    
    Args:
        hass: Home Assistant instance
        entry: Hub config entry
        
    Returns:
        True if successful
    """
    _LOGGER.info("Setting up Actionable Reminders hub")
    
    # Initialize domain data structure
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["hub"] = {
        "entry": entry,
        "config": dict(entry.data),
        "reminders": {},  # Will store ReminderRunner instances keyed by entry_id
        # Master kill switch — when False, no reminder or calendar prompt fires.
        "master_enabled": entry.data.get(CONF_MASTER_ENABLED, DEFAULT_MASTER_ENABLED),
    }

    # Audit journal — a persisted log of every completion-path action.
    journal = ReminderJournal(hass)
    await journal.async_load()
    hass.data[DOMAIN]["hub"]["journal"] = journal

    # Remember who Alexa says responded (voice ID), keyed by notification tag, so
    # acks can name the speaker once a responder map is configured. Harmless until
    # then - the person id is currently 'none' and the map is empty.
    hub_data = hass.data[DOMAIN]["hub"]
    hub_data["responder_map"] = _parse_responder_map(entry.data.get(CONF_VOICE_RESPONDERS, ""))
    hub_data["responders"] = {}

    @callback
    def _remember_responder(event) -> None:
        pid = event.data.get("event_person_id")
        eid = event.data.get("event_id")
        if pid and eid:
            hub_data["responders"][eid] = (pid, dt_util.utcnow())

    entry.async_on_unload(
        hass.bus.async_listen("alexa_actionable_notification", _remember_responder)
    )

    # Register integration services
    await _register_services(hass)

    # One-time: fold any legacy standalone reminder entries into subentries.
    # Runs BEFORE the update listener is registered on purpose: every
    # async_add_subentry notifies listeners, so migrating N reminders with the
    # listener already attached schedules N redundant hub reloads. Migrating
    # first means one clean setup.
    await _migrate_legacy_reminders(hass, entry)

    # Setup update listener for hub config changes (and subentry add/edit/remove)
    entry.async_on_unload(entry.add_update_listener(_hub_update_listener))

    # Calendar source (optional) — watches a calendar and drives reminders.
    hass.data[DOMAIN]["hub"]["calendar_source"] = None
    calendar_entity = entry.data.get(CONF_REMINDERS_CALENDAR)
    if calendar_entity:
        source = CalendarSource(hass, calendar_entity, dict(entry.data))
        hass.data[DOMAIN]["hub"]["calendar_source"] = source
        await source.async_start()

    # Create one runner per reminder subentry.
    hub_config = hass.data[DOMAIN]["hub"]["config"]
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_REMINDER:
            continue
        runner = ReminderRunner(hass, entry, subentry, hub_config)
        hass.data[DOMAIN]["hub"]["reminders"][subentry.subentry_id] = runner
        await runner.async_start()

    # Set up hub platforms: the aggregate to-do list + switches (master +
    # one per reminder subentry).
    await hass.config_entries.async_forward_entry_setups(entry, HUB_PLATFORMS)

    _prune_orphan_devices(hass, entry)
    await _prune_orphan_state_stores(hass, entry)
    async_sync_category_labels(hass, entry)

    _LOGGER.info(
        "Actionable Reminders hub setup complete (%d reminders)",
        len(hass.data[DOMAIN]["hub"]["reminders"]),
    )
    return True


def _prune_orphan_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove hub devices that no longer own any entity.

    Reminders dropped their per-reminder device in v0.9.2; this clears the
    devices the migration left behind (and self-heals any future
    device→no-device change). The hub's own device keeps the master switch and
    the todo list, so it survives.
    """
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if not er.async_entries_for_device(
            ent_reg, device.id, include_disabled_entities=True
        ):
            _LOGGER.info("Removing orphaned reminder device: %s", device.name)
            dev_reg.async_remove_device(device.id)


async def _prune_orphan_state_stores(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete state stores whose reminder no longer exists.

    Each reminder keeps its runtime state in its own Store. Deleting a reminder
    removes the subentry, but nothing removed that file — so every reminder ever
    deleted left one behind. They are inert (nothing reads a store whose
    reminder is gone) but they accumulate forever, and one will happily report
    activity for something that no longer exists. The `once` self-removal path
    always cleaned up after itself; the user-deletes-it path never did.

    Mirrors _prune_orphan_devices: reconcile on setup, so this also clears what
    earlier versions left behind rather than only preventing new ones.
    """
    keep: set[str] = set()
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_REMINDER:
            continue
        # The runner keys its store on `unique_id or subentry_id`; keep both, so
        # a reminder is never orphaned by which of the two it happens to use.
        keep.add(subentry.subentry_id)
        if subentry.unique_id:
            keep.add(subentry.unique_id)
    if not keep:
        # No reminders visible at all. That is indistinguishable from a partial
        # or failed load, and pruning against an empty set would delete every
        # reminder's state. Never prune blind.
        _LOGGER.debug("No reminder subentries; skipping state-store prune")
        return

    prefix = f"{DOMAIN}_state_"
    try:
        names = await hass.async_add_executor_job(
            os.listdir, hass.config.path(".storage")
        )
    except OSError as err:
        _LOGGER.debug("Could not scan storage for orphaned state files: %s", err)
        return

    for name in names:
        if not name.startswith(prefix):
            continue
        uid = name[len(prefix):]
        # Skip anything with a suffix (.corrupt, HA's own backups) — those are
        # not ours to reason about.
        if "." in uid or uid in keep:
            continue
        _LOGGER.info("Removing state store for deleted reminder: %s", uid)
        await Store(hass, STATE_STORAGE_VERSION, name).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry
) -> bool:
    """Allow deleting a reminder device from the UI when it owns no entities.

    Guards the hub device (master switch + todo) from removal while it still
    has entities.
    """
    ent_reg = er.async_get(hass)
    return not er.async_entries_for_device(
        ent_reg, device_entry.id, include_disabled_entities=True
    )


async def _migrate_legacy_reminders(hass: HomeAssistant, hub_entry: ConfigEntry) -> None:
    """Convert legacy standalone reminder config entries into hub subentries.

    Each reminder's legacy entry_id is carried as the subentry's unique_id, so
    the entity registry (keyed on unique_id, not the owning entry) keeps every
    switch.* entity_id and its history — dashboards/automations are unaffected.
    Runtime state persists too: the per-reminder Store is keyed by that same id.
    """
    legacy = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != hub_entry.entry_id
        and e.data.get("type", CONF_TYPE_REMINDER) != CONF_TYPE_HUB
    ]
    if not legacy:
        return

    _LOGGER.warning("Migrating %d legacy reminder(s) to subentries", len(legacy))
    for e in legacy:
        data = {k: v for k, v in e.data.items() if k != "type"}
        hass.config_entries.async_add_subentry(
            hub_entry,
            ConfigSubentry(
                data=MappingProxyType(data),
                subentry_type=SUBENTRY_TYPE_REMINDER,
                title=e.title,
                unique_id=e.entry_id,
            ),
        )
        _LOGGER.info("Migrated reminder '%s' -> subentry", e.title)

    # Remove the legacy entries now that their subentries exist. async_remove_entry
    # is guarded to NOT delete the state Store these subentries inherited.
    for e in legacy:
        await hass.config_entries.async_remove(e.entry_id)


# ═══════════════════════════════════════════════════════════════════════════════
# Entry Teardown
# ═══════════════════════════════════════════════════════════════════════════════

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.
    
    Args:
        hass: Home Assistant instance
        entry: Config entry to unload
        
    Returns:
        True if successful
    """
    entry_type = entry.data.get("type", CONF_TYPE_REMINDER)

    if entry_type == CONF_TYPE_HUB:
        return await _unload_hub(hass, entry)

    # Legacy standalone reminder entry — the hub owns all reminders now, so
    # nothing was set up for it and there's nothing to unload.
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete a removed reminder's runtime-state Store file.

    Skip deletion when a migrated subentry now owns that state (the legacy
    entry_id is carried as the subentry's unique_id) — otherwise migration
    would wipe the state it's meant to inherit.
    """
    if entry.data.get("type", CONF_TYPE_REMINDER) == CONF_TYPE_HUB:
        return
    hub = next(
        (e for e in hass.config_entries.async_entries(DOMAIN)
         if e.data.get("type") == CONF_TYPE_HUB),
        None,
    )
    if hub and any(s.unique_id == entry.entry_id for s in hub.subentries.values()):
        return
    await Store(hass, 1, f"{DOMAIN}_state_{entry.entry_id}").async_remove()


async def _unload_hub(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the hub entry.
    
    Args:
        hass: Home Assistant instance
        entry: Hub config entry
        
    Returns:
        True if successful
    """
    _LOGGER.info("Unloading Actionable Reminders hub")

    # Unload hub-level platforms (to-do list) before dropping hub data
    await hass.config_entries.async_unload_platforms(entry, HUB_PLATFORMS)

    # Stop the calendar source
    if DOMAIN in hass.data and "hub" in hass.data[DOMAIN]:
        source = hass.data[DOMAIN]["hub"].get("calendar_source")
        if source:
            await source.async_stop()

    # Stop all reminder runners
    if DOMAIN in hass.data and "hub" in hass.data[DOMAIN]:
        reminders = hass.data[DOMAIN]["hub"]["reminders"]
        for runner in reminders.values():
            await runner.async_stop()
    
    # Remove hub data structure
    hass.data.pop(DOMAIN, None)
    
    _LOGGER.info("Actionable Reminders hub unloaded")
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Update Listeners
# ═══════════════════════════════════════════════════════════════════════════════

async def _hub_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the hub on any change.

    Fires when hub options are edited OR a reminder subentry is added, edited,
    or removed (all subentry mutators notify update listeners). A reload
    rebuilds runners, switch entities, and the calendar source from the current
    configuration — the single reconcile path covering add, edit, and remove.

    Uses async_schedule_reload rather than awaiting async_reload: the listener
    already runs as its own task, and scheduling avoids reloading the entry
    from inside its own update notification.
    """
    hass.config_entries.async_schedule_reload(entry.entry_id)


# ═══════════════════════════════════════════════════════════════════════════════
# Services
# ═══════════════════════════════════════════════════════════════════════════════

async def _register_services(hass: HomeAssistant) -> None:
    """Register integration services.
    
    Args:
        hass: Home Assistant instance
    """
    
    async def handle_mark_done(call: ServiceCall) -> None:
        """Handle mark_done service call."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_mark_done(context=call.context, source=call.data.get("source"))
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_dismiss(call: ServiceCall) -> None:
        """Handle dismiss service call."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_dismiss(context=call.context, source=call.data.get("source"))
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_skip_today(call: ServiceCall) -> None:
        """Handle skip_today service call."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_skip_today(
                context=call.context,
                source=call.data.get("source"),
                confirmed=call.data.get("confirmed", False),
            )
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)
    
    async def handle_force_prompt(call: ServiceCall) -> None:
        """Handle force_prompt service call."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_force_prompt()
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_set_accumulator_baseline(call: ServiceCall) -> None:
        """Set an accumulator reminder's baseline directly."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_set_accumulator_baseline(call.data.get("baseline"))
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_snooze(call: ServiceCall) -> None:
        """Defer a reminder by a duration."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_snooze(
                call.data["duration"], context=call.context, source=call.data.get("source")
            )
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_response(call: ServiceCall) -> None:
        """Route a free-text spoken reply (skip/done/snooze/dismiss/reprompt)."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_handle_voice_response(
                call.data.get("text", ""),
                context=call.context,
                source=call.data.get("source", "voice"),
            )
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_datetime(call: ServiceCall) -> None:
        """Reschedule a reminder to a spoken date (Alexa ResponseDateTime)."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_handle_datetime_response(
                call.data.get("datetime"),
                context=call.context,
                source=call.data.get("source", "voice"),
            )
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_reschedule(call: ServiceCall) -> None:
        """Move a scheduled reminder's next due date."""
        entry_id = call.data.get("entry_id")
        runner = _get_runner_by_id(hass, entry_id)
        if runner:
            await runner.async_reschedule_next(
                str(call.data["date"]), context=call.context, source=call.data.get("source")
            )
        else:
            _LOGGER.error("Reminder not found: %s", entry_id)

    async def handle_calendar_ack(call: ServiceCall) -> None:
        """Ack a calendar-sourced reminder (from its Done button)."""
        event_key = call.data.get("event_key")
        hub = hass.data.get(DOMAIN, {}).get("hub", {})
        source = hub.get("calendar_source")
        if source and event_key:
            await source.ack(event_key)

    async def handle_create_reminder(call: ServiceCall) -> ServiceResponse:
        """Create a reminder programmatically / by voice.

        Adds a reminder subentry to the hub (the same object the wizard writes),
        which triggers a hub reload that spins up the runner and switch entity.
        Returns the new reminder's entry_id so the caller can act on it.
        """
        hub_entry = _get_hub_entry(hass)
        if hub_entry is None:
            raise HomeAssistantError("Actionable Reminders hub is not set up")

        d = call.data
        name = d["name"]
        stype = d.get("schedule_type", "once")
        time_val = d.get("time")
        if d.get("message"):
            # Same guard as set_messages: a reminder created over-long would
            # only reveal it on its first ask, mid-truncation.
            over = spoken_overrun(str(d["message"]), name)
            if over:
                raise HomeAssistantError(
                    f"Message is {over} characters too long to speak in full "
                    f"({len(d['message'])} chars; the reminder appends its own "
                    f"question and reply hint). Shorten it and try again."
                )
        config: dict[str, Any] = {
            CONF_REMINDER_NAME: name,
            CONF_SCHEDULE_TYPE: stype,
            CONF_SCHEDULE_TIME: time_val.strftime("%H:%M") if time_val else DEFAULT_SCHEDULE_TIME,
            CONF_PROMPT_MESSAGES: [d["message"]] if d.get("message") else [],
            CONF_ACK_MESSAGES: DEFAULT_ACK_MESSAGES,
            CONF_DISMISS_MESSAGES: DEFAULT_DISMISS_MESSAGES,
        }
        today = dt_util.now().date()

        if stype == "once":
            if not d.get("date"):
                raise HomeAssistantError("schedule_type 'once' requires 'date'")
            config[CONF_ONCE_DATE] = str(d["date"])
        elif stype == "yearly":
            if not d.get("date"):
                raise HomeAssistantError("schedule_type 'yearly' requires 'date'")
            config[CONF_ANNIVERSARY_DATE] = str(d["date"])
        elif stype == "repeating":
            unit = d.get("unit", "weeks")
            anchor = d.get("anchor") or today
            config[CONF_INTERVAL_EVERY] = int(d.get("every", 1))
            config[CONF_INTERVAL_UNIT] = unit
            config[CONF_INTERVAL_ANCHOR] = str(anchor)
            if unit == "weeks":
                config[CONF_SCHEDULE_DAYS] = list(d.get("weekdays") or [])
            elif unit == "months":
                config[CONF_SCHEDULE_MONTHLY_TYPE] = "day"
                config[CONF_SCHEDULE_MONTHLY_DAY] = anchor.day
        elif stype == "condition":
            if not d.get("due_template"):
                raise HomeAssistantError("schedule_type 'condition' requires 'due_template'")
            config[CONF_CONDITION_MODE] = "template"
            config[CONF_DUE_TEMPLATE] = d["due_template"]
            if d.get("window_template"):
                config[CONF_WINDOW_TEMPLATE] = d["window_template"]
        else:
            raise HomeAssistantError(f"Unsupported schedule_type: {stype}")

        if d.get("mandatory"):
            config[CONF_MANDATORY] = True
        if d.get("announce_when_away"):
            config[CONF_ANNOUNCE_WHEN_AWAY] = True
        if d.get("lead_times"):
            config[CONF_LEAD_TIMES] = [int(x) for x in d["lead_times"]]
        if category := normalize_category(d.get("category")):
            config[CONF_CATEGORY] = category

        subentry = ConfigSubentry(
            data=MappingProxyType(config),
            subentry_type=SUBENTRY_TYPE_REMINDER,
            title=name,
            unique_id=None,
        )
        hass.config_entries.async_add_subentry(hub_entry, subentry)
        _LOGGER.info("Created reminder '%s' (subentry %s)", name, subentry.subentry_id)
        return {"entry_id": subentry.subentry_id, "name": name}

    async def handle_update_reminder(call: ServiceCall) -> ServiceResponse:
        """Edit an existing reminder in place (see async_update_reminder)."""
        return await async_update_reminder(hass, dict(call.data))

    async def handle_set_messages(call: ServiceCall) -> None:
        """Replace a reminder's prompt message list (factual text only).

        The engine appends the rotating "did you do it?" question at send time,
        so stored messages should stay factual. Multiple messages rotate at
        random. Updating the subentry triggers a hub reload that re-reads them.
        """
        entry_id = call.data["entry_id"]
        messages = [str(m) for m in call.data["messages"]]
        runner = _get_runner_by_id(hass, entry_id)
        if runner is None:
            raise HomeAssistantError(f"Reminder not found: {entry_id}")
        # Refuse a message that cannot be spoken in full. Catching it here means
        # the author finds out now, at the keyboard, rather than from a prompt
        # that goes out sounding fine but ends before the reply hint.
        for m in messages:
            over = spoken_overrun(m, runner.name, runner.actionable, entry_id)
            if over:
                raise HomeAssistantError(
                    f"Message is {over} characters too long to speak in full "
                    f"({len(m)} chars; the engine appends its own question and "
                    f"reply hint). Shorten it and try again: {m[:60]}..."
                )
        hass.config_entries.async_update_subentry(
            runner._hub_entry,
            runner._subentry,
            data={**runner._subentry.data, CONF_PROMPT_MESSAGES: messages},
        )
        _LOGGER.info("Updated prompt messages for %s (%d)", runner.name, len(messages))

    # Register services with Home Assistant
    hass.services.async_register(
        DOMAIN,
        SERVICE_MARK_DONE,
        handle_mark_done,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_DISMISS,
        handle_dismiss,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SKIP_TODAY,
        handle_skip_today,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Optional("source"): cv.string,
            # Skipping is the one destructive reply, so an unconfirmed call
            # asks first. The confirmation's own "Yes, skip" button is what
            # comes back with confirmed: true.
            vol.Optional("confirmed"): cv.boolean,
        }),
    )
    
    hass.services.async_register(
        DOMAIN,
        SERVICE_FORCE_PROMPT,
        handle_force_prompt,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_ACCUM_BASELINE,
        handle_set_accumulator_baseline,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Required("baseline"): vol.Coerce(float),
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SNOOZE,
        handle_snooze,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Required("duration"): cv.time_period,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        "handle_response",
        handle_response,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Optional("text"): cv.string,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        "handle_datetime",
        handle_datetime,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Optional("datetime"): dict,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_RESCHEDULE,
        handle_reschedule,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Required("date"): cv.date,
            vol.Optional("source"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CALENDAR_ACK,
        handle_calendar_ack,
        schema=vol.Schema({
            vol.Required("event_key"): cv.string,
        }),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CREATE,
        handle_create_reminder,
        schema=vol.Schema({
            vol.Required("name"): cv.string,
            vol.Optional("schedule_type", default="once"): vol.In(
                ["once", "repeating", "yearly", "condition"]
            ),
            vol.Optional("time"): cv.time,
            vol.Optional("date"): cv.date,
            vol.Optional("every"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            vol.Optional("unit"): vol.In(["days", "weeks", "months", "years"]),
            vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(WEEKDAYS)]),
            vol.Optional("anchor"): cv.date,
            vol.Optional("due_template"): cv.string,
            vol.Optional("window_template"): cv.string,
            vol.Optional("category"): cv.string,
            vol.Optional("message"): cv.string,
            vol.Optional("mandatory"): cv.boolean,
            vol.Optional("announce_when_away"): cv.boolean,
            vol.Optional("lead_times"): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_UPDATE,
        handle_update_reminder,
        schema=update_reminder_schema(),
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_MESSAGES,
        handle_set_messages,
        schema=vol.Schema({
            vol.Required("entry_id"): cv.string,
            vol.Required("messages"): vol.All(cv.ensure_list, [cv.string], vol.Length(min=1)),
        }),
    )

    _LOGGER.info(
        "Services registered: %s",
        ", ".join([
            SERVICE_MARK_DONE, SERVICE_DISMISS, SERVICE_SKIP_TODAY,
            SERVICE_FORCE_PROMPT, SERVICE_SET_ACCUM_BASELINE,
            SERVICE_SNOOZE, SERVICE_RESCHEDULE, SERVICE_CALENDAR_ACK,
            SERVICE_CREATE, SERVICE_UPDATE, SERVICE_SET_MESSAGES,
        ]),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Editing (shared by the update_reminder service and the card's websocket)
# ═══════════════════════════════════════════════════════════════════════════════

def update_reminder_schema() -> vol.Schema:
    """The one gate in front of an edit, whichever surface it came from.

    Built on call rather than at import: the cv validators it names are only
    real inside HA (the test harness stubs a handful).
    """
    return vol.Schema({
        vol.Required("entry_id"): cv.string,
        # Identity / schedule
        vol.Optional("name"): cv.string,
        vol.Optional("category"): cv.string,
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("schedule_type"): vol.In(SCHEDULE_TYPES),
        vol.Optional("time"): cv.time,
        vol.Optional("date"): cv.date,
        vol.Optional("every"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional("unit"): vol.In(INTERVAL_UNITS),
        vol.Optional("weekdays"): vol.All(cv.ensure_list, [vol.In(WEEKDAYS)]),
        vol.Optional("anchor"): cv.date,
        vol.Optional("monthly_day"): vol.All(vol.Coerce(int), vol.Range(min=1, max=31)),
        vol.Optional("monthly_week"): vol.All(cv.ensure_list, [vol.In(MONTHLY_WEEKS)]),
        vol.Optional("monthly_weekday"): vol.In(WEEKDAYS),
        # Condition detail
        vol.Optional("condition_mode"): vol.In(CONDITION_MODES),
        vol.Optional("due_template"): cv.string,
        vol.Optional("window_template"): cv.string,
        vol.Optional("accumulator_source"): cv.entity_id,
        vol.Optional("accumulator_limit"): vol.Coerce(float),
        vol.Optional("accumulator_reset_on_done"): cv.boolean,
        vol.Optional("threshold_entity"): cv.entity_id,
        vol.Optional("threshold_below"): vol.Coerce(float),
        vol.Optional("threshold_above"): vol.Coerce(float),
        vol.Optional("threshold_hysteresis"): vol.Coerce(float),
        # Messages — one or the other, never both.
        vol.Exclusive("message", "prompt_text"): cv.string,
        vol.Exclusive("messages", "prompt_text"): vol.All(
            cv.ensure_list, [cv.string], vol.Length(min=1)
        ),
        # Behavior
        vol.Optional("mandatory"): cv.boolean,
        vol.Optional("nag"): cv.boolean,
        vol.Optional("until_done"): cv.boolean,
        vol.Optional("allow_critical"): cv.boolean,
        vol.Optional("announce_when_away"): cv.boolean,
        vol.Optional("lead_times"): vol.All(cv.ensure_list, [vol.Coerce(int)]),
        # Delivery / escalation overrides
        vol.Optional("actionable"): cv.boolean,
        vol.Optional("mobile_service"): cv.string,
        vol.Optional("alexa_devices"): vol.All(cv.ensure_list, [cv.entity_id]),
        vol.Optional("escalation_volume"): vol.All(
            vol.Coerce(float), vol.Range(min=0.0, max=1.0)
        ),
        vol.Optional("retry_interval"): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
        vol.Optional("max_retries"): vol.All(vol.Coerce(int), vol.Range(min=0, max=20)),
        vol.Optional("escalation_interval"): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
        vol.Optional("max_escalations"): vol.All(vol.Coerce(int), vol.Range(min=0, max=20)),
        vol.Optional("response_window"): vol.All(vol.Coerce(int), vol.Range(min=1, max=60)),
        vol.Optional("nag_min_gap"): vol.All(vol.Coerce(int), vol.Range(min=5, max=120)),
        vol.Optional("nag_max_gap"): vol.All(vol.Coerce(int), vol.Range(min=15, max=240)),
        vol.Optional("nag_fraction"): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.9)),
        # Presence / quiet hours
        vol.Optional("presence_sensors"): vol.All(cv.ensure_list, [cv.entity_id]),
        vol.Optional("catchup_on_arrival"): cv.boolean,
        vol.Optional("quiet_start"): cv.time,
        vol.Optional("quiet_end"): cv.time,
        # Send an optional override back to the hub default.
        vol.Optional("clear"): vol.All(
            cv.ensure_list, [vol.In(sorted(CLEARABLE))]
        ),
    })


async def async_update_reminder(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Edit an existing reminder in place. `data` is already schema-validated.

    The wizard rewrites the whole reminder; this merges only the fields
    named in the call and leaves the rest alone. Updating the subentry
    fires the hub update-listener, which reloads and rebuilds the runner —
    the same path the wizard's Save takes, so an edit here and an edit
    there land identically. Runtime state (last done, retry counters) lives
    in the reminder's own Store keyed by a stable uid, so nothing an update
    does resets it, and the switch entity_id never moves.
    """
    entry_id = data["entry_id"]
    runner = _get_runner_by_id(hass, entry_id)
    if runner is None:
        raise HomeAssistantError(f"Reminder not found: {entry_id}")

    changes = {k: v for k, v in data.items() if k != "entry_id"}
    if not changes:
        raise HomeAssistantError(
            "update_reminder needs at least one field to change"
        )

    current = dict(runner._subentry.data)
    try:
        config = build_updated_config(current, changes, dt_util.now().date())
    except ValueError as err:
        raise HomeAssistantError(f"Cannot update '{runner.name}': {err}") from err

    # Re-measure the spoken payload only when this call could have changed
    # it. Measuring every update would refuse an unrelated one-field edit on
    # a reminder whose message predates the length guard.
    name = config.get(CONF_REMINDER_NAME) or runner.name
    actionable = config.get(CONF_ACTIONABLE, runner.actionable)
    if changes.keys() & {"message", "messages", "name", "actionable"}:
        for message in config.get(CONF_PROMPT_MESSAGES) or []:
            over = spoken_overrun(message, name, actionable, entry_id)
            if over:
                raise HomeAssistantError(
                    f"Message is {over} characters too long to speak in full "
                    f"({len(message)} chars; the engine appends its own question "
                    f"and reply hint). Shorten it and try again: {message[:60]}..."
                )

    changed = sorted(
        key
        for key in set(config) | set(current)
        if config.get(key) != current.get(key)
    )
    if not changed:
        _LOGGER.debug("update_reminder: nothing to change on %s", runner.name)
        return {"entry_id": entry_id, "name": name, "changed": []}

    hass.config_entries.async_update_subentry(
        runner._hub_entry, runner._subentry, title=name, data=config
    )
    _LOGGER.info("Updated reminder '%s': %s", name, ", ".join(changed))
    return {"entry_id": entry_id, "name": name, "changed": changed}


def _get_runner_by_id(hass: HomeAssistant, entry_id: str) -> ReminderRunner | None:
    """Get a reminder runner by its entry_id.
    
    Args:
        hass: Home Assistant instance
        entry_id: Config entry ID to look up
        
    Returns:
        ReminderRunner instance or None if not found
    """
    if DOMAIN not in hass.data or "hub" not in hass.data[DOMAIN]:
        return None

    return hass.data[DOMAIN]["hub"]["reminders"].get(entry_id)


def _get_hub_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the hub config entry (the one that owns reminder subentries)."""
    entries = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        if entry.data.get("type", CONF_TYPE_REMINDER) == CONF_TYPE_HUB:
            return entry
    for entry in entries:
        if entry.subentries:
            return entry
    return entries[0] if entries else None