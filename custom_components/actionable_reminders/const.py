"""Shared constants for Actionable Reminders.

This module defines all configuration keys and default values used throughout
the integration. Constants are organized by scope:
- Integration-level (domain, entry type)
- Hub-level (global defaults)
- Per-reminder (individual reminder configuration)
- State tracking (runtime state)
- Default values
"""

# ═══════════════════════════════════════════════════════════════════════════════
# Integration Identifiers
# ═══════════════════════════════════════════════════════════════════════════════

DOMAIN = "actionable_reminders"

# Set False by async_setup while HA is still booting, True STARTUP_SETTLE_SECONDS
# after it reports started. Nothing prompts or announces before then: presence
# and the Echo are not back yet, so unified_notifications would call everyone
# "away" and log the prompt as missed, and its wait for an answer is a task HA's
# bootstrap waits on, holding "started" (and every app that starts after it,
# Zigbee2MQTT among them) for the full 300 s setup timeout.
DATA_STARTUP_SETTLED = "startup_settled"
STARTUP_SETTLE_SECONDS = 120


def startup_settled(hass) -> bool:
    """Whether reminders may deliver yet. Missing flag = HA was already up."""
    return hass.data.get(DOMAIN, {}).get(DATA_STARTUP_SETTLED, True)
CONF_TYPE_HUB = "hub"                     # Hub entry type
CONF_TYPE_REMINDER = "reminder"           # Individual reminder type (legacy standalone entry)
SUBENTRY_TYPE_REMINDER = "reminder"       # Reminder subentry type (current model)


# ═══════════════════════════════════════════════════════════════════════════════
# Dispatcher Signals
# ═══════════════════════════════════════════════════════════════════════════════

# Dispatcher signals (use .format(entry_id) when dispatching)
SIGNAL_REMINDER_UPDATE = f"{DOMAIN}_reminder_update_{{}}"

# Fired (no args) when the set of reminders changes or any reminder updates, so
# aggregate entities (the to-do list) can re-render.
SIGNAL_REMINDERS_UPDATED = f"{DOMAIN}_reminders_updated"

# Fired on the bus when any reminder is marked done: {entry_id, name}. Lets
# external automations react to completion (e.g. reset an HVAC-filter counter).
EVENT_COMPLETED = f"{DOMAIN}_completed"

# Fired on the bus for every audit-journal entry (done/skip/dismiss/auto_skip):
# {ts, uid, name, action, actor, source}. Also drives the activity sensor.
EVENT_JOURNAL = f"{DOMAIN}_journal"
SIGNAL_JOURNAL_UPDATED = f"{DOMAIN}_journal_updated"
JOURNAL_STORAGE_VERSION = 1
JOURNAL_STORAGE_KEY = f"{DOMAIN}_journal"
JOURNAL_MAX_ENTRIES = 200                                        # Ring buffer size

# Calendar source
CONF_REMINDERS_CALENDAR = "reminders_calendar"                   # Calendar entity whose events become reminders
SERVICE_CALENDAR_ACK = "calendar_ack"                            # Ack a calendar-sourced reminder (data: event_key)

# Master switch — global kill switch for ALL reminder/calendar notifications
CONF_MASTER_ENABLED = "master_enabled"                           # Hub-level: when False, nothing prompts
CONF_CLEAR_NOTIFICATION_SERVICE = "clear_notification_service"  # Hub: notify service used to retract a delivered prompt
CONF_VOICE_RESPONDERS = "voice_responders"                       # Hub-level: "person_id = name" map (Alexa Voice ID) for personalized acks
SIGNAL_MASTER_UPDATED = f"{DOMAIN}_master_updated"               # Fired when the master switch toggles


# ═══════════════════════════════════════════════════════════════════════════════
# Hub-Level Configuration (Global Defaults)
# ═══════════════════════════════════════════════════════════════════════════════

