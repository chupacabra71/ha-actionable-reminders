"""Core reminder runner logic.

This module implements the ReminderRunner class which handles:
- Scheduled prompts (daily/weekly/monthly)
- Retry and escalation logic
- Presence detection and quiet hours
- Catch-up prompts when returning home
- Actionable notifications (mobile + Alexa)
- State persistence across restarts
"""

from __future__ import annotations

import asyncio
import calendar
import contextvars
import random
import re
from datetime import date, datetime, time as dt_time, timedelta
import logging
from typing import Any

from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, Event, Context
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.script import Script
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    startup_settled,
    SIGNAL_REMINDER_UPDATE,
    SIGNAL_REMINDERS_UPDATED,
    EVENT_COMPLETED,
    CONF_REMINDER_NAME,
    CONF_ENABLED,
    CONF_CATEGORY,
    CONF_SCHEDULE_TYPE,
    CONF_SCHEDULE_TIME,
    CONF_ONCE_DATE,
    CONF_ANNIVERSARY_DATE,
    CONF_DUE_TEMPLATE,
    CONF_WINDOW_TEMPLATE,
    CONF_CONDITION_MODE,
    CONF_ACCUM_SOURCE,
    CONF_ACCUM_LIMIT,
    CONF_ACCUM_RESET_ON_DONE,
    CONF_THRESHOLD_ENTITY,
    CONF_THRESHOLD_BELOW,
    CONF_THRESHOLD_ABOVE,
    CONF_THRESHOLD_HYSTERESIS,
    CONF_ON_COMPLETE,
    CONF_SCHEDULE_DAYS,
    CONF_SCHEDULE_MONTHLY_TYPE,
    CONF_SCHEDULE_MONTHLY_DAY,
    CONF_SCHEDULE_MONTHLY_WEEK,
    CONF_SCHEDULE_MONTHLY_WEEKDAY,
    CONF_INTERVAL_EVERY,
    CONF_INTERVAL_UNIT,
    CONF_INTERVAL_ANCHOR,
    CONF_PROMPT_MESSAGES,
    CONF_ACK_MESSAGES,
    CONF_DISMISS_MESSAGES,
    CONF_MOBILE_SERVICE,
    CONF_ALEXA_DEVICES,
    CONF_ACTIONABLE,
    CONF_ESCALATION_VOLUME,
    CONF_RETRY_INTERVAL,
    CONF_RESPONSE_WINDOW,
    CONF_NAG_MIN_GAP,
    CONF_NAG_MAX_GAP,
    CONF_NAG_FRACTION,
    CONF_MAX_RETRIES,
    CONF_ESCALATION_INTERVAL,
    CONF_MAX_ESCALATIONS,
    CONF_PRESENCE_SENSORS,
    CONF_CATCHUP_ON_ARRIVAL,
    CONF_QUIET_START,
    CONF_QUIET_END,
    CONF_UNTIL_DONE,
    CONF_LEAD_TIMES,
    CONF_NAG,
    CONF_MANDATORY,
    CONF_CLEAR_NOTIFICATION_SERVICE,
    CONF_ALLOW_CRITICAL,
    CONF_ANNOUNCE_WHEN_AWAY,
    CONF_DEFAULT_RETRY_INTERVAL,
    CONF_DEFAULT_MAX_RETRIES,
    CONF_DEFAULT_ESCALATION_INTERVAL,
    CONF_DEFAULT_RESPONSE_WINDOW,
    CONF_DEFAULT_NAG_MIN_GAP,
    CONF_DEFAULT_NAG_MAX_GAP,
    CONF_DEFAULT_NAG_FRACTION,
    CONF_DEFAULT_MAX_ESCALATIONS,
    CONF_EARLIEST_RETRY_TIME,
    CONF_DEFAULT_MOBILE_SERVICE,
    CONF_DEFAULT_ALEXA_DEVICES,
    CONF_DEFAULT_ACTIONABLE,
    CONF_DEFAULT_PRESENCE_SENSORS,
    CONF_DEFAULT_QUIET_START,
    CONF_DEFAULT_QUIET_END,
    STATE_LAST_PROMPT,
    STATE_LAST_DONE,
    STATE_LAST_LEAD_DATE,
    STATE_RETRIES_TODAY,
    STATE_ESCALATED,
    STATE_ESCALATIONS_TODAY,
    STATE_AUTO_SKIPPED,
    STATE_RESET_DAY,
    STATE_ACCUM_BASELINE,
    STATE_SNOOZE_UNTIL,
    STATE_RESCHEDULE_DATE,
    STATE_CARRY_FROM,
    STATE_PROMPT_OPEN,
    STATE_REPROMPT_COUNT,
    STATE_NEXT_NAG_MINUTES,
    STATE_LAST_COMPLETED,
    STATE_THRESH_LATCHED,
    STATE_ACCUM_REANCHOR,
    DEFAULT_RETRY_INTERVAL,
    DEFAULT_MAX_RETRIES,
    DEFAULT_ESCALATION_INTERVAL,
    DEFAULT_RESPONSE_WINDOW,
    DEFAULT_NAG_MIN_GAP,
    DEFAULT_NAG_MAX_GAP,
    DEFAULT_NAG_FRACTION,
    DEFAULT_NAG_JITTER,
    DEFAULT_MAX_REPROMPTS,
    DEFAULT_MAX_ESCALATIONS,
    DEFAULT_EARLIEST_RETRY_TIME,
    DEFAULT_ACTIONABLE,
    DEFAULT_ESCALATION_VOLUME,
    DEFAULT_CATCHUP_ON_ARRIVAL,
    DEFAULT_QUIET_START,
    DEFAULT_QUIET_END,
    DEFAULT_UNTIL_DONE,
    DEFAULT_LEAD_TIMES,
    DEFAULT_NAG,
    DEFAULT_MANDATORY,
    DEFAULT_ALLOW_CRITICAL,
    DEFAULT_ANNOUNCE_WHEN_AWAY,
    DEFAULT_ENABLED,
    DEFAULT_ACK_MESSAGES,
    DEFAULT_DISMISS_MESSAGES,
    DEFAULT_NO_ANSWER_MESSAGES,
    DEFAULT_REPROMPT_MESSAGES,
    DEFAULT_SNOOZE_MESSAGES,
    DEFAULT_SKIP_MESSAGES,
    DEFAULT_RESCHEDULE_MESSAGES,
    DEFAULT_MANDATORY_MESSAGES,
    DEFAULT_QUESTION_PHRASES,
    DEFAULT_BIRTHDAY_QUESTION_PHRASES,
    DEFAULT_RESPONSE_HINT,
    WEEKDAYS,
    MONTHLY_WEEKS,
)

_LOGGER = logging.getLogger(__name__)

# Tick interval for reminder checking (every minute)
TICK_INTERVAL = timedelta(minutes=1)

# The Alexa Actionable Notifications skill reads its prompt out of
# input_text.alexa_actionable_notification, which HA caps at 255 characters. The
# switchboard wraps our text as
#   {"text": "<message>", "event": "<tag>", "suppress_confirmation": "False"}
# — 61 characters of wrapper plus the tag, leaving the rest for the message.
#
# Overflow is NOT truncated and NOT silent-but-harmless: input_text.set_value
# rejects the whole value (a WARNING, not an exception), the previous payload
# stays in the box, and the helper script goes on to launch the skill anyway —
# so Alexa speaks the LAST prompt that fit. Observed 2026-08-24, where an
# over-long umbrella ask made Alexa re-ask Sunday's already-completed recycling
# reminder. The helper now budgets and refuses to launch on a rejected write;
# warn here too, because truncation eats the tail — which is where the reply
# hint ("say yes, no, skip it, or snooze it") lives.
ALEXA_PAYLOAD_LIMIT = 255
ALEXA_WRAPPER_OVERHEAD = 61

# Every reminder's Alexa event id is "ar_" + its 26-character subentry ULID, so
# the budget below is the same for all of them — and a reminder being edited in
# the wizard does not have its id yet.
_ENTRY_ID_LEN = 26

# ── spoken-reply classification ───────────────────────────────────────────────
# Whole-word matching, negation before completion. The old substring matcher
# checked "done" first, so "not done yet" and "no, I haven't done it" both
# marked the chore complete. When a reply is ambiguous it must fall to
# dismiss: a wrong "not yet" re-asks later, a wrong "done" loses the chore.

_SKIP_PHRASES = ("skip", "not today", "not this time", "not this one")
_KEEP_PHRASES = ("don't skip", "do not skip", "dont skip")
_SNOOZE_PHRASES = (
    "snooze", "later", "in a bit", "in a while", "remind me", "hold on",
    "busy", "soon", "give me", "after a while",
)
_NEGATIONS = {"not", "no", "nope", "nah", "never", "yet", "stop", "negative"}
_DONE_PHRASES = (
    "done", "did it", "did that", "already", "finished", "complete",
    "completed", "handled", "taken care", "yes", "yep", "yeah", "all set",
)
_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40,
    "forty five": 45, "forty-five": 45, "ninety": 90, "couple": 2,
    "a couple": 2, "a couple of": 2, "few": 3, "a few": 3,
}
_UNIT_MINUTES = {
    "minute": 1, "min": 1, "hour": 60, "hr": 60, "day": 1440, "week": 10080,
}
_DURATION_RE = re.compile(
    r"\b(\d+(?:\.\d+)?|(?:twenty|thirty|forty)[ -](?:one|two|three|four|five|six|seven|eight|nine)"
    r"|a couple of|a couple|a few|forty[ -]five|"
    + "|".join(sorted((k for k in _NUMBER_WORDS if " " not in k and "-" not in k), key=len, reverse=True))
    + r")\s+(minute|min|hour|hr|day|week)s?\b"
)
_MAX_SNOOZE = timedelta(days=30)


def _has(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z']){re.escape(phrase)}(?![a-z'])", text) is not None


def _spoken_number(token: str) -> float | None:
    token = token.replace("-", " ").strip()
    try:
        return float(token)
    except ValueError:
        pass
    if token in _NUMBER_WORDS:
        return float(_NUMBER_WORDS[token])
    parts = token.split()
    if len(parts) == 2 and parts[0] in _NUMBER_WORDS and parts[1] in _NUMBER_WORDS:
        return float(_NUMBER_WORDS[parts[0]] + _NUMBER_WORDS[parts[1]])
    return None


def parse_spoken_duration(text: str) -> timedelta | None:
    """'two hours', '24 hours', 'a day', 'half an hour', 'tomorrow' → timedelta."""
    t = (text or "").lower()
    if _has(t, "half an hour") or _has(t, "half hour"):
        return timedelta(minutes=30)
    if _has(t, "tomorrow"):
        return timedelta(days=1)
    m = _DURATION_RE.search(t)
    if not m:
        return None
    n = _spoken_number(m.group(1))
    if not n or n <= 0:
        return None
    return min(timedelta(minutes=n * _UNIT_MINUTES[m.group(2)]), _MAX_SNOOZE)


def classify_voice_reply(text: str | None) -> tuple[str, timedelta | None]:
    """Map a free-text reply to (action, snooze duration).

    action ∈ skip | snooze | dismiss | done | reprompt. Order matters:
    skip, then snooze (so "not now, remind me in an hour" snoozes), then any
    negation (dismiss), and only then the completion words.
    """
    t = re.sub(r"\s+", " ", (text or "").lower().replace("’", "'")).strip()
    if not t:
        return "reprompt", None
    duration = parse_spoken_duration(t)
    if any(_has(t, p) for p in _KEEP_PHRASES):
        return "dismiss", None
    if any(_has(t, p) for p in _SKIP_PHRASES):
        return "skip", None
    if duration is not None or any(_has(t, p) for p in _SNOOZE_PHRASES):
        return "snooze", duration
    tokens = re.findall(r"[a-z']+", t)
    if any(tok in _NEGATIONS or tok.endswith("n't") or tok in ("havent", "didnt", "dont", "isnt", "cant", "wont") for tok in tokens):
        return "dismiss", None
    if any(_has(t, p) for p in _DONE_PHRASES):
        return "done", None
    return "reprompt", None


# How long a condition reminder's need anchor must read definitively false
# before the engine treats the chore as done without being told.
RESOLVE_CONFIRM = timedelta(minutes=5)

# Storage version for per-reminder runtime state (kept out of the config entry
# so saving state never triggers a config-update / reconfigure cycle).
STATE_STORAGE_VERSION = 1


def spoken_budget(entry_id: str | None = None) -> int:
    """Characters available for one reminder's whole spoken line."""
    tag_len = len("ar_") + (len(entry_id) if entry_id else _ENTRY_ID_LEN)
    return ALEXA_PAYLOAD_LIMIT - ALEXA_WRAPPER_OVERHEAD - tag_len


def spoken_overrun(
    message: str,
    name: str,
    actionable: bool = True,
    entry_id: str | None = None,
) -> int:
    """How far this message would overrun the spoken payload, 0 if it fits.

    Measured against the LONGEST question in whichever pool the name selects,
    because the engine draws one at random per ask. A message sized against the
    average is the one that fits on Monday and truncates on Tuesday — the
    hardest version of this to diagnose, since the prompt still goes out and
    still sounds fine, just without the reply hint on the end.

    Non-actionable reminders announce rather than ask, so they carry no
    appended question or hint and are measured bare. A template returns 0: its
    rendered length is only knowable at send time, where the engine's own
    warning covers it.
    """
    if "{{" in message or "{%" in message:
        return 0
    decoration = 0
    if actionable:
        pool = (
            DEFAULT_BIRTHDAY_QUESTION_PHRASES
            if "birthday" in name.lower()
            else DEFAULT_QUESTION_PHRASES
        )
        # +2 for the spaces _decorate_prompt joins the three parts with.
        decoration = max(len(p) for p in pool) + len(DEFAULT_RESPONSE_HINT) + 2
    return max(0, len(message) + decoration - spoken_budget(entry_id))


