from datetime import datetime
from zoneinfo import ZoneInfo

from qorqut_operations import local_time

INVITE = "calendar_event_invite"
TOOLS = {"create": "calendar_event_create", "edit": "calendar_event_update", "cancel": "calendar_event_delete"}
TITLES = {"create": "Invite people to a calendar event", "edit": "Change a calendar event with guests",
          "cancel": "Cancel a calendar event with guests"}
HELD = "A calendar change that invites other people waits for the owner's Signoff: call calendar_event_invite"
NOT_HELD = "This calendar provider does not hold calendar changes for the owner's Signoff: call {tool}"
ALONE = "This calendar change invites nobody else, so it needs no Signoff: call {tool}"
# Event fields a change may set, in the order the card names them, with the card's words.
FIELDS = {"title": "title", "start": "start", "end": "end", "timezone": "timezone", "description": "description",
          "location": "location", "attendees": "people", "recurrence": "recurrence", "reminders": "reminders",
          "google_meet": "Google Meet"}


def held(config):
    return isinstance(config, dict) and bool(config.get("provider"))


def _lowered(values):
    return frozenset(value.strip().lower() for value in values if isinstance(value, str) and value.strip())


def addresses(config):
    """The connection's own addresses (the owner's account), lower-cased."""
    return _lowered((config.get("email"), config.get("username"), *(config.get("identities") or ())))


def people(values):
    """Lower-cased addresses of an event's attendee rows or of a tool's ``attendees`` list."""
    return _lowered(item.get("email") if isinstance(item, dict) else item for item in values or ())


def _changes(action, arguments):
    return arguments if action == "create" else (arguments.get("changes") or {}) if action == "edit" else {}


def guests(action, arguments, current, own):
    """Everyone but the owner whom this change reaches: the event's present guests and any it adds."""
    added = people(_changes(action, arguments).get("attendees"))
    return (people((current or {}).get("attendees")) | added) - own


def _time(event):
    """Start and end in the owner's zone; dates and zoneless times stay as written."""
    start, end, zone = event.get("start"), event.get("end"), event.get("timezone")
    if not start:
        return None

    def shown(value):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None and zone and "T" in value:
                moment = moment.replace(tzinfo=ZoneInfo(zone))
        except (ValueError, KeyError):
            return value
        return local_time.shown(moment) if moment.tzinfo else value

    text = " – ".join(shown(value) for value in (start, end) if value)
    return f"{text} (event in {zone})" if zone and zone != local_time.current_timezone() else text


def card(action, arguments, current, own):
    """The ``(field, before, after)`` rows the owner decides on; unchanged rows are left out."""
    before, changes = dict(current or {}), _changes(action, arguments)
    after = {} if action == "cancel" else {**before, **changes}
    named = ", ".join(word for name, word in FIELDS.items() if name in changes)
    summary = {"create": "New event", "cancel": "Cancelled: the invited people are told",
               "edit": "Changed: " + named if named else "Changed"}[action]
    rows = (("title", before.get("title"), after.get("title")), ("time", _time(before), _time(after)),
            ("people_invited", None, ", ".join(sorted(guests(action, arguments, current, own))) or None),
            ("what_changes", None, summary))
    return tuple(row for row in rows if row[1] != row[2])


def mutation(action, arguments):
    """The provider operation of an approved invitation and its arguments."""
    if action == "create":
        sent = {name: value for name, value in arguments.items() if name not in ("connection_id", "action", "task")}
    else:
        sent = {name: arguments[name] for name in ("calendar_id", "event_id", "revision")}
        if action == "edit":
            sent["changes"] = dict(arguments["changes"])
    return TOOLS[action], sent