# Retry and escalation defaults
CONF_DEFAULT_RETRY_INTERVAL = "default_retry_interval"           # Minutes between retries
CONF_DEFAULT_MAX_RETRIES = "default_max_retries"                 # Retries before escalation
CONF_DEFAULT_ESCALATION_INTERVAL = "default_escalation_interval" # Minutes between escalated retries
CONF_DEFAULT_RESPONSE_WINDOW = "default_response_window"          # Hub-level: minutes to keep the actionable response window open
CONF_DEFAULT_NAG_MIN_GAP = "default_nag_min_gap"                  # Hub: floor minutes between nags
CONF_DEFAULT_NAG_MAX_GAP = "default_nag_max_gap"                  # Hub: ceiling minutes between nags
CONF_DEFAULT_NAG_FRACTION = "default_nag_fraction"               # Hub: nag gap as a fraction of time-until-quiet
CONF_DEFAULT_MAX_ESCALATIONS = "default_max_escalations"         # Escalations before auto-skip
CONF_EARLIEST_RETRY_TIME = "earliest_retry_time"                 # Time to restart after auto-skip (HH:MM)

# Notification defaults
CONF_DEFAULT_MOBILE_SERVICE = "default_mobile_service"           # Default notify service
CONF_DEFAULT_ALEXA_DEVICES = "default_alexa_devices"             # Default Alexa devices (list)
CONF_DEFAULT_ACTIONABLE = "default_actionable"                   # Default actionable flag

# Presence and quiet hours defaults
CONF_DEFAULT_PRESENCE_SENSORS = "default_presence_sensors"       # Default presence sensors (list)
CONF_DEFAULT_QUIET_START = "default_quiet_start"                 # Default quiet hours start (HH:MM)
CONF_DEFAULT_QUIET_END = "default_quiet_end"                     # Default quiet hours end (HH:MM)


# ═══════════════════════════════════════════════════════════════════════════════
# Per-Reminder Configuration
# ═══════════════════════════════════════════════════════════════════════════════

# Basic settings
CONF_REMINDER_NAME = "reminder_name"                             # Display name
CONF_ENABLED = "enabled"                                         # Active flag

# Schedule settings
CONF_SCHEDULE_TYPE = "schedule_type"                             # "daily", "weekly", "monthly"
CONF_SCHEDULE_TIME = "schedule_time"                             # Time (HH:MM)
CONF_ONCE_DATE = "once_date"                                     # One-time: target date (YYYY-MM-DD)
CONF_ANNIVERSARY_DATE = "anniversary_date"                       # Yearly: date; MM-DD recurs, YYYY for age
CONF_DUE_TEMPLATE = "due_template"                               # Condition: due while this Jinja renders truthy
CONF_WINDOW_TEMPLATE = "window_template"                         # Condition: only ASK while this renders truthy (never resolves)
# Condition sub-modes — generalize the `condition` source into richer due anchors.
CONF_CONDITION_MODE = "condition_mode"                           # "template" | "accumulator" | "threshold"
# Accumulator: due when a monotonic source climbs `limit` since the last completion.
CONF_ACCUM_SOURCE = "accumulator_source"                         # Entity whose value accumulates (runtime, cycles)
CONF_ACCUM_LIMIT = "accumulator_limit"                           # Fire when (current - baseline) >= limit
CONF_ACCUM_RESET_ON_DONE = "accumulator_reset_on_done"          # True: re-baseline to current on mark_done (monotonic source); False: source self-resets, compare raw value >= limit
# Threshold: due when a live sensor crosses a value (with hysteresis to stop flapping).
CONF_THRESHOLD_ENTITY = "threshold_entity"                       # Entity to watch
CONF_THRESHOLD_BELOW = "threshold_below"                         # Due when value <= this
CONF_THRESHOLD_ABOVE = "threshold_above"                         # Due when value >= this
CONF_THRESHOLD_HYSTERESIS = "threshold_hysteresis"              # Recovery buffer before clearing
CONF_ON_COMPLETE = "on_complete"                                 # Native HA action sequence to run on completion
CONF_SCHEDULE_DAYS = "schedule_days"                             # Weekly: ["mon", "tue", ...]
CONF_SCHEDULE_MONTHLY_TYPE = "schedule_monthly_type"             # "day" or "week_pattern"
CONF_SCHEDULE_MONTHLY_DAY = "schedule_monthly_day"               # Day of month (1-31)
CONF_SCHEDULE_MONTHLY_WEEK = "schedule_monthly_week"             # "first", "second", "third", "fourth", "last"
CONF_SCHEDULE_MONTHLY_WEEKDAY = "schedule_monthly_weekday"       # "mon", "tue", etc.
# Interval schedule: "every N days/weeks/months/years" from an anchor date.
CONF_INTERVAL_EVERY = "interval_every"                           # N (>= 1)
CONF_INTERVAL_UNIT = "interval_unit"                             # "days" | "weeks" | "months" | "years"
CONF_INTERVAL_ANCHOR = "interval_anchor"                         # First occurrence (YYYY-MM-DD)