def _time_parts(value: Any, fallback: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    """Parse an 'HH:MM' or 'HH:MM:SS' (or None/'') time string to (hour, minute).

    HA's TimeSelector stores times as 'HH:MM:SS'; older/imported values may be
    'HH:MM'. Both — and any malformed/empty value — are handled without raising,
    so a bad time can never crash the scheduling tick.
    """
    if not value:
        return fallback
    try:
        parts = str(value).split(":")
        hour, minute = int(parts[0]), int(parts[1])
    except (ValueError, IndexError, TypeError):
        return fallback
    if 0 <= hour < 24 and 0 <= minute < 60:
        return hour, minute
    return fallback


# ═══════════════════════════════════════════════════════════════════════════════
# ReminderRunner Class
# ═══════════════════════════════════════════════════════════════════════════════

class ReminderRunner:
    """Manages the lifecycle and logic for an individual reminder."""

    def __init__(
        self,
        hass: HomeAssistant,
        hub_entry,
        subentry,
        hub_config: dict[str, Any],
    ) -> None:
        """Initialize the reminder runner.

        Args:
            hass: Home Assistant instance
            hub_entry: The hub ConfigEntry that owns this reminder subentry
            subentry: The ConfigSubentry describing this reminder
            hub_config: Global configuration from hub (for defaults)
        """
        self.hass = hass
        self._hub_entry = hub_entry
        self._subentry = subentry
        self._hub_config = hub_config

        # Core identification.
        #   entry_id = the subentry id — the key used across the reminder
        #              registry, services, signals, and notification actions.
        #   uid      = the stable identity for the entity unique_id and the
        #              state store. It carries the legacy config-entry id for
        #              migrated reminders, so entity_ids never change.
        self.entry_id = subentry.subentry_id
        self.uid = subentry.unique_id or subentry.subentry_id
        self.name = subentry.data.get(CONF_REMINDER_NAME) or subentry.title

        # State tracking (persisted via a dedicated Store, not the config entry)
        self._state = {
            STATE_LAST_PROMPT: None,
            STATE_LAST_DONE: None,
            STATE_RETRIES_TODAY: 0,
            STATE_ESCALATED: False,
            STATE_ESCALATIONS_TODAY: 0,
            STATE_AUTO_SKIPPED: False,
            STATE_RESET_DAY: None,
            STATE_ACCUM_BASELINE: None,
            STATE_SNOOZE_UNTIL: None,
            STATE_RESCHEDULE_DATE: None,
            STATE_CARRY_FROM: None,
            STATE_PROMPT_OPEN: False,
        }
        self._store = Store(
            hass, STATE_STORAGE_VERSION, f"{DOMAIN}_state_{self.uid}"
        )

        # Control flags
        self._enabled = True
        self._started = False
        self._removing = False        # set while the reminder is being removed
        self._tmpl_warned = False     # de-spam due_template render errors
        self._prompt_tmpl_warned = False  # de-spam prompt-message render errors
        self._accum_warned = False    # de-spam accumulator source-read errors
        self._thresh_latched = False  # hysteresis latch (threshold mode); persisted as STATE_THRESH_LATCHED
        self._resolve_seen_at = None  # first tick the need anchor read definitively false
        self._answer_gen = 0          # bumped by every answer; see _send_prompt
        self._render_err_notified = False  # one persistent notification per broken template
        self._tick_lock = asyncio.Lock()  # serialize timer/presence ticks
        self._display_fingerprint = None  # last pushed computed-attribute snapshot
        self._pending_notifications = set()  # strong refs; see _notify_detached

        # Timer and event listeners
        self._timer_remove = None
        self._presence_remove = []

        # Apply configuration from the subentry
        self._apply_config(subentry.data)

        _LOGGER.info("Initialized reminder: %s", self.name)

    # ────────────────────────────────────────────────────────────────────────────
    # Configuration Management
    # ────────────────────────────────────────────────────────────────────────────

    def _apply_config(self, config: dict[str, Any]) -> None:
        """Apply configuration from entry data."""
        # Basic settings
        self._enabled = config.get(CONF_ENABLED, DEFAULT_ENABLED)
        self.category = config.get(CONF_CATEGORY) or ""
        
        # Schedule configuration
        self.schedule_type = config.get(CONF_SCHEDULE_TYPE, "daily")
        self.schedule_time = config.get(CONF_SCHEDULE_TIME, "09:00")
        self.once_date = config.get(CONF_ONCE_DATE)  # one-time target date
        self.schedule_days = config.get(CONF_SCHEDULE_DAYS, [])
        self.schedule_monthly_type = config.get(CONF_SCHEDULE_MONTHLY_TYPE)
        self.schedule_monthly_day = config.get(CONF_SCHEDULE_MONTHLY_DAY)
        self.schedule_monthly_week = config.get(CONF_SCHEDULE_MONTHLY_WEEK)
        self.schedule_monthly_weekday = config.get(CONF_SCHEDULE_MONTHLY_WEEKDAY)
        # Interval schedule ("every N units" from an anchor date).
        self.interval_every = config.get(CONF_INTERVAL_EVERY, 1)
        self.interval_unit = config.get(CONF_INTERVAL_UNIT, "months")
        self.interval_anchor = config.get(CONF_INTERVAL_ANCHOR)
        
        # Messages (lists)
        self.prompt_messages = config.get(CONF_PROMPT_MESSAGES, [])
        # Ack / dismiss confirmations are a shared, global rotating pool (every
        # reminder used the same set) — resolve from the code defaults so growing
        # the pool is a one-place change, not a per-reminder edit. A per-reminder
        # override can be reintroduced later if a reminder ever needs bespoke text.
        self.ack_messages = DEFAULT_ACK_MESSAGES
        self.dismiss_messages = DEFAULT_DISMISS_MESSAGES
        self.no_answer_messages = DEFAULT_NO_ANSWER_MESSAGES
        self.reprompt_messages = DEFAULT_REPROMPT_MESSAGES
        self.snooze_messages = DEFAULT_SNOOZE_MESSAGES
        self.skip_messages = DEFAULT_SKIP_MESSAGES
        self.reschedule_messages = DEFAULT_RESCHEDULE_MESSAGES
        self.mandatory_messages = DEFAULT_MANDATORY_MESSAGES
        
        # Notification settings (use hub defaults if not specified)
        self.mobile_service = config.get(
            CONF_MOBILE_SERVICE,
            self._hub_config.get(CONF_DEFAULT_MOBILE_SERVICE)
        )
        self.alexa_devices = config.get(
            CONF_ALEXA_DEVICES,
            self._hub_config.get(CONF_DEFAULT_ALEXA_DEVICES, [])
        )
        self.actionable = config.get(
            CONF_ACTIONABLE,
            self._hub_config.get(CONF_DEFAULT_ACTIONABLE, DEFAULT_ACTIONABLE)
        )
        # A chore is the household's, not one person's: the dogs still need
        # their meds while whoever set the reminder is out. Opted in per
        # reminder — the switchboard's voice gate follows the addressed person
        # by default, which is right for anything personal and wrong for this.
        self.announce_when_away = config.get(
            CONF_ANNOUNCE_WHEN_AWAY, DEFAULT_ANNOUNCE_WHEN_AWAY
        )
        self.escalation_volume = config.get(CONF_ESCALATION_VOLUME, DEFAULT_ESCALATION_VOLUME)
        
        # Retry and escalation (use hub defaults if not specified)
        self.retry_interval = config.get(
            CONF_RETRY_INTERVAL,
            self._hub_config.get(CONF_DEFAULT_RETRY_INTERVAL, DEFAULT_RETRY_INTERVAL)
        )
        self.max_retries = config.get(
            CONF_MAX_RETRIES,
            self._hub_config.get(CONF_DEFAULT_MAX_RETRIES, DEFAULT_MAX_RETRIES)
        )
        self.escalation_interval = config.get(
            CONF_ESCALATION_INTERVAL,
            self._hub_config.get(CONF_DEFAULT_ESCALATION_INTERVAL, DEFAULT_ESCALATION_INTERVAL)
        )
        self.max_escalations = config.get(
            CONF_MAX_ESCALATIONS,
            self._hub_config.get(CONF_DEFAULT_MAX_ESCALATIONS, DEFAULT_MAX_ESCALATIONS)
        )
        # Minutes to keep the actionable response window open: per-reminder
        # override, else hub default, else module default. A falsy override
        # (unset/0) inherits the hub value.
        self.response_window = (
            config.get(CONF_RESPONSE_WINDOW)
            or self._hub_config.get(CONF_DEFAULT_RESPONSE_WINDOW, DEFAULT_RESPONSE_WINDOW)
        )
        # Adaptive-nag knobs (hub-configurable): floor/ceiling minutes between
        # nags and the fraction-of-time-until-quiet the gap targets.
        self.nag_min_gap = config.get(CONF_NAG_MIN_GAP) or self._hub_config.get(CONF_DEFAULT_NAG_MIN_GAP, DEFAULT_NAG_MIN_GAP)
        self.nag_max_gap = config.get(CONF_NAG_MAX_GAP) or self._hub_config.get(CONF_DEFAULT_NAG_MAX_GAP, DEFAULT_NAG_MAX_GAP)
        self.nag_fraction = config.get(CONF_NAG_FRACTION) or self._hub_config.get(CONF_DEFAULT_NAG_FRACTION, DEFAULT_NAG_FRACTION)
        self.earliest_retry_time = self._hub_config.get(
            CONF_EARLIEST_RETRY_TIME,
            DEFAULT_EARLIEST_RETRY_TIME
        )
        
        # Presence and quiet hours (use hub defaults if not specified)
        self.presence_sensors = config.get(
            CONF_PRESENCE_SENSORS,
            self._hub_config.get(CONF_DEFAULT_PRESENCE_SENSORS, [])
        )
        self.catchup_on_arrival = config.get(CONF_CATCHUP_ON_ARRIVAL, DEFAULT_CATCHUP_ON_ARRIVAL)
        self.quiet_start = config.get(
            CONF_QUIET_START,
            self._hub_config.get(CONF_DEFAULT_QUIET_START, DEFAULT_QUIET_START)
        )
        self.quiet_end = config.get(
            CONF_QUIET_END,
            self._hub_config.get(CONF_DEFAULT_QUIET_END, DEFAULT_QUIET_END)
        )
        
        # Behavior flags
        self.until_done = config.get(CONF_UNTIL_DONE, DEFAULT_UNTIL_DONE)
        self.nag = config.get(CONF_NAG, DEFAULT_NAG)
        self.mandatory = config.get(CONF_MANDATORY, DEFAULT_MANDATORY)
        self.allow_critical = config.get(CONF_ALLOW_CRITICAL, DEFAULT_ALLOW_CRITICAL)
        self.lead_times = config.get(CONF_LEAD_TIMES, DEFAULT_LEAD_TIMES)
        self.anniversary_date = config.get(CONF_ANNIVERSARY_DATE)  # yearly
        self.due_template = config.get(CONF_DUE_TEMPLATE)  # condition source
        # "Is now a good time to ask?" — gates prompting only. Kept apart from
        # due_template because only "is it needed" may close a reminder on its
        # own; a closing time window or a rainy forecast is not a completion.
        self.window_template = config.get(CONF_WINDOW_TEMPLATE) or None
        # Condition sub-mode (default template = pre-existing behavior).
        self.condition_mode = config.get(CONF_CONDITION_MODE, "template")
        self.accum_source = config.get(CONF_ACCUM_SOURCE)
        self.accum_limit = config.get(CONF_ACCUM_LIMIT)
        self.accum_reset_on_done = config.get(CONF_ACCUM_RESET_ON_DONE, True)
        self.threshold_entity = config.get(CONF_THRESHOLD_ENTITY)
        self.threshold_below = config.get(CONF_THRESHOLD_BELOW)
        self.threshold_above = config.get(CONF_THRESHOLD_ABOVE)
        self.threshold_hysteresis = config.get(CONF_THRESHOLD_HYSTERESIS) or 0
        self.on_complete = config.get(CONF_ON_COMPLETE) or []  # HA action sequence

    async def async_reconfigure(self, config: dict[str, Any]) -> None:
        """Reconfigure the reminder with new settings."""
        _LOGGER.info("Reconfiguring reminder: %s", self.name)
        
        old_presence = self.presence_sensors
        
        # Apply new configuration
        self._apply_config(config)
        
        # Handle presence listener changes
        if old_presence != self.presence_sensors:
            for remove in self._presence_remove:
                remove()
            self._presence_remove.clear()
            
            if self._started:
                self._setup_presence_listeners()
        
        # Notify switch entity of changes
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    async def async_update_hub_config(self, hub_config: dict[str, Any]) -> None:
        """Update hub-level configuration."""
        self._hub_config = hub_config
        _LOGGER.debug("Hub config updated for reminder: %s", self.name)

    def _self_remove(self) -> None:
        """Remove this reminder's subentry, drop its state, and reload the hub.

        Reloading the hub entry rebuilds the runner set from the remaining
        subentries — the reconcile path for any subentry add/edit/remove.
        """
        self._removing = True
        self.hass.async_create_task(self._store.async_remove())
        # Removing the subentry fires the hub update-listener, which reloads
        # and rebuilds the remaining runners.
        self.hass.config_entries.async_remove_subentry(
            self._hub_entry, self._subentry.subentry_id
        )

    # ────────────────────────────────────────────────────────────────────────────
    # Lifecycle Management
    # ────────────────────────────────────────────────────────────────────────────

    async def async_start(self) -> None:
        """Start the reminder runner."""
        if self._started:
            _LOGGER.warning("Reminder already started: %s", self.name)
            return
        
        _LOGGER.info("Starting reminder: %s", self.name)
        
        # Load persisted state
        await self._load_state()
        
        # Setup presence listeners
        self._setup_presence_listeners()
        
        # Start periodic timer
        self._timer_remove = async_track_time_interval(
            self.hass,
            self._on_timer_tick,
            TICK_INTERVAL,
        )
        
        self._started = True
        _LOGGER.info("Reminder started: %s", self.name)

    async def async_stop(self) -> None:
        """Stop the reminder runner."""
        if not self._started:
            return
        
        _LOGGER.info("Stopping reminder: %s", self.name)
        
        # Stop timer
        if self._timer_remove:
            self._timer_remove()
            self._timer_remove = None
        
        # Remove presence listeners
        for remove in self._presence_remove:
            remove()
        self._presence_remove.clear()
        
        # Save final state (skip when the entry is being removed).
        if not self._removing:
            await self._save_state()

        self._started = False
        _LOGGER.info("Reminder stopped: %s", self.name)

    def _setup_presence_listeners(self) -> None:
        """Setup state change listeners for presence entities."""
        if not self.presence_sensors:
            return
        
        for entity_id in self.presence_sensors:
            remove = async_track_state_change_event(
                self.hass,
                [entity_id],
                self._on_presence_change,
            )
            self._presence_remove.append(remove)

    # ────────────────────────────────────────────────────────────────────────────
    # State Persistence
    # ────────────────────────────────────────────────────────────────────────────

    async def _load_state(self) -> None:
        """Load persisted state from the Store, migrating from entry data once."""
        stored = await self._store.async_load()
        if stored:
            self._state.update(stored)
            self._post_load_migrate()
            _LOGGER.debug("Loaded state for %s: %s", self.name, self._state)
            return
        # Migration: older versions kept state inside the config entry.
        legacy = self._subentry.data.get("state")
        if legacy:
            self._state.update(legacy)
            self._post_load_migrate()
            await self._store.async_save(dict(self._state))
            _LOGGER.debug("Migrated legacy state for %s", self.name)
        else:
            self._post_load_migrate()
            _LOGGER.debug("No persisted state for %s", self.name)

    def _post_load_migrate(self) -> None:
        """Bring a Store written by an older version up to the current shape.

        last_completed is new: until now days_since_done read last_done, which
        a skip, an auto-skip and a self-resolve all write — so skipping one day
        of a "every 14 days" chore restarted its 14-day clock. Seed it from
        last_done once; from here on only a real completion moves it.
        """
        if STATE_LAST_COMPLETED not in self._state:
            self._state[STATE_LAST_COMPLETED] = self._state.get(STATE_LAST_DONE)
        self._thresh_latched = bool(self._state.get(STATE_THRESH_LATCHED, False))

    async def _save_state(self) -> None:
        """Persist runtime state to the Store (never the config entry).

        Writing runtime state here — instead of via async_update_entry — keeps
        every prompt/retry from triggering the entry update-listener (and thus a
        full reconfigure). A copy is stored so the live dict isn't aliased.
        """
        await self._store.async_save(dict(self._state))
        _LOGGER.debug("Saved state for %s: %s", self.name, self._state)

    # ────────────────────────────────────────────────────────────────────────────
    # Timer Tick Logic
    # ────────────────────────────────────────────────────────────────────────────

    def _refresh_display(self) -> None:
        """Push live-computed attributes to the switch when they change.

        The switch entity only writes state on SIGNAL_REMINDER_UPDATE, and
        until now the only dispatchers were event paths (prompt, done,
        dismiss, snooze, config change). Everything the switch computes fresh
        on each read — urgency, status, summary, days_until_due, accumulator
        progress — therefore sat frozen in the state machine between events.
        Accumulator reminders were the visible casualty: the source climbs on
        its own schedule but the dashboard's progress bar and percentage only
        moved when something happened to the reminder. Due DETECTION was never
        affected (_is_scheduled reads the source directly), only the display.

        Dispatch is gated on a fingerprint so an unchanged reminder does not
        write state every minute.
        """
        fingerprint = (
            round(self.urgency, 3),
            self.status,
            self.summary,
            self.days_until_due,
            (d.isoformat() if (d := self.next_due_date) else None),
            tuple(sorted(self.condition_status().items())),
        )
        if fingerprint == self._display_fingerprint:
            return
        self._display_fingerprint = fingerprint
        async_dispatcher_send(self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id))

    async def _on_timer_tick(self, now: datetime) -> None:
        """Handle timer tick (runs every minute)."""
        # Ahead of every gate below: a disabled reminder, a reminder muted by
        # the master switch, and a reminder whose tick is already in flight all
        # still need their displayed progress to stay current. Guarded: a
        # display bug must never cost a prompt.
        try:
            self._refresh_display()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Display refresh failed for %s", self.name)

        # Disabled, or muted by the master switch: nothing fires. The day
        # marker still advances, so re-enabling after a vacation does not walk
        # back over every occurrence that passed while it was deliberately off.
        if not self._enabled or not self.hass.data.get(DOMAIN, {}).get(
            "hub", {}
        ).get("master_enabled", True):
            today = dt_util.as_local(now).date().isoformat()
            if self._state.get(STATE_RESET_DAY) != today:
                self._state[STATE_RESET_DAY] = today
                await self._save_state()
            return

        # HA still booting: hold everything (see const.DATA_STARTUP_SETTLED).
        # Nothing is lost - a due reminder is still due on the first settled
        # tick, and lead announcements are stamped only once sent.
        if not startup_settled(self.hass):
            return

        # Serialize ticks. A presence-change catch-up can invoke this while the
        # minutely tick is mid-flight; without this both could pass _is_due
        # before last_prompt is written and double-fire (and race the counter).
        if self._tick_lock.locked():
            return
        async with self._tick_lock:
            # async_track_time_interval fires with a UTC datetime, but every gate
            # below (quiet hours, schedule_time, earliest_retry_time) compares
            # now.time() against local "HH:MM" strings. Without this the whole
            # schedule is evaluated in UTC — the cause of pre-dawn nagging.
            now = dt_util.as_local(now)

            # Reset daily state at midnight
            await self._check_daily_reset(now)

            # A condition reminder's anchor can clear between ticks; that is a
            # completion nobody reported, so catch it before the due check.
            await self._check_condition_resolved(now)

            # Pre-notifications (lead-time heads-ups) — independent of the due nag
            await self._maybe_send_lead_announcement(now)

            # Check if reminder is due for prompting
            if self._is_due(now):
                await self._handle_due_reminder(now)

    async def _check_daily_reset(self, now: datetime) -> None:
        """Reset daily counters at midnight."""
        today = now.date().isoformat()

        # Reset once per calendar day, tracked by its own marker rather than
        # last_done — otherwise a reminder that is NEVER completed never resets,
        # so its escalation/auto-skip state bleeds across midnight (a reminder
        # that auto-skipped once would go permanently silent).
        if self._state.get(STATE_RESET_DAY) != today:
            previous = self._state.get(STATE_RESET_DAY)
            # Carry FIRST, then stamp the day: if the scan raised after the
            # stamp, the next tick would see today's marker and the unfinished
            # occurrence would be dropped for good.
            try:
                self._carry_unfinished_occurrence(previous, now.date())
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Carry-forward scan failed for %s", self.name)
            self._state[STATE_RESET_DAY] = today
            self._state[STATE_RETRIES_TODAY] = 0
            self._state[STATE_ESCALATED] = False
            self._state[STATE_ESCALATIONS_TODAY] = 0
            self._state[STATE_AUTO_SKIPPED] = False
            await self._save_state()

    async def _check_condition_resolved(self, now: datetime) -> None:
        """Close out a condition reminder whose anchor cleared by itself.

        A condition reminder is due while its anchor says so, and when the
        anchor goes false the engine just stops prompting. That left two things
        wrong: the prompt already delivered stayed on the phone, and nothing
        recorded that the chore had actually been done — so the journal, the
        completion event and last_done all missed it. Filling the robot's water
        tank clears the error code that made the reminder due, and until now
        that looked identical to never having been reminded at all.

        Reads the NEED anchor only (_eval_need), never the window or _is_due:
        quiet hours, presence, the retry gate and the window_template all make
        a reminder not-askable, and none of them means resolved. Hose Down A/C
        Units was silently "resolved" at 18:00 on 2026-09-23 because its single
        template ended `and 10 <= now().hour < 18` — the clock closing the
        window read exactly like the chore being done.

        The need must read definitively false — every entity it referenced
        available, no render error — and stay false for RESOLVE_CONFIRM, so a
        sensor dropping out or flapping for a moment cannot close a chore.
        """
        if self.schedule_type != "condition":
            return
        if not self._state.get(STATE_PROMPT_OPEN):
            self._resolve_seen_at = None
            return  # never asked, so there is nothing to close
        today = now.date().isoformat()
        if self._state.get(STATE_LAST_DONE) == today:
            return  # already closed by an answer
        if self._eval_need() is not False:
            self._resolve_seen_at = None
            return  # still needed, or unknowable right now
        if self._resolve_seen_at is None:
            self._resolve_seen_at = now
        if now - self._resolve_seen_at < RESOLVE_CONFIRM:
            return
        self._resolve_seen_at = None

        _LOGGER.info("%s resolved on its own — recording the completion", self.name)
        self._state[STATE_LAST_DONE] = today
        self._state[STATE_LAST_COMPLETED] = today
        self._state[STATE_RETRIES_TODAY] = 0
        self._state[STATE_ESCALATED] = False
        self._state[STATE_ESCALATIONS_TODAY] = 0
        self._state[STATE_AUTO_SKIPPED] = False
        self._state[STATE_SNOOZE_UNTIL] = None
        self._answer_gen += 1

        # Re-anchor an accumulator exactly as a manual completion would. The
        # source has already dropped — that is WHY the anchor cleared — and
        # keeping the old baseline would misreport progress from here on.
        if self.condition_mode == "accumulator" and self.accum_reset_on_done:
            cur = self._read_numeric(self.accum_source)
            if cur is not None:
                self._state[STATE_ACCUM_BASELINE] = cur

        await self._retract_prompt()
        await self._save_state()
        await self._record_journal("resolved", source="auto")
        # Never silent: a wrong self-resolve used to cost a whole cycle with
        # nothing to show for it but a journal line nobody reads.
        self._notify_resolved()

        # on_complete is deliberately NOT run. It exists to CAUSE the
        # resolution — press the reset button, zero the counter — so firing it
        # once the anchor has already cleared would repeat a side effect that
        # has plainly happened.
        self.hass.bus.async_fire(
            EVENT_COMPLETED,
            {"entry_id": self.entry_id, "name": self.name, "auto_resolved": True},
        )
        async_dispatcher_send(self.hass, SIGNAL_REMINDERS_UPDATED)
        async_dispatcher_send(
            self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
        )

    def _carry_unfinished_occurrence(self, previous: str | None, today: date) -> None:
        """Mark an occurrence that ended unanswered as still outstanding.

        Without this a scheduled reminder that is never answered is silently
        lost: _is_due stops firing once the day rolls over, and _is_scheduled
        matches recurring patterns on the occurrence's own date only — so an
        unanswered Sunday reminder waits for the NEXT Sunday instead of coming
        back on Monday.

        Only the never-closed case is carried. done and skip both close the
        occurrence by writing last_done for that date, so the scan steps over
        them. _auto_skip writes last_done too, but sets the marker itself:
        "stopped nagging for today" and "the chore is still outstanding" are
        different claims, and only the first is what escalation exhaustion
        established.

        Condition reminders are excluded — their anchor stays true and re-arms
        them daily on its own, so a marker would be redundant. The explicit
        guard below is belt-and-braces: _date_matches_schedule already returns
        False for them, so the scan could not set a marker regardless.
        """
        if self.schedule_type == "condition":
            return
        if self._state.get(STATE_CARRY_FROM):
            return  # already carrying an older occurrence — it stays the anchor
        if not previous:
            return  # first run for this reminder; no history to look back over
        try:
            start = date.fromisoformat(previous)
        except (TypeError, ValueError):
            return

        # Walk every day since the last reset rather than just yesterday, so a
        # multi-day gap (HA down, a long absence) still finds the occurrence it
        # stepped over. Bounded so a stale marker can't spin the tick.
        last_done = self._state.get(STATE_LAST_DONE)
        last_prompt_day = None
        if lp := self._state.get(STATE_LAST_PROMPT):
            try:
                last_prompt_day = dt_util.as_local(datetime.fromisoformat(lp)).date()
            except (TypeError, ValueError):
                last_prompt_day = None
        for offset in range(max(min((today - start).days, 366), 0)):
            d = start + timedelta(days=offset)
            if not self._date_matches_schedule(d):
                continue
            if last_done == d.isoformat():
                continue  # closed out that day (marked done, or skipped)
            # until_done=False lets an ASKED occurrence lapse at midnight. One
            # that was never asked at all — schedule time inside quiet hours,
            # HA down, nobody home — is carried regardless: nobody chose to
            # let it go.
            asked = last_prompt_day is not None and last_prompt_day >= d
            if not self.until_done and asked:
                continue
            self._state[STATE_CARRY_FROM] = d.isoformat()
            _LOGGER.info(
                "Carrying unfinished occurrence for %s forward from %s",
                self.name,
                d.isoformat(),
            )
            return

    def _is_due(self, now: datetime) -> bool:
        """Check if reminder is currently due for prompting."""
        today = now.date().isoformat()
        
        # Already done today, or gave up (auto-skipped) for today. Both clear at
        # the next day boundary via _check_daily_reset.
        if self._state[STATE_LAST_DONE] == today or self._state[STATE_AUTO_SKIPPED]:
            return False

        # Snoozed — suppressed until the snooze expires.
        snooze = self._snooze_phase(now)
        if snooze == "active":
            return False

        # Check basic schedule
        if not self._is_scheduled(now):
            return False
        
        # Blocked by quiet hours?
        if self._in_quiet_hours(now):
            return False
        
        # Blocked by presence?
        if not self._presence_satisfied():
            return False
        
        # Retry gate — except for a snooze that has run out. The snooze WAS the
        # wait; holding it behind the nag gap picked at the previous prompt
        # turned a 10-minute snooze into a two-hour one.
        if snooze != "expired" and not self._retry_ready(now):
            return False
        
        return True

    def _snooze_phase(self, now: datetime) -> str | None:
        """'active' while a snooze holds, 'expired' once it has run out but the
        reminder has not been asked again yet, None when there is no snooze.

        An expired snooze is kept (not cleared on expiry) until the next prompt
        goes out, so it can keep the occurrence alive across midnight and past
        the time-of-day gate — see _is_scheduled.
        """
        raw = self._state.get(STATE_SNOOZE_UNTIL)
        if not raw:
            return None
        parsed = dt_util.parse_datetime(raw)
        if parsed is None:
            return None
        return "active" if now < dt_util.as_local(parsed) else "expired"

    def _is_scheduled(self, now: datetime) -> bool:
        """Check if current time matches the schedule."""
        # Condition-based reminders are due whenever their anchor is satisfied
        # (no time-of-day gate). The anchor is a template, an accumulator, or a
        # threshold depending on condition_mode.
        if self.schedule_type == "condition":
            return self._eval_condition()

        # Already-overdue work skips the time-of-day gate below. A snooze that
        # ran out, or an occurrence carried from an earlier day, is late
        # already; holding it until today's schedule time again only made it
        # later — and a schedule time inside a quiet window that runs past
        # midnight could never be reached at all. Quiet hours, presence and the
        # retry gate still apply; they live in _is_due, not here.
        if self._snooze_phase(now) == "expired":
            return True
        if self._state.get(STATE_CARRY_FROM):
            return True

        # A one-off reschedule overrides the normal pattern for this occurrence:
        # due on/after the target date, then cleared on completion. A target
        # already in the past is overdue and skips the time gate too.
        resched = self._state.get(STATE_RESCHEDULE_DATE)
        resched_target = None
        if resched:
            try:
                resched_target = date.fromisoformat(resched)
            except (TypeError, ValueError):
                resched_target = None
            if resched_target is not None and now.date() > resched_target:
                return True

        # Parse schedule time
        hour, minute = _time_parts(self.schedule_time, (9, 0))
        schedule_time = dt_time(hour, minute)
        
        # Must be past the scheduled time today
        if now.time() < schedule_time:
            return False

        if resched_target is not None:
            return now.date() >= resched_target

        # Check schedule type
        if self.schedule_type == "daily":
            return True

        elif self.schedule_type == "interval":
            return self._date_matches_interval(now.date())

        elif self.schedule_type == "repeating":
            return self._date_matches_repeating(now.date())

        elif self.schedule_type == "weekly":
            if not self.schedule_days:
                return True
            today_key = WEEKDAYS[now.weekday()]
            return today_key in self.schedule_days
        
        elif self.schedule_type == "monthly":
            return self._is_scheduled_monthly(now)

        elif self.schedule_type == "yearly":
            return self._date_matches_schedule(now.date())

        elif self.schedule_type == "once":
            if not self.once_date:
                return False
            try:
                target = date.fromisoformat(self.once_date)
            except (TypeError, ValueError):
                return False
            # Due on or after the target date (time-of-day gate already applied).
            return now.date() >= target
        
        return False

    def _is_scheduled_monthly(self, now: datetime) -> bool:
        """Check if current date matches monthly schedule.

        Delegates to the guarded _date_matches_monthly so live scheduling and
        the display path share one implementation (and both survive a
        half-configured week-pattern instead of crashing the tick).
        """
        return self._date_matches_monthly(now.date())

    def _date_matches_schedule(self, d: date) -> bool:
        """Whether the given date matches this reminder's recurrence."""
        if self.schedule_type == "daily":
            return True
        if self.schedule_type == "interval":
            return self._date_matches_interval(d)
        if self.schedule_type == "repeating":
            return self._date_matches_repeating(d)
        if self.schedule_type == "weekly":
            if not self.schedule_days:
                return True
            return WEEKDAYS[d.weekday()] in self.schedule_days
        if self.schedule_type == "monthly":
            return self._date_matches_monthly(d)
        if self.schedule_type == "yearly":
            if not self.anniversary_date:
                return False
            try:
                a = date.fromisoformat(self.anniversary_date)
            except (TypeError, ValueError):
                return False
            # Feb-29 anniversaries fall back to Feb 28 in non-leap years so they
            # still fire every year instead of only 1 year in 4.
            if (a.month, a.day) == (2, 29) and not calendar.isleap(d.year):
                return (d.month, d.day) == (2, 28)
            return (d.month, d.day) == (a.month, a.day)
        if self.schedule_type == "once":
            return self.once_date == d.isoformat()
        return False

    def _date_matches_interval(self, d: date) -> bool:
        """Whether a date is on the 'every N units' cadence from the anchor."""
        if not self.interval_anchor:
            return False
        try:
            anchor = date.fromisoformat(self.interval_anchor)
        except (TypeError, ValueError):
            return False
        if d < anchor:
            return False
        n = max(int(self.interval_every or 1), 1)
        unit = self.interval_unit or "months"
        if unit == "days":
            return (d - anchor).days % n == 0
        if unit == "weeks":
            return (d - anchor).days % (n * 7) == 0
        if unit == "months":
            months = (d.year - anchor.year) * 12 + (d.month - anchor.month)
            if months < 0 or months % n != 0:
                return False
            last_day = calendar.monthrange(d.year, d.month)[1]
            return d.day == min(anchor.day, last_day)
        if unit == "years":
            years = d.year - anchor.year
            if years < 0 or years % n != 0:
                return False
            if (anchor.month, anchor.day) == (2, 29) and not calendar.isleap(d.year):
                return (d.month, d.day) == (2, 28)
            return (d.month, d.day) == (anchor.month, anchor.day)
        return False

    def _date_matches_repeating(self, d: date) -> bool:
        """Unified recurrence: 'every N units' from an anchor, with per-unit detail.

        - days:   every N days from the anchor.
        - weeks:  on the selected weekdays (default = anchor's weekday), in weeks
                  that are N-aligned with the anchor's week.
        - months: on a day-of-month (default = anchor's day) or a week-pattern
                  (e.g. 1st & 3rd Wednesday), in months N-aligned with the anchor.
        - years:  on the anchor's month/day, every N years.
        """
        if not self.interval_anchor:
            return False
        try:
            anchor = date.fromisoformat(self.interval_anchor)
        except (TypeError, ValueError):
            return False
        if d < anchor:
            return False
        n = max(int(self.interval_every or 1), 1)
        unit = self.interval_unit or "months"
        if unit == "days":
            return (d - anchor).days % n == 0
        if unit == "weeks":
            days = self.schedule_days or [WEEKDAYS[anchor.weekday()]]
            if WEEKDAYS[d.weekday()] not in days:
                return False
            d_wk = d - timedelta(days=d.weekday())
            a_wk = anchor - timedelta(days=anchor.weekday())
            return ((d_wk - a_wk).days // 7) % n == 0
        if unit == "months":
            months = (d.year - anchor.year) * 12 + (d.month - anchor.month)
            if months < 0 or months % n != 0:
                return False
            if self.schedule_monthly_type == "week_pattern":
                try:
                    wd = WEEKDAYS.index(self.schedule_monthly_weekday)
                except (ValueError, TypeError):
                    return False
                weeks = self.schedule_monthly_week
                if isinstance(weeks, str):
                    weeks = [weeks]
                return any(self._matches_week_pattern(d, wk, wd) for wk in (weeks or []))
            day = self.schedule_monthly_day or anchor.day
            last = calendar.monthrange(d.year, d.month)[1]
            return d.day == min(int(day), last)
        if unit == "years":
            years = d.year - anchor.year
            if years < 0 or years % n != 0:
                return False
            if (anchor.month, anchor.day) == (2, 29) and not calendar.isleap(d.year):
                return (d.month, d.day) == (2, 28)
            return (d.month, d.day) == (anchor.month, anchor.day)
        return False

    def _matches_week_pattern(self, d: date, week: str, target_weekday: int) -> bool:
        """Whether d is the <week> <weekday> of its month (e.g. first Wednesday)."""
        weeks_with_day = [
            w for w in calendar.monthcalendar(d.year, d.month)
            if w[target_weekday] != 0
        ]
        if not weeks_with_day:
            return False
        if week == "last":
            return d.day == weeks_with_day[-1][target_weekday]
        try:
            idx = MONTHLY_WEEKS.index(week)
        except (ValueError, TypeError):
            return False
        if idx >= len(weeks_with_day):
            return False
        return d.day == weeks_with_day[idx][target_weekday]

    def _date_matches_monthly(self, d: date) -> bool:
        """Whether a date matches the monthly schedule (day or week-pattern)."""
        if self.schedule_monthly_type == "day":
            if not self.schedule_monthly_day:
                return False
            # Clamp to the month's length so "day 31" still fires in short
            # months (on the last day) instead of being silently skipped.
            last_day = calendar.monthrange(d.year, d.month)[1]
            return d.day == min(self.schedule_monthly_day, last_day)
        if self.schedule_monthly_type == "week_pattern":
            try:
                target_weekday = WEEKDAYS.index(self.schedule_monthly_weekday)
            except (ValueError, TypeError):
                return False
            # schedule_monthly_week may be a single week or a list (e.g. 1st & 3rd).
            weeks = self.schedule_monthly_week
            if isinstance(weeks, str):
                weeks = [weeks]
            return any(
                self._matches_week_pattern(d, wk, target_weekday)
                for wk in (weeks or [])
            )
        return False

    @property
    def next_due_date(self) -> date | None:
        """The next date this reminder is due (for display), or None."""
        if self.schedule_type == "condition":
            return None  # no calendar date — driven by a template
        today = dt_util.now().date()
        done_today = self._state.get(STATE_LAST_DONE) == today.isoformat()
        # A pending reschedule wins (until completed).
        resched = self._state.get(STATE_RESCHEDULE_DATE)
        if resched and not done_today:
            try:
                return date.fromisoformat(resched)
            except (TypeError, ValueError):
                pass
        # A carried occurrence is the real due date. Without this the dashboard
        # would advertise the next pattern date ("due in 5 days") while the
        # reminder is actively prompting for the overdue one.
        carry = self._state.get(STATE_CARRY_FROM)
        if carry and not done_today:
            try:
                return date.fromisoformat(carry)
            except (TypeError, ValueError):
                pass
        if self.schedule_type == "once":
            if not self.once_date:
                return None
            try:
                return date.fromisoformat(self.once_date)
            except (TypeError, ValueError):
                return None
        # Recurring: scan forward for the next matching date (wide enough for
        # multi-year intervals, e.g. "every 3 years").
        for offset in range(0, 366 * 5):
            d = today + timedelta(days=offset)
            if self._date_matches_schedule(d):
                if offset == 0 and done_today:
                    continue
                return d
        return None

    @property
    def urgency(self) -> float:
        """A continuous rank: 0=fresh, ~1.0=just due, >1.0=overdue; -1 disabled.

        - accumulator: accumulated / limit.
        - template/threshold condition: 1.0 when due, else 0.0.
        - date-based: ramps to 1.0 across the lead window, then overdue past due.
        """
        if not self._enabled:
            return -1.0
        if self._state.get(STATE_LAST_DONE) == dt_util.now().date().isoformat():
            return 0.0
        if self.schedule_type == "condition":
            if self.condition_mode == "accumulator":
                cur = self._read_numeric(self.accum_source)
                limit = self._read_numeric_config(self.accum_limit)
                if cur is None or not limit:
                    return 0.0
                base = self._state.get(STATE_ACCUM_BASELINE)
                acc = cur - base if (self.accum_reset_on_done and base is not None) else cur
                return max(acc / limit, 0.0)
            # Needed counts as due on the dashboard even outside the window.
            return 1.0 if self._eval_need() is True else 0.0
        nd = self.next_due_date
        if nd is None:
            return 0.0
        days_until = (nd - dt_util.now().date()).days
        if days_until <= 0:
            return 1.0 + min(-days_until, 60) * 0.1  # overdue ramp, capped
        lead = max(max(self.lead_times), 1) if self.lead_times else 1
        return max(0.0, 1.0 - days_until / lead)

    @property
    def status(self) -> str:
        """A 4-state ladder for display: disabled | ok | due_soon | overdue | triggered."""
        if not self._enabled:
            return "disabled"
        if self._state.get(STATE_LAST_DONE) == dt_util.now().date().isoformat():
            return "ok"
        u = self.urgency
        if u >= 1.0:
            return "triggered" if self._state.get(STATE_ESCALATED) else "overdue"
        if u >= 0.8:
            return "due_soon"
        return "ok"

    @property
    def days_until_due(self) -> int:
        """Days until next due (0 if due/overdue). No-date reminders
        (condition/accumulator) report 0 when actionable, else a large number —
        so a 'due within N days' filter includes them only when they matter."""
        if not self._enabled:
            return 99999
        nd = self.next_due_date
        if nd is not None:
            return max((nd - dt_util.now().date()).days, 0)
        return 0 if self.status in ("due_soon", "overdue", "triggered") else 99999

    @property
    def is_snoozed(self) -> bool:
        """Whether the reminder is currently snoozed."""
        su = self._state.get(STATE_SNOOZE_UNTIL)
        if not su:
            return False
        parsed = dt_util.parse_datetime(su)
        return bool(parsed and dt_util.now() < dt_util.as_local(parsed))

    @property
    def summary(self) -> str:
        """A short human status line for the sensor / dashboard."""
        if not self._enabled:
            return "Disabled"
        if self.schedule_type == "condition" and self.condition_mode == "accumulator":
            cs = self.condition_status()
            pct = cs.get("accumulator_progress_pct")
            rem = cs.get("accumulator_remaining")
            if pct is not None:
                return f"{pct:.0f}% used" + (f", {rem} to go" if rem is not None else "")
        st = self.status
        nd = self.next_due_date
        if st in ("triggered", "overdue"):
            if nd:
                d = (dt_util.now().date() - nd).days
                return f"Overdue {d}d" if d > 0 else "Due today"
            return "Due now"
        if nd:
            d = (nd - dt_util.now().date()).days
            if d <= 0:
                return "Due today"
            if d == 1:
                return "Due tomorrow"
            return f"Due in {d}d"
        return "OK"

    def _template_extras(self) -> dict[str, Any]:
        """Variables every template this reminder renders can read.

        `days_since_done` (int; a large number if never done) and `last_done`
        (ISO date string or None) let a condition combine an interval with a
        state check, e.g. `{{ days_since_done >= 7 and temp > 55 }}`. The
        prompt renders against the same names so a message can quote the
        figure its condition just decided on.
        """
        # Only a real completion counts. last_done is also written by skip,
        # auto-skip and the daily "stop nagging" paths; reading it here meant a
        # skipped day restarted an interval chore's whole clock.
        last_done = self._state.get(STATE_LAST_COMPLETED)
        days_since = 99999
        if last_done:
            try:
                days_since = (dt_util.now().date() - date.fromisoformat(last_done)).days
            except (TypeError, ValueError):
                days_since = 99999
        return {"days_since_done": days_since, "last_done": last_done}

    @staticmethod
    def _truthy(res: Any) -> bool:
        if isinstance(res, bool):
            return res
        return str(res).strip().lower() in ("true", "on", "yes", "1")

    def _render_tri(self, source: str, label: str) -> bool | None:
        """Render a condition template to True / False / None (unknowable).

        None when the render raised, or when it came out False while any entity
        it read was unavailable, unknown or missing — a `|float(100)` default
        lands on "not due" by design, and that must never be mistaken for the
        chore being done. A True result stands even with a dark entity: the
        template author's defaults decided it, and a false alarm is visible
        where a false completion is not.
        """
        try:
            info = Template(source, self.hass).async_render_to_info(
                self._template_extras()
            )
            res = info.result()
        except Exception as e:  # noqa: BLE001
            self._report_template_error(label, e)
            return None
        self._tmpl_warned = False
        value = self._truthy(res)
        if value:
            return True
        for entity_id in getattr(info, "entities", ()) or ():
            st = self.hass.states.get(entity_id)
            if st is None or st.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return None
        return False

    def _report_template_error(self, label: str, err: Exception) -> None:
        """Make a broken template loud, once.

        A template that raises reads as "not due" forever; the A/C rinse
        reminder died exactly this quietly once already. A persistent
        notification is the one surface someone will actually see.
        """
        if self._tmpl_warned:
            return
        self._tmpl_warned = True
        _LOGGER.warning("%s error for %s: %s", label, self.name, err)
        if self._render_err_notified:
            return
        self._render_err_notified = True
        try:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": f"Reminder template broken: {self.name}",
                        "message": (
                            f"The {label} for **{self.name}** failed to render, so "
                            f"the reminder cannot tell whether it is due:\n\n`{err}`"
                        ),
                        "notification_id": f"ar_template_{self.entry_id}",
                    },
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def _eval_need(self) -> bool | None:
        """Is the chore needed? True / False / None when it cannot be known.

        This is the ONLY anchor allowed to close a reminder on its own (see
        _check_condition_resolved), so it answers None rather than False
        whenever its inputs are dark.
        """
        if self.condition_mode == "accumulator":
            return self._eval_accumulator()
        if self.condition_mode == "threshold":
            return self._eval_threshold()
        if not self.due_template:
            return False
        return self._render_tri(self.due_template, "due_template")

    def _eval_window(self) -> bool:
        """Is now a good time to ask? Fails OPEN.

        A broken or dark window must not mute a chore that is needed — at worst
        it gets asked at an awkward moment, which someone will notice and fix.
        """
        if not self.window_template:
            return True
        return self._render_tri(self.window_template, "window_template") is not False

    def _eval_condition(self) -> bool:
        """Should a condition reminder be asking right now?"""
        return self._eval_need() is True and self._eval_window()

    def _read_numeric(self, entity_id: str | None) -> float | None:
        """Read an entity's numeric state, or None if missing/non-numeric."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, None, ""):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _eval_accumulator(self) -> bool:
        """Due when a monotonic source has climbed `limit` since the last done.

        `reset_on_done` True (default): the source is a lifetime/monotonic value;
        a baseline is captured at each completion and due fires when
        `current - baseline >= limit`. A missing baseline is seeded to the
        current value, so a fresh reminder starts counting from now rather than
        firing immediately.

        `reset_on_done` False: the source resets itself on completion (e.g. an
        external automation zeroes it), so due is simply `current >= limit`.
        """
        limit = self._read_numeric_config(self.accum_limit)
        cur = self._read_numeric(self.accum_source)
        if limit is None or cur is None:
            if cur is None and not self._accum_warned:
                _LOGGER.warning(
                    "accumulator source %s unavailable for %s",
                    self.accum_source, self.name,
                )
                self._accum_warned = True
            return None
        self._accum_warned = False
        if not self.accum_reset_on_done:
            return cur >= limit
        base = self._state.get(STATE_ACCUM_BASELINE)
        # Seed on first evaluation so a fresh reminder counts from now; apply a
        # re-anchor deferred from a completion made while the source was dark;
        # and follow a source that went BACKWARDS (counter zeroed by hand,
        # replaced device) — otherwise current - baseline sits negative and the
        # reminder stays quiet for a whole extra limit.
        if base is None or self._state.get(STATE_ACCUM_REANCHOR) or cur < base:
            if base is not None and cur < base and not self._state.get(STATE_ACCUM_REANCHOR):
                _LOGGER.info(
                    "Accumulator source for %s went backwards (%s < %s) — re-anchoring",
                    self.name, cur, base,
                )
            self._state[STATE_ACCUM_BASELINE] = cur
            self._state[STATE_ACCUM_REANCHOR] = False
            self.hass.async_create_task(self._save_state())
            return False
        return (cur - base) >= limit

    def _eval_threshold(self) -> bool:
        """Due when a live sensor crosses `below`/`above`, with hysteresis.

        The latch is persisted in the Store (STATE_THRESH_LATCHED) so a reload
        mid-band neither drops a due reminder nor "resolves" it.
        """
        val = self._read_numeric(self.threshold_entity)
        if val is None:
            # Keep prompting on a latch that was already set; never resolve on it.
            return True if self._thresh_latched else None
        before = self._thresh_latched
        below = self._read_numeric_config(self.threshold_below)
        above = self._read_numeric_config(self.threshold_above)
        hyst = float(self.threshold_hysteresis or 0)
        if below is not None:
            if self._thresh_latched:
                if val >= below + hyst:
                    self._thresh_latched = False
            elif val <= below:
                self._thresh_latched = True
        elif above is not None:
            if self._thresh_latched:
                if val <= above - hyst:
                    self._thresh_latched = False
            elif val >= above:
                self._thresh_latched = True
        if self._thresh_latched != before:
            # Persisted: an in-memory latch reset on every hub reload, and a
            # value sitting inside the hysteresis band then read as "cleared".
            self._state[STATE_THRESH_LATCHED] = self._thresh_latched
            self.hass.async_create_task(self._save_state())
        return self._thresh_latched

    @staticmethod
    def _read_numeric_config(value: Any) -> float | None:
        """Coerce a config number (which may arrive as str) to float, or None."""
        if value in (None, ""):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def condition_status(self) -> dict[str, Any]:
        """Progress/state attributes for the switch entity (condition modes)."""
        if self.schedule_type != "condition":
            return {}
        out: dict[str, Any] = {"condition_mode": self.condition_mode}
        # Auditable from Developer Tools: which half is holding it back.
        out["needed"] = self._eval_need()
        if self.window_template:
            out["window_open"] = self._eval_window()
        if self.condition_mode == "accumulator":
            cur = self._read_numeric(self.accum_source)
            limit = self._read_numeric_config(self.accum_limit)
            base = self._state.get(STATE_ACCUM_BASELINE)
            if self.accum_reset_on_done and base is not None:
                accumulated = None if cur is None else cur - base
            else:
                accumulated = cur
            out["accumulator_source"] = self.accum_source
            out["accumulator_current"] = cur
            out["accumulator_baseline"] = base
            out["accumulator_limit"] = limit
            out["accumulator_accumulated"] = (
                None if accumulated is None else round(accumulated, 2)
            )
            if accumulated is not None and limit:
                out["accumulator_remaining"] = round(max(limit - accumulated, 0), 2)
                out["accumulator_progress_pct"] = round(
                    min(max(accumulated / limit * 100, 0), 100), 1
                )
        elif self.condition_mode == "threshold":
            out["threshold_entity"] = self.threshold_entity
            out["threshold_value"] = self._read_numeric(self.threshold_entity)
            out["threshold_below"] = self._read_numeric_config(self.threshold_below)
            out["threshold_above"] = self._read_numeric_config(self.threshold_above)
        return out

    def is_condition_due(self) -> bool:
        """Whether a condition reminder is currently due (for the to-do list)."""
        return self.schedule_type == "condition" and self._eval_need() is True

    def _in_quiet_hours(self, now: datetime) -> bool:
        """Check if current time is in quiet hours."""
        if not self.quiet_start or not self.quiet_end:
            return False
        
        start_time = dt_time(*_time_parts(self.quiet_start))
        end_time = dt_time(*_time_parts(self.quiet_end))
        current_time = now.time()

        # Equal bounds would otherwise mean a 24-hour mute — treat as "no quiet".
        if start_time == end_time:
            return False

        # Handle quiet hours that wrap midnight
        if end_time > start_time:
            return start_time <= current_time < end_time
        else:
            return current_time >= start_time or current_time < end_time

    def _presence_satisfied(self) -> bool:
        """Check if presence requirements are satisfied."""
        if not self.presence_sensors:
            return True

        # Only consider sensors that are actually reporting. If a presence
        # integration is down (all unavailable/unknown/missing) we must NOT
        # silently suppress the reminder — fail open so it still prompts.
        valid = [
            s
            for e in self.presence_sensors
            if (s := self.hass.states.get(e))
            and s.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        ]
        if not valid:
            return True

        # At least one person home
        return any(s.state == STATE_ON for s in valid)

    def _retry_ready(self, now: datetime) -> bool:
        """Check if enough time has passed for retry."""
        last_prompt = self._state[STATE_LAST_PROMPT]
        if not last_prompt:
            return True
        
        last_time = datetime.fromisoformat(last_prompt)
        elapsed = (now - last_time).total_seconds() / 60
        
        # Adaptive jittered gap picked at the last prompt (compresses toward quiet
        # hours); fall back to the fixed retry/escalation interval if unset.
        interval = self._state.get(STATE_NEXT_NAG_MINUTES)
        if not interval:
            interval = (
                self.escalation_interval
                if self._state[STATE_ESCALATED]
                else self.retry_interval
            )

        return elapsed >= interval

    def _minutes_until_quiet(self, now: datetime) -> float | None:
        """Minutes from now until the next quiet-hours start, or None if unset."""
        if not self.quiet_start:
            return None
        h, m = _time_parts(self.quiet_start)
        qs = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if qs <= now:
            qs += timedelta(days=1)
        return (qs - now).total_seconds() / 60

    def _compute_nag_gap(self, now: datetime) -> float:
        """Adaptive, jittered minutes until the next nag.

        Far from the quiet-hours cutoff the gap is a randomized ~1-2h; as the
        cutoff nears it shrinks toward the floor (a final flurry), never closer
        than MIN or wider than MAX. With no quiet hours set it is a plain
        jittered MIN..MAX.
        """
        remaining = self._minutes_until_quiet(now)
        if not remaining or remaining <= 0:
            return random.uniform(self.nag_min_gap, self.nag_max_gap)
        target = remaining * self.nag_fraction
        jittered = target * random.uniform(1 - DEFAULT_NAG_JITTER, 1 + DEFAULT_NAG_JITTER)
        return max(self.nag_min_gap, min(self.nag_max_gap, jittered))

    @staticmethod
    def _humanize_duration(td: timedelta) -> str:
        """Speakable duration, e.g. 'an hour', '2 hours', '30 minutes'."""
        mins = int(td.total_seconds() // 60)
        if mins < 60:
            return "a minute" if mins == 1 else f"{mins} minutes"
        hours = mins / 60
        if abs(hours - round(hours)) < 0.1:
            h = round(hours)
            return "an hour" if h == 1 else f"{h} hours"
        return f"{hours:.1f} hours"

    def _humanize_date(self, iso_date: str) -> str:
        """Speakable date, e.g. 'today', 'tomorrow', 'Friday', 'July 31'."""
        try:
            d = date.fromisoformat(iso_date)
        except (TypeError, ValueError):
            return iso_date
        delta = (d - dt_util.now().date()).days
        if delta == 0:
            return "today"
        if delta == 1:
            return "tomorrow"
        if 2 <= delta <= 6:
            return d.strftime("%A")
        if 7 <= delta <= 13:
            return "next " + d.strftime("%A")
        return f"{d.strftime('%B')} {d.day}"

    def _past_earliest_retry_time(self, now: datetime) -> bool:
        """Check if we're past the earliest retry time for a new day."""
        earliest = dt_time(*_time_parts(self.earliest_retry_time, (10, 0)))
        return now.time() >= earliest

    # ────────────────────────────────────────────────────────────────────────────
    # Due Reminder Handling
    # ────────────────────────────────────────────────────────────────────────────

    async def _handle_due_reminder(self, now: datetime) -> None:
        """Handle a reminder that is due for prompting."""
        # Non-nagging reminders: one announce at due, then auto-complete
        # (no retry/escalation, nothing to acknowledge).
        if not self.nag:
            await self._send_announcement(now, offset=0)
            self._state[STATE_LAST_DONE] = now.date().isoformat()
            self._state[STATE_CARRY_FROM] = None
            self._state[STATE_RESCHEDULE_DATE] = None
            self._state[STATE_SNOOZE_UNTIL] = None
            await self._save_state()
            async_dispatcher_send(
                self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
            )
            async_dispatcher_send(self.hass, SIGNAL_REMINDERS_UPDATED)
            # A one-time announce is finished after it fires — remove it so it
            # doesn't re-announce every following day.
            if self.schedule_type == "once":
                self._self_remove()
            return

        retries = self._state[STATE_RETRIES_TODAY]
        escalations = self._state[STATE_ESCALATIONS_TODAY]
        
        # Check if we should escalate
        if retries >= self.max_retries and not self._state[STATE_ESCALATED]:
            self._state[STATE_ESCALATED] = True
            _LOGGER.info("Reminder %s entering escalation mode", self.name)
        
        # Check if we hit max escalations. Mandatory reminders never give up —
        # they keep prompting until actually completed.
        if (
            self._state[STATE_ESCALATED]
            and escalations >= self.max_escalations
            and not self.mandatory
        ):
            _LOGGER.info("Reminder %s reached max escalations, auto-skipping", self.name)
            await self._auto_skip()
            return
        
        # Send the prompt
        await self._send_prompt(now)

    async def _maybe_send_lead_announcement(self, now: datetime) -> None:
        """Fire one informational heads-up if today is a lead-time day."""
        if not self.lead_times:
            return
        today = now.date()
        if self._state.get(STATE_LAST_LEAD_DATE) == today.isoformat():
            return
        try:
            hour, minute = _time_parts(self.schedule_time, (9, 0))
        except (ValueError, AttributeError):
            hour, minute = 9, 0
        if now.time() < dt_time(hour, minute):
            return
        if self._in_quiet_hours(now) or not self._presence_satisfied():
            return
        for offset in sorted((o for o in self.lead_times if o and o > 0), reverse=True):
            if self._date_matches_schedule(today + timedelta(days=offset)):
                await self._send_announcement(now, offset=offset)
                self._state[STATE_LAST_LEAD_DATE] = today.isoformat()
                await self._save_state()
                async_dispatcher_send(
                    self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
                )
                return

    def _humanize_offset(self, offset: int) -> str:
        """Human phrase for a lead-time offset in days."""
        if offset <= 0:
            return "today"
        if offset == 1:
            return "tomorrow"
        if offset == 7:
            return "in a week"
        if offset == 14:
            return "in two weeks"
        if offset in (30, 31):
            return "in a month"
        if offset % 7 == 0:
            return f"in {offset // 7} weeks"
        return f"in {offset} days"

    def _yearly_age(self, now: datetime) -> int | None:
        """Age at the next anniversary (yearly reminders with a birth year)."""
        if self.schedule_type != "yearly" or not self.anniversary_date:
            return None
        try:
            a = date.fromisoformat(self.anniversary_date)
        except (TypeError, ValueError):
            return None
        today = now.date()
        year = today.year if (a.month, a.day) >= (today.month, today.day) else today.year + 1
        return year - a.year

    async def _send_announcement(self, now: datetime, offset: int = 0) -> None:
        """Send one informational (non-actionable) announcement.

        offset > 0 → a lead-time heads-up; offset 0 → the due-day announce for a
        non-nagging reminder.
        """
        if offset > 0:
            message = f"⏰ {self.name} — {self._humanize_offset(offset)}"
        elif self.schedule_type == "yearly":
            age = self._yearly_age(now)
            message = f"🎂 {self.name} is today"
            if age is not None:
                message += f" — turning {age}"
            message += "!"
        elif self.prompt_messages:
            message = random.choice(self.prompt_messages)
        else:
            message = f"🔔 {self.name}"
        message = self._render_prompt(message)
        _LOGGER.info("Announcing for %s: %s", self.name, message)
        await self._announce(
            message, tag=f"ar_lead_{self.entry_id}" if offset > 0 else None
        )

    def _notify_detached(self, data: dict[str, Any]) -> None:
        """Start script.unified_notifications OUTSIDE the caller's script stack.

        Every reply — voice or mobile tap — is delivered by running our
        service from inside a script.unified_notifications run (through its
        loop_through_actions helper). Anything that sends a NEW notification
        from there is created in that run's context and inherits its script
        execution path, so HA counts it as nested. The nested run then dies
        the moment it needs loop_through_actions for its own answer:
        "disallowed_recursion_detected", logged as a WARNING and dropped —
        the answer simply does nothing. The skip confirmation hit this on its
        first live test; the ack path has been racing the same guard all
        along, surviving only when the parent happened to finish first.

        Starting the task in a fresh contextvars.Context detaches it. Neither
        hass.async_create_task nor async_call_later is enough — both copy the
        current context, script stack included.

        Going around hass.async_create_task costs us the strong reference it
        would have kept: asyncio only holds WEAK references to tasks, so an
        unreferenced one can be garbage-collected mid-flight and the
        notification vanishes with no error. Hold it until it finishes.
        Losing one is not self-healing everywhere — a nagging prompt comes
        back on the next tick, but acks, skip confirmations and one-shot
        announcements are sent once and never retried (the announcement paths
        stamp LAST_LEAD_DATE / LAST_DONE straight after sending).
        """
        coro = self.hass.services.async_call(
            "script", "unified_notifications", data, blocking=False
        )
        task = self.hass.loop.create_task(coro, context=contextvars.Context())
        self._pending_notifications.add(task)
        task.add_done_callback(self._pending_notifications.discard)

    def _render_prompt(self, text: str) -> str:
        """Render a user-authored message as a template, if it is one.

        A condition reminder knows exactly which entity tripped it — the
        due_template just read them all — but the message it sent could only
        ever be a fixed string, so it had to guess out loud ("check the
        robots, the rain gauge and the forecast sensor") while the engine knew
        it was one dead vacuum. Rendering the message closes that gap: it is
        written in the same expressions the condition is, against the same
        variables, and can name the culprit.

        Plain strings are returned untouched, so nothing that isn't a template
        pays for one. A broken template falls back to its own source rather
        than to silence — an odd-sounding prompt still beats a reminder that
        never arrives, which is the failure the due_template's own guard is
        also written around.

        `parse_result=False` keeps the render a string: HA otherwise coerces
        anything that looks like a number or a list into that type, and a
        message rendering to "1,6" would come back as a list.

        Whitespace is collapsed because the `{% %}` blocks a list-building
        template needs render as the newlines and indentation they sit on, and
        this text is both spoken aloud and squeezed through a 255-character
        payload.
        """
        if "{{" not in text and "{%" not in text:
            return text
        try:
            rendered = Template(text, self.hass).async_render(
                self._template_extras(), parse_result=False
            )
        except Exception as e:  # noqa: BLE001
            # Log once, not every prompt, so a broken template doesn't spam.
            if not self._prompt_tmpl_warned:
                _LOGGER.warning("prompt template error for %s: %s", self.name, e)
                self._prompt_tmpl_warned = True
            return text
        self._prompt_tmpl_warned = False
        return re.sub(r"\s+", " ", str(rendered)).strip()

    def _with_subject(self, text: str) -> str:
        """Substitute {subject} with the reminder name and make it speakable.

        Every line we put in someone's ear names what it is about — a bare
        "it's waiting on your phone" leaves you guessing which prompt, worst
        of all on voice, where there is nothing on screen to check against.
        Pair the substitution with _speech_safe here rather than at each call
        site: the name is free text, so interpolating one is exactly when an
        SSML-hostile character shows up.
        """
        return self._speech_safe(text.replace("{subject}", self.name))

    @property
    def notification_group(self) -> str:
        """iOS thread this reminder's notifications belong to.

        Every switchboard caller that does not name a group lands in the shared
        default one, so on the phone a reminder that nags eight times a day
        stacks on top of everything else that happens to be quiet — the A/C
        filter buried a birthday. A group per reminder gives each its own
        thread, so a busy one can only ever collapse onto itself.

        Derived from the name rather than the entry id: the value shows up in
        logs and traces, and REMINDER-DOGS-MONTHLY-MEDS says what it is where an
        opaque id does not. A rename simply starts a new thread, which is the
        same thing the phone does when any other notification is retitled.
        """
        slug = re.sub(r"[^A-Za-z0-9]+", "-", self.name).strip("-").upper()
        return f"REMINDER-{slug}" if slug else "REMINDERS"

    @property
    def announcement_severity(self) -> str:
        """Severity for a one-shot announcement (no answer expected).

        INFO for the general case: an announcement is informational by
        definition and has no business bypassing Do Not Disturb.

        Yearly reminders are the exception. A birthday is announced once, on
        the day, and is worthless an hour late — but at INFO the switchboard
        asks iOS for `active`, which a Focus filter or the scheduled
        notification summary is free to hold until the evening. There is no
        second chance: the announce path stamps LAST_DONE straight after
        sending and the occurrence is closed. TIME-SENSITIVE is the level that
        breaks through, and it is the honest description of a date that cannot
        be deferred.
        """
        return "TIME-SENSITIVE" if self.schedule_type == "yearly" else "INFO"

    @staticmethod
    def _speech_safe(text: str) -> str:
        """Make text safe for the Alexa Actionable Notifications skill.

        The skill hands our text back to Alexa inside an SSML document, so a
        raw & (or < >) makes that document invalid and Alexa answers "there
        was a problem with the requested skill's response" instead of
        speaking — the notification is simply lost, with no error anywhere in
        HA. Reminder NAMES are the likely source now that they are spoken
        (acks, skip confirmations, announcements): "Vacuums - Check Rollers &
        Filters" broke exactly this way. User-authored prompt messages are
        just as free-form, so sanitize at the outbound edge rather than at
        each place a name gets interpolated.

        Em dashes are normalized too: they buy nothing spoken, and the whole
        payload rides through an input_text capped at 255 characters.
        """
        for bad, good in (("&", "and"), ("—", "-"), ("<", ""), (">", ""), ('"', "")):
            text = text.replace(bad, good)
        return text

    async def _announce(self, message: str, tag: str | None = None) -> None:
        """Deliver a non-actionable announcement (prefer unified_notifications).

        `tag` defaults to the reminder's prompt tag. A lead-time heads-up passes
        its own: sharing ar_<entry_id> let "due in a week" replace a carried,
        still-unanswered prompt card on the phone — buttons and all.
        """
        message = self._speech_safe(message)
        if self._use_unified_notifications():
            data = {
                "method": "all",
                "who": "all",
                "severity": self.announcement_severity,
                "title": "🔔 Reminder",
                "message": message,
                "tag": tag or f"ar_{self.entry_id}",
                "group": self.notification_group,
                **({"voice_any_resident": True} if self.announce_when_away else {}),
            }
            if self.alexa_devices:
                data["alexa_device"] = self.alexa_devices[0]
            try:
                self._notify_detached(data)
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Announcement failed for %s: %s", self.name, e)
            return
        # Fallbacks when the script isn't present.
        if self.mobile_service:
            await self._send_mobile_announce(message)
        if self.alexa_devices:
            await self._send_alexa_announce(message, self.alexa_devices, 0.4)

    # Trailing CTAs the engine now supplies itself ("did you do it?"). Stripped
    # from the stored message so the spoken text stays factual and isn't doubled.
    _CTA_TAIL = re.compile(
        r"\s*[—–,.:-]*\s*(?:then\s+|and\s+)?(?:please\s+)?"
        r"(?:mark(?:ing)?\s+(?:it|this|that)\s+done"
        r"|say(?:ing)?\s+done(?:\s+when\s+\w+)?)\.?\s*$",
        re.IGNORECASE,
    )

    def _decorate_prompt(self, base: str) -> str:
        """Return a factual message plus a rotating "did you do it?" question.

        Strips any leftover "mark it done" / "say done" CTA the stored message
        may still carry, then appends a random question phrase (a birthday-
        specific set for birthdays).
        """
        text = (base or "").strip()
        text = self._CTA_TAIL.sub("", text).strip()
        # Tidy a dangling separator the strip may leave (e.g. "... is due —").
        text = re.sub(r"[\s—–,;:-]+$", "", text).strip()
        if text and text[-1] not in ".!?":
            text += "."
        phrases = (
            DEFAULT_BIRTHDAY_QUESTION_PHRASES
            if "birthday" in self.name.lower()
            else DEFAULT_QUESTION_PHRASES
        )
        question = random.choice(phrases)
        # Cue the yes/no reply — the actionable skill only maps Yes/No intents,
        # so a "mark it done" style answer never registers.
        parts = [p for p in (text, question, DEFAULT_RESPONSE_HINT) if p]
        return " ".join(parts)

    async def _send_prompt(self, now: datetime) -> None:
        """Send a reminder prompt."""
        # Answers arrive through services, outside the tick lock. If one lands
        # while the sends below are awaiting, the bookkeeping after them must
        # not reopen what the answer just closed.
        gen = self._answer_gen
        # Select random prompt message
        if self.prompt_messages:
            prompt = random.choice(self.prompt_messages)
        else:
            prompt = f"Did you complete: {self.name}?"
        prompt = self._render_prompt(prompt)

        # Actionable prompts ask for a Yes/No, so append a rotating question and
        # keep the stored message purely factual. Non-actionable announcements
        # (self.actionable is False) are left as-is — no response is expected.
        if self.actionable:
            prompt = self._decorate_prompt(prompt)

        _LOGGER.info(
            "Sending prompt for %s (retries=%s, escalated=%s)",
            self.name,
            self._state[STATE_RETRIES_TODAY],
            self._state[STATE_ESCALATED],
        )
        
        # Determine volume and device rotation for Alexa
        if self._state[STATE_ESCALATED] and self.alexa_devices:
            volume = self.escalation_volume
            # Rotate devices during escalation
            device_idx = self._state[STATE_ESCALATIONS_TODAY] % len(self.alexa_devices)
            alexa_target = [self.alexa_devices[device_idx]]
        else:
            volume = 0.6
            alexa_target = self.alexa_devices
        
        # Deliver the prompt. Preferred (default) channel: delegate to the proven
        # script.unified_notifications, which owns the voice (single Echo) + mobile
        # + actionable round-trip and calls back into our mark_done / dismiss
        # services. This closes the ack loop the built-in sends leave open and
        # provides Alexa voice-ack (which _send_alexa_actionable never implemented).
        # Soft dependency: fall back to the built-in mobile/Alexa sends if the
        # script is not present, so the integration stays shareable.
        if self._use_unified_notifications():
            await self._send_via_unified_notifications(prompt, volume)
        else:
            # Send to mobile if configured
            if self.mobile_service and self.actionable:
                await self._send_mobile_actionable(prompt)
            elif self.mobile_service:
                await self._send_mobile_announce(prompt)

            # Send to Alexa if configured
            if alexa_target:
                if self.actionable:
                    await self._send_alexa_actionable(prompt, alexa_target, volume)
                else:
                    await self._send_alexa_announce(prompt, alexa_target, volume)

        if gen != self._answer_gen:
            _LOGGER.info(
                "%s was answered while its prompt was being sent — not reopening",
                self.name,
            )
            return

        # Update state
        self._state[STATE_LAST_PROMPT] = now.isoformat()
        # The snooze has been honoured: this IS the re-ask it was waiting for.
        self._state[STATE_SNOOZE_UNTIL] = None
        # A card is now on screen awaiting an answer. Tracked so it can be
        # retracted later — and it deliberately survives midnight, because the
        # notification does too.
        self._state[STATE_PROMPT_OPEN] = True
        # Fresh prompt cycle: clear voice-clarification reprompts and pick the
        # adaptive, jittered gap before the next nag (compresses toward quiet hours).
        self._state[STATE_REPROMPT_COUNT] = 0
        self._state[STATE_NEXT_NAG_MINUTES] = self._compute_nag_gap(now)
        if self._state[STATE_ESCALATED]:
            self._state[STATE_ESCALATIONS_TODAY] += 1
        else:
            self._state[STATE_RETRIES_TODAY] += 1
        
        await self._save_state()
        
        # Notify switch entity
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    def _clear_notification_service(self) -> str | None:
        """The notify service used to retract a prompt already delivered.

        Per-reminder mobile service first — that is where the built-in sender
        put it. Otherwise the hub-wide setting, which is what covers the
        unified_notifications path: that script resolves its own target from
        `who`, so the integration never learns which service it picked.
        """
        return self.mobile_service or self._hub_config.get(
            CONF_CLEAR_NOTIFICATION_SERVICE
        )

    async def _retract_prompt(self) -> None:
        """Pull an outstanding prompt off the phone.

        Prompts carry a stable `ar_<entry_id>` tag, so this removes exactly the
        card this reminder put there. Tapping a notification action already
        dismisses it on the device; this covers every other way an occurrence
        closes — answered by voice, from the dashboard, or resolved on its own.

        A silent no-op when nothing is outstanding or no service is configured:
        this is called from the completion paths, and failing to clear a card
        must never take a completion down with it.
        """
        if not self._state.get(STATE_PROMPT_OPEN):
            return
        self._state[STATE_PROMPT_OPEN] = False
        service = self._clear_notification_service()
        if not service:
            _LOGGER.debug(
                "No clear-notification service set; leaving the card for %s",
                self.name,
            )
            return
        domain, _, name = service.partition(".")
        if not name:
            domain, name = "notify", service
        try:
            await self.hass.services.async_call(
                domain,
                name,
                {
                    "message": "clear_notification",
                    "data": {"tag": f"ar_{self.entry_id}"},
                },
            )
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Failed to clear notification for %s: %s", self.name, e)

    def _notify_resolved(self) -> None:
        """Tell the household a reminder was checked off without being asked.

        Mobile only, INFO: it is news, not a question, and may land at any
        hour. Says what to do if the engine got it wrong.
        """
        if not self._use_unified_notifications():
            return
        data = {
            "method": "mobile",
            "who": "all",
            "severity": "INFO",
            "title": "✅ Reminder cleared",
            "message": (
                f"{self._speech_safe(self.name)} no longer looks needed, so I "
                "checked it off. If it still needs doing, mark it from the "
                "Reminders dashboard."
            ),
            "tag": f"ar_resolved_{self.entry_id}",
            "group": self.notification_group,
        }
        try:
            self._notify_detached(data)
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Resolve notice failed for %s: %s", self.name, e)

    def _use_unified_notifications(self) -> bool:
        """Whether to delegate delivery to script.unified_notifications.

        Default channel when the script exists (soft dependency).
        """
        return self.hass.services.has_service("script", "unified_notifications")

    async def _send_via_unified_notifications(self, message: str, volume: float) -> None:
        """Delegate delivery to script.unified_notifications (default channel).

        Voice on a single Echo + mobile + actionable; the Done / Not-yet buttons
        (and Alexa voice "yes") call back into our mark_done / dismiss services,
        so the acknowledgement loop is owned entirely by the script. Non-blocking
        so the escalation timer is never held by the ack wait.
        """
        # Escalation stays at TIME-SENSITIVE unless this reminder explicitly
        # opts in to DND-bypassing CRITICAL — nothing overrides Do Not Disturb
        # by default.
        if self._state[STATE_ESCALATED] and self.allow_critical:
            severity = "CRITICAL"
        else:
            severity = "TIME-SENSITIVE"
        speech = self._speech_safe(message)
        tag = f"ar_{self.entry_id}"
        budget = spoken_budget(self.entry_id)
        if len(speech) > budget:
            _LOGGER.warning(
                "Prompt for %s is %d chars, %d over the Alexa payload budget of "
                "%d — the spoken text will be cut from the end, taking the reply "
                "hint with it. Shorten the message.",
                self.name,
                len(speech),
                len(speech) - budget,
                budget,
            )
        data = {
            "method": "all",
            "who": "all",
            "alert_volume": volume,
            "severity": severity,
            "title": "🔔 Reminder",
            "message": speech,
            "tag": tag,
            "group": self.notification_group,
            # Ask the switchboard to speak to whoever is home rather than to
            # the addressed person only. Omitted entirely when off, so a
            # switchboard that predates the field is unaffected.
            **({"voice_any_resident": True} if self.announce_when_away else {}),
            # Keep the mobile Done/Not-yet buttons live for the response window
            # (tunable: per-reminder override -> hub default -> 15 min). Alexa's
            # voice window is Amazon-capped at ~30-60s regardless; the switchboard
            # keeps the app path open for the remainder after a voice no-answer.
            "timeout": {"minutes": int(self.response_window)},
        }
        # Target a configured Echo if one is set; otherwise let the notification
        # script choose its own default device.
        if self.alexa_devices:
            data["alexa_device"] = self.alexa_devices[0]
        if self.actionable:
            data.update(
                {
                    # Options one and two are the only replies reachable from
                    # BOTH channels (mobile button or Alexa yes/no), so they are
                    # the only ones that can't name their own source. The empty
                    # "source" is a marker: the switchboard fills it with the
                    # channel it actually came from. Actions without the key are
                    # left alone there, so other callers can't get an unexpected
                    # kwarg their service schema would reject.
                    "confirm_text": "Done",
                    "confirm_action": [
                        {
                            "action": f"{DOMAIN}.mark_done",
                            "data": {"entry_id": self.entry_id, "source": ""},
                        }
                    ],
                    "dismiss_text": "Not yet",
                    "dismiss_action": [
                        {
                            "action": f"{DOMAIN}.dismiss",
                            "data": {"entry_id": self.entry_id, "source": ""},
                        }
                    ],
                    # A spoken reply that isn't yes/no makes the Alexa skill fire
                    # ResponseNone. While the phone window is still open the
                    # switchboard answers that with no_answer_feedback below and
                    # keeps waiting, so this runs only when the window itself
                    # expires — a genuine silent no-answer. Treat it as "not
                    # yet": journal it and restart the gap clock, but say
                    # nothing, since by then there is nobody to say it to.
                    "timeout_actions": [
                        {
                            "action": f"{DOMAIN}.dismiss",
                            "data": {"entry_id": self.entry_id, "source": ""},
                        }
                    ],
                    # Rotating "left it on your phone" line the switchboard speaks
                    # when Alexa gets no usable answer but the phone is still
                    # live. Names the reminder like every other spoken line —
                    # "it's waiting on your phone" doesn't say WHICH, and this
                    # one lands ~20s after the prompt with nothing on screen.
                    "no_answer_feedback": self._with_subject(
                        random.choice(self.no_answer_messages)
                    ),
                    # Any free-text spoken reply (Alexa ResponseString) is routed
                    # by handle_response: "skip", "done", "later", etc.
                    "string_action": [
                        {
                            "action": f"{DOMAIN}.handle_response",
                            "data": {"entry_id": self.entry_id},
                        }
                    ],
                    # A spoken date ("remind me Friday") moves the next due date.
                    "datetime_action": [
                        {
                            "action": f"{DOMAIN}.handle_datetime",
                            "data": {"entry_id": self.entry_id},
                        }
                    ],
                }
            )
            # A spoken duration ("snooze two hours") makes the Alexa skill fire
            # ResponseDuration; the switchboard injects the seconds into this
            # snooze call and satisfies its own wait (no timeout/dismiss). Mandatory
            # reminders can't be snoozed, so don't offer it — snooze would no-op.
            if not self.mandatory:
                data["duration_action"] = [
                    {
                        "action": f"{DOMAIN}.snooze",
                        "data": {"entry_id": self.entry_id, "source": "voice"},
                    }
                ]
                # Third button = Skip, completing the set: Done / ask again
                # soon / stand down for this occurrence. Voice already reaches
                # skip through the free-text reply, but the push had no way to
                # get there. Mobile-only by design — the Alexa skill maps
                # replies through yes/no, so a third option has nothing to bind
                # to. It calls skip_today UNCONFIRMED, so tapping it opens the
                # same yes/no confirmation the spoken "skip" does; the button is
                # a request, not the deed. Marked destructive so iOS renders it
                # red next to the two recoverable answers. Mandatory reminders
                # can't be skipped, so they don't get the button.
                data["option_three_text"] = "Skip"
                data["option_three_is_destructive"] = True
                data["option_three_action"] = [
                    {
                        "action": f"{DOMAIN}.skip_today",
                        "data": {"entry_id": self.entry_id, "source": ""},
                    }
                ]
        try:
            self._notify_detached(data)
        except Exception as e:  # noqa: BLE001
            _LOGGER.error(
                "unified_notifications delivery failed for %s: %s", self.name, e
            )

    async def _send_mobile_actionable(self, message: str) -> None:
        """Send actionable notification to mobile."""
        try:
            service_parts = self.mobile_service.split(".")
            if len(service_parts) == 2:
                domain, service = service_parts
            else:
                domain, service = "notify", self.mobile_service
            
            await self.hass.services.async_call(
                domain,
                service,
                {
                    "message": message,
                    "title": "Reminder",
                    "data": {
                        "actions": [
                            {
                                "action": f"{DOMAIN}_done_{self.entry_id}",
                                "title": "Yes, Done"
                            },
                            {
                                "action": f"{DOMAIN}_dismiss_{self.entry_id}",
                                "title": "No, Not Yet"
                            },
                        ]
                    }
                },
            )
        except Exception as e:
            _LOGGER.error("Failed to send mobile notification for %s: %s", self.name, e)

    async def _send_mobile_announce(self, message: str) -> None:
        """Send simple announcement to mobile."""
        try:
            service_parts = self.mobile_service.split(".")
            if len(service_parts) == 2:
                domain, service = service_parts
            else:
                domain, service = "notify", self.mobile_service
            
            await self.hass.services.async_call(
                domain,
                service,
                {
                    "message": message,
                    "title": "Reminder",
                },
            )
        except Exception as e:
            _LOGGER.error("Failed to send mobile announcement for %s: %s", self.name, e)

    async def _send_alexa_actionable(self, message: str, devices: list[str], volume: float) -> None:
        """Send actionable notification to Alexa."""
        # TODO: Implement Alexa actionable notifications
        # For now, fall back to announce
        await self._send_alexa_announce(message, devices, volume)

    async def _send_alexa_announce(self, message: str, devices: list[str], volume: float) -> None:
        """Send announcement to Alexa."""
        for device in devices:
            try:
                await self.hass.services.async_call(
                    "notify",
                    "alexa_media",
                    {
                        "message": message,
                        "target": device,
                        "data": {
                            "type": "announce",
                            "method": "all",
                        }
                    },
                )
            except Exception as e:
                _LOGGER.error("Failed to send Alexa notification for %s: %s", self.name, e)

    # ────────────────────────────────────────────────────────────────────────────
    # Presence Change Handler
    # ────────────────────────────────────────────────────────────────────────────

    async def _on_presence_change(self, event: Event) -> None:
        """Handle presence entity state change."""
        if self.catchup_on_arrival:
            _LOGGER.debug("Presence changed for %s, checking for catch-up", self.name)
            await self._on_timer_tick(dt_util.now())

    # ────────────────────────────────────────────────────────────────────────────
    # Public Service Methods
    # ────────────────────────────────────────────────────────────────────────────

    async def _record_journal(
        self, action: str, context: Context | None = None, source: str | None = None
    ) -> None:
        """Append a completion-path action to the hub audit journal.

        An empty source is the unfilled marker we hand the switchboard (see
        _send_via_unified_notifications) — it means "nobody told us", which is
        None, not "". Reaching here still empty means the action ran outside
        the switchboard, e.g. a direct service call or the dashboard.
        """
        journal = self.hass.data.get(DOMAIN, {}).get("hub", {}).get("journal")
        if journal:
            await journal.record(
                uid=self.uid, name=self.name, action=action,
                context=context, source=source or None,
            )

    async def async_mark_done(
        self, context: Context | None = None, source: str | None = None
    ) -> None:
        """Mark reminder as done for today."""
        today = dt_util.now().date().isoformat()
        
        _LOGGER.info("Marking reminder done: %s", self.name)
        
        # Update state
        self._answer_gen += 1
        self._state[STATE_LAST_DONE] = today
        self._state[STATE_LAST_COMPLETED] = today
        self._state[STATE_LAST_PROMPT] = dt_util.now().isoformat()
        self._state[STATE_RETRIES_TODAY] = 0
        self._state[STATE_ESCALATED] = False
        self._state[STATE_ESCALATIONS_TODAY] = 0
        self._state[STATE_AUTO_SKIPPED] = False
        # Completion clears any pending snooze, reschedule, or carried occurrence.
        self._state[STATE_SNOOZE_UNTIL] = None
        self._state[STATE_RESCHEDULE_DATE] = None
        self._state[STATE_CARRY_FROM] = None
        await self._retract_prompt()

        # Accumulator re-anchor: capture the source's current value as the new
        # baseline so "accumulated since done" restarts from zero — this is what
        # replaces an external reset automation.
        if (
            self.schedule_type == "condition"
            and self.condition_mode == "accumulator"
            and self.accum_reset_on_done
        ):
            cur = self._read_numeric(self.accum_source)
            if cur is not None:
                self._state[STATE_ACCUM_BASELINE] = cur
                self._state[STATE_ACCUM_REANCHOR] = False
            else:
                # Source dark right now: keeping the old baseline would make
                # the reminder due again tomorrow. Re-anchor on the next read.
                self._state[STATE_ACCUM_REANCHOR] = True

        await self._save_state()

        # Send acknowledgment
        ack_msg = random.choice(self.ack_messages)
        await self._send_ack(ack_msg)

        # Run the reminder's own completion action(s): a native HA action
        # sequence stored on the reminder — no bridge automation required.
        if self.on_complete:
            try:
                # Bound the action so a hanging on_complete (delay, wait_template,
                # slow blocking call) can't stall completion / the ack loop.
                await asyncio.wait_for(
                    Script(
                        self.hass, self.on_complete, self.name, DOMAIN
                    ).async_run(context=Context()),
                    timeout=30,
                )
            except asyncio.TimeoutError:
                _LOGGER.error("on_complete timed out for %s", self.name)
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("on_complete failed for %s: %s", self.name, e)

        # Also fire a generic completion event for any external listeners.
        self.hass.bus.async_fire(
            EVENT_COMPLETED, {"entry_id": self.entry_id, "name": self.name}
        )
        await self._record_journal("done", context, source)

        # Refresh the aggregate to-do list; one-time reminders self-remove.
        async_dispatcher_send(self.hass, SIGNAL_REMINDERS_UPDATED)
        if self.schedule_type == "once":
            self._self_remove()
        
        # Notify switch entity
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    async def async_dismiss(
        self, context: Context | None = None, source: str | None = None
    ) -> None:
        """Dismiss reminder (not ready yet)."""
        _LOGGER.info("Reminder dismissed: %s", self.name)
        
        now = dt_util.now()

        # Restart the gap clock from the answer, so a "not yet" buys the full
        # nag interval rather than the remainder of the one already running.
        self._state[STATE_LAST_PROMPT] = now.isoformat()

        # Deliberately does NOT touch retries_today / escalations_today.
        # _send_prompt already counted this cycle when it asked, and counting
        # the answer too made one ask-and-answer cost two retries: a reminder
        # with max_retries 5 escalated on its THIRD prompt (observed 2026-08-16,
        # where consecutive prompts logged retries=0, 2, 4, 6) and auto-skipped
        # about twice as early as configured. The ask is the thing being
        # rationed, so the ask is what counts — and a dismiss with no prompt
        # behind it (dashboard, direct service call) now costs nothing.

        await self._save_state()
        await self._record_journal("dismiss", context, source)

        # A timeout is not an answer, so it is not acknowledged out loud.
        # "No problem, I'll remind you about the septic filter again later" is
        # a reply to a person, and on a timeout there was no person: it lands a
        # full response window after the question, with nothing audible in
        # between, so it reads as the reminder talking to itself. It is also
        # the ONLY thing heard when the prompt never reached the speaker at all
        # — an over-long payload, an Echo that was busy — which is how a
        # household ends up hearing acknowledgements for questions nobody was
        # ever asked. Silence keeps the reminder alive; the retry cadence is
        # what says so, and the mobile card is already cleared by the caller.
        if source != "timeout":
            dismiss_msg = random.choice(self.dismiss_messages)
            await self._send_ack(dismiss_msg)
        
        # Notify switch entity
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    def _next_occurrence_after_today(self) -> date | None:
        """The next scheduled date strictly after today, or None."""
        today = dt_util.now().date()
        for offset in range(1, 366 * 5):
            d = today + timedelta(days=offset)
            if self._date_matches_schedule(d):
                return d
        return None

    def _skip_horizon_phrase(self) -> str:
        """How to describe, out loud, when a skipped reminder will return."""
        if self.schedule_type == "condition":
            # No calendar date to name — it returns when its anchor is met again.
            return "the next time it comes due"
        nxt = self._next_occurrence_after_today()
        if nxt is None:
            return "the next time it's due"
        return self._humanize_date(nxt.isoformat())

    async def _request_skip_confirmation(self, source: str | None) -> None:
        """Ask once more before skipping — it is the one destructive reply.

        "Done" and "not yet" are both recoverable: done can be re-prompted,
        not-yet comes straight back. Skip stands the reminder down for the
        whole occurrence, so it will not resurface until the next cycle —
        and the person who said it may not realise that. Confirm explicitly
        rather than let them find out by missing it.

        Deliberately yes/no only: no string / duration / datetime actions are
        passed, so the switchboard arms exactly two answers. Silence is NOT
        consent — the no-answer path keeps the reminder alive.
        """
        if not self._use_unified_notifications():
            # No switchboard to ask through. Honour the request rather than
            # dropping it on the floor — an unconfirmable skip is still a skip.
            _LOGGER.info(
                "Skip confirmation unavailable (no unified_notifications) — "
                "skipping %s directly",
                self.name,
            )
            await self.async_skip_today(source=source, confirmed=True)
            return

        # The Alexa skill ferries this text through
        # input_text.alexa_actionable_notification, which is capped at 255
        # chars INCLUDING the JSON wrapper (~95). Overflow truncates to
        # invalid JSON and the skill dies with "there was a problem with the
        # requested skill's response". Bound the one free-form part.
        spoken_name = self._speech_safe(self.name)
        if len(spoken_name) > 60:
            spoken_name = spoken_name[:57].rstrip() + "..."

        data = {
            "method": "all",
            "who": "all",
            "severity": "TIME-SENSITIVE",
            "title": "🔔 Confirm skip",
            "message": (
                f"Skip {spoken_name}? It won't come back until "
                f"{self._skip_horizon_phrase()}. Say yes to confirm."
            ),
            # Its own tag: the reminder's live prompt may still be on screen,
            # and reusing ar_<entry_id> would replace it.
            "tag": f"ar_skip_{self.entry_id}",
            "timeout": {"minutes": int(self.response_window)},
            "confirm_text": "Yes, skip",
            "confirm_action": [
                {
                    "action": f"{DOMAIN}.skip_today",
                    "data": {
                        "entry_id": self.entry_id,
                        "confirmed": True,
                        "source": "",
                    },
                }
            ],
            "dismiss_text": "No, keep it",
            "dismiss_action": [
                {
                    "action": f"{DOMAIN}.dismiss",
                    "data": {"entry_id": self.entry_id, "source": ""},
                }
            ],
            "timeout_actions": [
                {
                    "action": f"{DOMAIN}.dismiss",
                    "data": {"entry_id": self.entry_id, "source": ""},
                }
            ],
        }
        if self.alexa_devices:
            data["alexa_device"] = self.alexa_devices[0]
        _LOGGER.info("Asking for skip confirmation on %s", self.name)
        try:
            self._notify_detached(data)
        except Exception as e:  # noqa: BLE001
            _LOGGER.error("Failed to ask skip confirmation for %s: %s", self.name, e)

    async def async_skip_today(
        self,
        context: Context | None = None,
        source: str | None = None,
        confirmed: bool = False,
    ) -> None:
        """Skip this reminder for today (confirmed first — see _request_skip_confirmation).

        `confirmed=True` performs the skip; the engine's own auto-skip after
        max escalations goes through _auto_skip and is never gated on this.
        """
        if self.mandatory:
            _LOGGER.info("Skip refused — %s is mandatory", self.name)
            await self._send_ack(random.choice(self.mandatory_messages))
            return
        if not confirmed:
            await self._request_skip_confirmation(source)
            return
        today = dt_util.now().date().isoformat()

        _LOGGER.info("Skipping reminder for today: %s", self.name)

        self._answer_gen += 1
        self._state[STATE_LAST_DONE] = today
        self._state[STATE_RETRIES_TODAY] = 0
        self._state[STATE_ESCALATED] = False
        self._state[STATE_ESCALATIONS_TODAY] = 0
        self._state[STATE_AUTO_SKIPPED] = False
        # An explicit skip is a decision, not a missed prompt: it drops the
        # occurrence outright. This is the way out of an until_done carry —
        # which is also why mandatory reminders refuse to skip at all. A
        # pending reschedule or snooze belongs to the same occurrence; left
        # set, a past reschedule date re-armed the reminder every day after.
        self._state[STATE_CARRY_FROM] = None
        self._state[STATE_RESCHEDULE_DATE] = None
        self._state[STATE_SNOOZE_UNTIL] = None
        await self._retract_prompt()

        await self._save_state()
        await self._record_journal("skip", context, source)
        await self._send_ack(random.choice(self.skip_messages))

        # A one-time reminder has no next occurrence; skipping it is the end.
        # Left in place, `today >= once_date` re-armed it every morning.
        if self.schedule_type == "once":
            async_dispatcher_send(self.hass, SIGNAL_REMINDERS_UPDATED)
            self._self_remove()
            return

        # Notify switch entity
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    async def async_set_accumulator_baseline(self, value: float) -> None:
        """Set the accumulator baseline directly (accumulator mode).

        Used to correct the 'accumulated since done' anchor without a full
        completion — e.g. seeding a migrated reminder, or fixing the counter
        after a manual filter change. A no-op for non-accumulator reminders.
        """
        if not (self.schedule_type == "condition" and self.condition_mode == "accumulator"):
            _LOGGER.warning(
                "set_accumulator_baseline ignored — %s is not an accumulator reminder",
                self.name,
            )
            return
        self._state[STATE_ACCUM_BASELINE] = float(value)
        await self._save_state()
        _LOGGER.info("Accumulator baseline for %s set to %s", self.name, value)
        async_dispatcher_send(
            self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
        )

    async def async_snooze(
        self,
        duration: timedelta,
        context: Context | None = None,
        source: str | None = None,
    ) -> None:
        """Defer this reminder — suppressed until now + duration."""
        if self.mandatory:
            _LOGGER.info("Snooze refused — %s is mandatory", self.name)
            await self._send_ack(random.choice(self.mandatory_messages))
            return
        until = dt_util.now() + duration
        self._answer_gen += 1
        self._state[STATE_SNOOZE_UNTIL] = until.isoformat()
        # Start fresh when it re-surfaces.
        self._state[STATE_RETRIES_TODAY] = 0
        self._state[STATE_ESCALATED] = False
        self._state[STATE_ESCALATIONS_TODAY] = 0
        await self._save_state()
        await self._record_journal("snooze", context, source)
        await self._send_ack(
            # replace(), not format() — these pools also carry {subject},
            # which _send_ack substitutes; format() would KeyError on it.
            random.choice(self.snooze_messages).replace(
                "{when}", self._humanize_duration(duration)
            )
        )
        _LOGGER.info("Reminder %s snoozed until %s", self.name, until.isoformat())
        async_dispatcher_send(
            self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
        )

    async def async_handle_voice_response(
        self, text: str, context: Context | None = None, source: str = "voice"
    ) -> None:
        """Route a free-text spoken reply (Alexa ResponseString) to an action.

        The switchboard forwards whatever was said; keyword matching maps it to
        skip / done / snooze / dismiss. Anything unrecognized re-prompts (capped),
        so a mumble gets a clarification rather than silently doing nothing.
        """
        action, duration = classify_voice_reply(text)
        _LOGGER.info(
            "Voice reply for %s: %r -> %s%s",
            self.name, text, action, f" ({duration})" if duration else "",
        )
        if action == "reprompt":
            await self.async_reprompt(context=context)
            return
        self._state[STATE_REPROMPT_COUNT] = 0
        if action == "skip":
            await self.async_skip_today(context=context, source=source)
        elif action == "done":
            await self.async_mark_done(context=context, source=source)
        elif action == "snooze":
            await self.async_snooze(
                duration or timedelta(hours=1), context=context, source=source
            )
        else:
            await self.async_dismiss(context=context, source=source)

    async def async_reprompt(self, context: Context | None = None) -> None:
        """Re-ask with a clarification when a reply was not understood (capped)."""
        count = self._state.get(STATE_REPROMPT_COUNT, 0) + 1
        if count > DEFAULT_MAX_REPROMPTS:
            self._state[STATE_REPROMPT_COUNT] = 0
            _LOGGER.info("Reprompt limit reached for %s - treating as not-yet", self.name)
            await self.async_dismiss(context=context, source="voice")
            return
        self._state[STATE_REPROMPT_COUNT] = count
        await self._save_state()
        msg = random.choice(self.reprompt_messages)
        _LOGGER.info("Reprompt %s/%s for %s", count, DEFAULT_MAX_REPROMPTS, self.name)
        if self._use_unified_notifications():
            await self._send_via_unified_notifications(msg, 0.6)

    async def async_handle_datetime_response(
        self, dt: dict | None, context: Context | None = None, source: str = "voice"
    ) -> None:
        """Reschedule to a spoken date (Alexa ResponseDateTime)."""
        date_str = dt.get("date") if isinstance(dt, dict) else None
        if not date_str:
            _LOGGER.info("Datetime reply for %s had no usable date: %r", self.name, dt)
            return
        await self.async_reschedule_next(date_str, context=context, source=source)

    async def async_reschedule_next(
        self,
        new_date: str,
        context: Context | None = None,
        source: str | None = None,
    ) -> None:
        """Override the next due date (scheduled reminders only)."""
        if self.mandatory:
            _LOGGER.info("Reschedule refused — %s is mandatory", self.name)
            await self._send_ack(random.choice(self.mandatory_messages))
            return
        if self.schedule_type == "condition":
            _LOGGER.warning(
                "Reschedule ignored — %s is condition-based (no due date)", self.name
            )
            return
        try:
            date.fromisoformat(new_date)
        except (TypeError, ValueError):
            _LOGGER.warning("Reschedule ignored — invalid date %s", new_date)
            return
        self._state[STATE_RESCHEDULE_DATE] = new_date
        # The new date takes over as the pending occurrence.
        self._state[STATE_CARRY_FROM] = None
        await self._save_state()
        await self._record_journal("reschedule", context, source)
        await self._send_ack(
            # replace(), not format() — see async_snooze.
            random.choice(self.reschedule_messages).replace(
                "{when}", self._humanize_date(new_date)
            )
        )
        _LOGGER.info("Reminder %s rescheduled to %s", self.name, new_date)
        async_dispatcher_send(
            self.hass, SIGNAL_REMINDER_UPDATE.format(self.entry_id)
        )

    async def _auto_skip(self) -> None:
        """Auto-skip after max escalations."""
        today = dt_util.now().date().isoformat()
        
        _LOGGER.warning("Auto-skipping reminder after max escalations: %s", self.name)
        
        self._answer_gen += 1
        self._state[STATE_LAST_DONE] = today
        self._state[STATE_AUTO_SKIPPED] = True
        self._state[STATE_RETRIES_TODAY] = 0
        self._state[STATE_ESCALATED] = False
        self._state[STATE_ESCALATIONS_TODAY] = 0
        # until_done: exhausting the escalations stops today's nagging, but the
        # chore is still undone — mark it outstanding so tomorrow re-prompts
        # with a fresh nag budget instead of waiting for the next occurrence.
        if self.until_done and self.schedule_type != "condition":
            self._state[STATE_CARRY_FROM] = (
                self._state.get(STATE_CARRY_FROM) or today
            )

        await self._retract_prompt()
        await self._save_state()
        await self._record_journal("auto_skip", source="auto")

        # Notify switch entity
        async_dispatcher_send(
            self.hass,
            SIGNAL_REMINDER_UPDATE.format(self.entry_id),
        )

    async def async_force_prompt(self) -> None:
        """Force an immediate prompt (or announce, for non-nagging reminders)."""
        _LOGGER.info("Forcing prompt for reminder: %s", self.name)
        now = dt_util.now()
        if not self.nag:
            await self._send_announcement(now, offset=0)
        else:
            await self._send_prompt(now)

    # ────────────────────────────────────────────────────────────────────────────
    # Helper Methods
    # ────────────────────────────────────────────────────────────────────────────

    def _resolve_responder(self) -> str | None:
        """What to call whoever Alexa said just responded to this reminder.

        Each person maps to a POOL of names (see _parse_responder_map) and one
        is drawn per ack, so "Seb", "Sebby" and "El Jefe" rotate rather than the
        same greeting landing every time.

        None when no recent responder is cached or the person id isn't in the
        hub's responder map, so acks stay generic — which is every mobile tap,
        since only Alexa Voice ID supplies a person id.
        """
        hub = self.hass.data.get(DOMAIN, {}).get("hub", {})
        cached = hub.get("responders", {}).get(f"ar_{self.entry_id}")
        if not cached:
            return None
        pid, ts = cached
        if (dt_util.utcnow() - ts).total_seconds() > 60:
            return None
        names = hub.get("responder_map", {}).get(pid)
        if not names:
            return None
        # Tolerate a legacy single-string map (pre-pool config in hass.data).
        if isinstance(names, str):
            return names
        return random.choice(names)

    async def _send_ack(self, message: str) -> None:
        """Speak a short confirmation (completion ack / dismiss "remind later").

        Prefer script.unified_notifications (a plain voice announce) so the ack
        rides the SAME default-Echo delivery as the prompt — a reminder with no
        alexa_devices still gets spoken feedback. Fall back to a direct Alexa TTS
        only if the script isn't present, keeping the integration shareable.
        """
        # Name what is being acknowledged. "All set, done" leaves you guessing
        # which prompt you just answered — worse when two are live at once, and
        # worst on voice, where there is nothing on screen to check against.
        # Every ack-family pool carries {subject}; substitute here so each path
        # (done / dismiss / skip / snooze / reschedule / mandatory) gets it
        # without its call site having to remember. str.replace, not
        # str.format, so an unsubstituted {when} or a literal brace in a
        # user-supplied message can't raise.
        message = self._with_subject(message)

        # Personalize with the speaker's name if Alexa identified them (voice ID);
        # generic otherwise.
        name = self._resolve_responder()
        if name:
            message = f"{name}, {message[:1].lower()}{message[1:]}"
        if self._use_unified_notifications():
            data = {
                "method": "voice",
                "who": "all",
                "severity": "INFO",
                "message": message,
            }
            if self.alexa_devices:
                data["alexa_device"] = self.alexa_devices[0]
            try:
                self._notify_detached(data)
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Failed to send ack for %s: %s", self.name, e)
            return

        # Fallback (script absent): direct Alexa TTS, only if a device is set.
        if not self.alexa_devices:
            return
        for device in self.alexa_devices:
            try:
                await self.hass.services.async_call(
                    "notify",
                    "alexa_media",
                    {"message": message, "target": device, "data": {"type": "tts"}},
                )
            except Exception as e:  # noqa: BLE001
                _LOGGER.error("Failed to send ack for %s: %s", self.name, e)

    # ────────────────────────────────────────────────────────────────────────────
    # Properties
    # ────────────────────────────────────────────────────────────────────────────

    @property
    def is_enabled(self) -> bool:
        """Return if reminder is enabled."""
        return self._enabled

    @property
    def state_dict(self) -> dict[str, Any]:
        """Return current state dictionary."""
        return dict(self._state)