# Messages
CONF_PROMPT_MESSAGES = "prompt_messages"                         # List of prompt messages
CONF_ACK_MESSAGES = "ack_messages"                               # List of acknowledgment messages
CONF_DISMISS_MESSAGES = "dismiss_messages"                       # List of dismissal messages

# Notification settings (can override hub defaults)
CONF_MOBILE_SERVICE = "mobile_service"                           # Mobile notify service
CONF_ALEXA_DEVICES = "alexa_devices"                             # Alexa devices (list)
CONF_ACTIONABLE = "actionable"                                   # Actionable flag
CONF_ESCALATION_VOLUME = "escalation_volume"                     # Volume during escalation (0.0-1.0)

# Retry and escalation (can override hub defaults)
CONF_RETRY_INTERVAL = "retry_interval"                           # Minutes between retries
CONF_RESPONSE_WINDOW = "response_window"                          # Per-reminder override: minutes to keep the response window open (blank = inherit hub default)
CONF_NAG_MIN_GAP = "nag_min_gap"                                  # Per-reminder override: floor minutes between nags (blank = inherit hub)
CONF_NAG_MAX_GAP = "nag_max_gap"                                  # Per-reminder override: ceiling minutes between nags (blank = inherit hub)
CONF_NAG_FRACTION = "nag_fraction"                                # Per-reminder override: nag gap as fraction of time-until-quiet (blank = inherit hub)
CONF_MAX_RETRIES = "max_retries"                                 # Retries before escalation
CONF_ESCALATION_INTERVAL = "escalation_interval"                 # Minutes between escalated retries
CONF_MAX_ESCALATIONS = "max_escalations"                         # Escalations before auto-skip

# Presence and quiet hours (can override hub defaults)
CONF_PRESENCE_SENSORS = "presence_sensors"                       # Presence sensors (list)
CONF_CATCHUP_ON_ARRIVAL = "catchup_on_arrival"                   # Trigger when arriving home
CONF_QUIET_START = "quiet_start"                                 # Quiet hours start (HH:MM)
CONF_QUIET_END = "quiet_end"                                     # Quiet hours end (HH:MM)

# Behavior flags
CONF_UNTIL_DONE = "until_done"                                   # Carry an unfinished occurrence to the next day
CONF_LEAD_TIMES = "lead_times"                                   # Pre-notification offsets (days before due)
CONF_ALLOW_CRITICAL = "allow_critical"  # Opt-in: escalate to DND-bypassing CRITICAL
CONF_ANNOUNCE_WHEN_AWAY = "announce_when_away"  # Speak to whoever IS home, not only the addressed person
CONF_NAG = "nag"                                               # Post-due nag-until-done (False = single announce)
CONF_MANDATORY = "mandatory"                                    # Cannot be skipped/snoozed/rescheduled; never auto-skips

# Organisation (no engine effect — grouping for the card, labels, filters)
CONF_CATEGORY = "category"                                       # Free text; "" = Uncategorized

# Offered in the wizard alongside whatever categories reminders already use.
DEFAULT_CATEGORIES = [
    "Yard & Lawn",
    "House",
    "Pool",
    "Vehicles",
    "Pets",
    "Family",
    "Appliances",
    "Health",
    "Finance",
    "Other",
]
# Prefix of the entity-registry labels this integration owns. Anything without
# it is the user's and is never touched.
CATEGORY_LABEL_PREFIX = "Reminders · "


# ═══════════════════════════════════════════════════════════════════════════════
# State Tracking (Runtime state stored in entry.data["state"])
# ═══════════════════════════════════════════════════════════════════════════════

STATE_LAST_PROMPT = "last_prompt_ts"                             # ISO timestamp of last prompt
STATE_LAST_DONE = "last_done_date"                               # Date last marked done (YYYY-MM-DD)
STATE_LAST_LEAD_DATE = "last_lead_date"                          # Date a lead-time announce last fired
STATE_RETRIES_TODAY = "retries_today"                            # Number of retry attempts today
STATE_ESCALATED = "escalated"                                    # Whether currently escalated
STATE_ESCALATIONS_TODAY = "escalations_today"                    # Number of escalations today
STATE_AUTO_SKIPPED = "auto_skipped"                              # Auto-skipped for today
STATE_RESET_DAY = "reset_day"                                    # Date (YYYY-MM-DD) daily counters last reset
STATE_ACCUM_BASELINE = "accumulator_baseline"                    # Source value captured at last completion (accumulator mode)
STATE_SNOOZE_UNTIL = "snooze_until"                              # ISO datetime; not due before this (snooze)
STATE_RESCHEDULE_DATE = "reschedule_date"                        # ISO date; overrides the next occurrence (reschedule_next)
STATE_PROMPT_OPEN = "prompt_open"                                # A delivered prompt is still on screen, unanswered
STATE_CARRY_FROM = "carry_from"                                  # ISO date of an unfinished occurrence carried forward (until_done)
STATE_REPROMPT_COUNT = "reprompt_count"                          # Voice-clarification reprompts used this cycle
STATE_NEXT_NAG_MINUTES = "next_nag_minutes"                      # Adaptive minutes until the next nag (picked per prompt)
STATE_LAST_COMPLETED = "last_completed_date"                     # Date the chore was actually done (not skipped) — feeds days_since_done
STATE_THRESH_LATCHED = "threshold_latched"                       # Threshold-mode hysteresis latch, persisted across reloads
STATE_ACCUM_REANCHOR = "accumulator_reanchor_pending"            # Done while the source was unreadable; re-baseline on next read


# ═══════════════════════════════════════════════════════════════════════════════
# Default Values
# ═══════════════════════════════════════════════════════════════════════════════

# Hub defaults
DEFAULT_RETRY_INTERVAL = 30                                      # 30 minutes
DEFAULT_MAX_RETRIES = 3                                          # asks before escalation (was 5 when a
                                                                 # cycle cost two — see async_dismiss)
DEFAULT_ESCALATION_INTERVAL = 15                                 # 15 minutes during escalation
DEFAULT_RESPONSE_WINDOW = 15                                      # Minutes to keep the actionable response window open (mobile buttons live; voice is Amazon-capped shorter)
# Adaptive nag timing: the gap before the next nag is a jittered fraction of the
# time left until quiet hours, so nags spread out early (1-2h, randomized) and
# compress toward the cutoff. Never closer than MIN, never wider than MAX.
DEFAULT_NAG_MIN_GAP = 30                                          # minutes - floor between nags
DEFAULT_NAG_MAX_GAP = 120                                         # minutes - ceiling between nags
DEFAULT_NAG_FRACTION = 0.35                                       # gap ~= this fraction of the time until quiet
DEFAULT_NAG_JITTER = 0.3                                          # +/- randomness applied to the gap
DEFAULT_MAX_REPROMPTS = 2                                         # voice clarifications before giving up for the cycle
DEFAULT_MAX_ESCALATIONS = 3                                      # escalated asks before auto-skip (was 5,
                                                                 # same double-count)
DEFAULT_EARLIEST_RETRY_TIME = "10:00"                            # Restart at 10 AM after auto-skip
DEFAULT_ACTIONABLE = True                                        # Actionable by default
DEFAULT_MASTER_ENABLED = True                                    # Master switch on by default
DEFAULT_LEAD_TIMES = []                                          # No pre-notifications by default
DEFAULT_ALLOW_CRITICAL = False  # Never bypass DND unless explicitly opted in
DEFAULT_ANNOUNCE_WHEN_AWAY = False  # Personal reminders follow the person; household chores opt in
DEFAULT_NAG = True                                             # Nag until done by default
DEFAULT_MANDATORY = False                                        # Reminders are skippable unless marked mandatory
DEFAULT_QUIET_START = "22:00"                                    # 10 PM
DEFAULT_QUIET_END = "08:00"                                      # 8 AM

# Per-reminder defaults
DEFAULT_SCHEDULE_TYPE = "daily"
DEFAULT_SCHEDULE_TIME = "09:00"
DEFAULT_ENABLED = True
DEFAULT_ESCALATION_VOLUME = 0.8                                  # 80% volume during escalation
DEFAULT_CATCHUP_ON_ARRIVAL = True
DEFAULT_UNTIL_DONE = True                                        # Carry unfinished occurrences forward

# Message defaults
DEFAULT_PROMPT_MESSAGE = "Did you complete: {reminder_name}?"

# Confirmation phrases appended to ACTIONABLE prompts at send time, chosen at
# random each send so the question doesn't sound canned. Stored prompt_messages
# stay purely factual; the engine adds the "did you do it?" ask.
DEFAULT_QUESTION_PHRASES = [
    "Did you do it?",
    "Did you get to it?",
    "All taken care of?",
    "Is it done?",
    "Have you handled it?",
    "Did you take care of it?",
    "Done yet?",
    "Did you knock it out?",
]
# Birthdays aren't "did you do it" tasks — give them their own ask.
DEFAULT_BIRTHDAY_QUESTION_PHRASES = [
    "Did you reach out?",
    "Have you wished them a happy birthday?",
    "Did you send your wishes?",
]
# Response cue appended after the question on actionable prompts.
#
# NEVER advertise a bare "snooze" or "skip" here. Verified live 2026-08-17:
# the single word "snooze" is swallowed by Alexa before the skill sees it —
# she announces "Resuming Alexa Actionable Notifications", hands the session
# back, and the skill re-speaks the whole reminder. Say it again and it loops,
# which is what a household hears as "it snoozed and came straight back". What
# little text survives reaches us as gibberish (the test reply arrived as
# 'music'), so the router can't act on it either.
#
# Two-word forms are safe, because the skill's catch-all slot is an
# AMAZON.SearchQuery, which Amazon does not match against single words at all.
# Verified working: "snooze it", "remind me later", "snooze for two hours"
# (the last arrives as ResponseDuration, in seconds).
DEFAULT_RESPONSE_HINT = "Say yes, no, skip it, or snooze it."

# Every acknowledgement names the reminder it is acknowledging: a bare "All
# set, done" leaves you guessing which prompt you just answered, especially
# when two are live at once. `{subject}` is substituted with the reminder name
# by _send_ack — via str.replace, not str.format, so a pool string may carry
# other placeholders ({when}) or literal braces without blowing up. Never open
# a message WITH the placeholder: _send_ack lowercases the first character when
# it prefixes the responder's name.

# Spoken (and mobile) confirmation after a completion — rotated for variety.
DEFAULT_ACK_MESSAGES = [
    "Done — {subject} is checked off.",
    "Great, I've marked {subject} done.",
    "All set — {subject} is taken care of.",
    "Got it, {subject} is marked complete.",
    "Perfect, {subject} is handled.",
    "Nice — {subject} is off the list.",
    "Consider {subject} done.",
    "Awesome, I've crossed off {subject}.",
    "That's {subject} taken care of.",
    "Great job — {subject} is marked complete.",
    "Boom — {subject} is done.",
    "Thanks, {subject} is all done.",
]
# Spoken confirmation after a "no"/remind-later — reassures it'll come back.
DEFAULT_DISMISS_MESSAGES = [
    "No problem, I'll remind you about {subject} again later.",
    "Okay, I'll check back about {subject} soon.",
    "Sure, I'll bring {subject} up again later.",
    "No worries, I'll nudge you about {subject} again later.",
    "Alright, I'll remind you about {subject} in a bit.",
    "Got it, I'll ask about {subject} again later.",
    "Okay, I'll circle back on {subject}.",
    "No rush — I'll remind you about {subject} again.",
]

# Spoken when Alexa gets no usable answer but a mobile notification is still
# live — keeps the phone window open (see the switchboard wait-loop). Rotated.
DEFAULT_NO_ANSWER_MESSAGES = [
    "Okay, I'll leave {subject} on your phone.",
    "No problem — {subject} is on your phone if you want it.",
    "Alright, I've popped {subject} onto your phone.",
    "Sure, I'll leave {subject} on your phone for you.",
    "No worries, you can tap {subject} on your phone.",
    "Got it — {subject} is waiting on your phone.",
    "Okay, I'll leave {subject} on your phone for now.",
    "Alright, {subject} is on your phone whenever you're ready.",
]

# Spoken when a reply is not understood - re-opens the mic for another try.
# Rotated. Same rule as DEFAULT_RESPONSE_HINT: two-word forms only. This pool
# is what plays after Alexa has already eaten a bare "snooze", so advertising
# the bare word here is what turned one failed reply into a loop.
DEFAULT_REPROMPT_MESSAGES = [
    "Sorry, I did not catch that. You can say yes, no, skip it, or snooze it.",
    "Hmm, I missed that - say yes, no, skip it, or snooze it.",
    "I did not get that one. Yes, no, skip it, or snooze it?",
    "Let us try again - say yes, no, skip it, or snooze it.",
]

# Spoken when a reminder is snoozed by voice ("later"/"snooze") - {when} is the
# humanized delay (e.g. "an hour"). Rotated.
DEFAULT_SNOOZE_MESSAGES = [
    "Okay, I'll remind you about {subject} in {when}.",
    "Sure, I'll check back on {subject} in {when}.",
    "No problem — {subject} again in {when}.",
    "Alright, I'll nudge you about {subject} in {when}.",
    "Got it, I'll come back to {subject} in {when}.",
    "Sounds good, I'll ask about {subject} again in {when}.",
]

# Spoken when a reminder occurrence is skipped by voice ("skip it") - it stands
# down for this occurrence and returns at the next scheduled due date. Rotated.
DEFAULT_SKIP_MESSAGES = [
    "Okay, skipping {subject} this time. I'll remind you when it's next due.",
    "No problem, I'll skip {subject} and catch you at the next one.",
    "Sure, letting {subject} go - see you next time it's due.",
    "Alright, {subject} is skipped. I'll be back when it's next due.",
    "Got it, we'll skip {subject} this time.",
    "Okay, I'll pass on {subject} and remind you next time it comes around.",
]

# Spoken when a reminder is moved to a spoken date ("remind me Friday") - {when}
# is the humanized date (e.g. "Friday", "July 31"). Rotated.
DEFAULT_RESCHEDULE_MESSAGES = [
    "Okay, I'll remind you about {subject} on {when}.",
    "Sure, {subject} is moved to {when}.",
    "No problem, I'll bring {subject} up on {when}.",
    "Got it, {subject} is rescheduled to {when}.",
    "Alright, I'll wait until {when} for {subject}.",
]

# Spoken when a mandatory reminder is asked to skip/snooze/reschedule - those are
# refused, so explain rather than stay silent. Rotated.
DEFAULT_MANDATORY_MESSAGES = [
    "Sorry, {subject} is required - I can't skip it or put it off. I'll keep reminding you.",
    "That one's a must-do, so I can't move {subject}. I'll check back soon.",
    "Can't skip {subject} - it's required. I'll ask again a little later.",
    "Can't push {subject} back, it's important. I'll remind you again shortly.",
]

# Weekday mapping
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAY_LABELS = {
    "mon": "Monday",
    "tue": "Tuesday", 
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

# Monthly week patterns
MONTHLY_WEEKS = ["first", "second", "third", "fourth", "last"]
MONTHLY_WEEK_LABELS = {
    "first": "First",
    "second": "Second",
    "third": "Third",
    "fourth": "Fourth",
    "last": "Last",
}


# ═══════════════════════════════════════════════════════════════════════════════
# Services
# ═══════════════════════════════════════════════════════════════════════════════

SERVICE_MARK_DONE = "mark_done"
SERVICE_DISMISS = "dismiss"
SERVICE_SKIP_TODAY = "skip_today"
SERVICE_FORCE_PROMPT = "force_prompt"
SERVICE_SET_ACCUM_BASELINE = "set_accumulator_baseline"          # Set an accumulator reminder's baseline (data: entry_id, baseline)
SERVICE_SNOOZE = "snooze"                                        # Defer a reminder (data: entry_id, duration)
SERVICE_RESCHEDULE = "reschedule_next"                           # Move the next due date (data: entry_id, date)
SERVICE_CREATE = "create_reminder"                               # Create a reminder programmatically / by voice (returns entry_id)
SERVICE_UPDATE = "update_reminder"                               # Edit an existing reminder's config in place (returns what changed)
SERVICE_SET_MESSAGES = "set_messages"                            # Replace a reminder's prompt message list (data: entry_id, messages)