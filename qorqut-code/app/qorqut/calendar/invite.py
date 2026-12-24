"""The invite Signoff: a calendar change that tells other people waits for the owner.

Owner ruling 7: only events that invite OTHER people wait for a Signoff, and only when an AGENT makes the change (the
owner's own dashboard actions never do). "Invites other people" means:

* creating an event with at least one attendee who is not the connection's own address;
* editing an event so that people other than the owner are added, or will be sent an update (any change to an event
  that already has them reaches them: every provider write here sends updates to guests);
* deleting an event that has such attendees, because they are sent a cancellation.

Responding to an invitation (accept, decline or tentative) does not count, and neither does a change that only names the
owner's own address.

The rule is on for EVERY provider: any connection that names a provider holds its
invitations, Google (provider ``google``) or not (Fastmail names ``fastmail``). No provider is exempt.

Why this is one more tool and not a per-call Signoff on the four write tools: the operation engine decides Signoff per
operation, never per call. ``qorqut_operations/policy/resolver.py``:178 resolves a decision from the context, the
descriptor and the plan's targets -- never the arguments -- and a descriptor with a provider phase may not declare
Signoff support at all (``qorqut_operations/application/registry.py``:139-140). So ``calendar_event_create``,
``update`` and ``delete`` stay
immediate for everything that tells nobody else, refuse the change that does, and ``calendar_event_invite`` is the one
tool the owner holds: it is staged like any other proposal, its card shows the title, the time, the people invited and
what changes, and its application makes the same provider call with the frozen request key.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from qorqut_operations import local_time

# The one held tool, and the direct tool each of its actions stands in for.
INVITE = "calendar_event_invite"
TOOLS = {"create": "calendar_event_create", "edit": "calendar_event_update", "cancel": "calendar_event_delete"}
ACTIONS = tuple(TOOLS)
# What the owner reads in the queue: no address, no event title, nothing private in the list.
TITLES = {"create": "Invite people to a calendar event", "edit": "Change a calendar event with guests",
          "cancel": "Cancel a calendar event with guests"}
# One fixed refusal for every direct tool whose call would tell other people about the event.
HELD = "A calendar change that invites other people waits for the owner's Signoff: call calendar_event_invite"
# Why the held tool refuses: this connection does not hold invitations, or this change tells nobody else.
NOT_HELD = "This calendar provider does not hold calendar changes for the owner's Signoff: call {tool}"
ALONE = "This calendar change invites nobody else, so it needs no Signoff: call {tool}"
# The event fields a change may set, in the order the card reads them, and the words the card uses for each.
FIELDS = ("title", "start", "end", "timezone", "description", "location", "attendees", "recurrence", "reminders",
          "google_meet")
WORDS = {"title": "title", "start": "start", "end": "end", "timezone": "timezone", "description": "description",
         "location": "location", "attendees": "people", "recurrence": "recurrence", "reminders": "reminders",
         "google_meet": "Google Meet"}


def held(config):
    """Whether this connection's invitations wait for the owner's Signoff: every configured connection does."""
    return isinstance(config, dict) and bool(config.get("provider"))


def addresses(config):
    """The addresses a connection speaks for: the owner's own account, never another guest.

    Google connections carry the account address as ``email``; a Fastmail one as ``username`` with ``identities``."""
    values = [config.get("email"), config.get("username"), *(config.get("identities") or ())]
    return frozenset(value.strip().lower() for value in values if isinstance(value, str) and value.strip())


def _address(item):
    value = item.get("email") if isinstance(item, dict) else item
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def people(values):
    """The attendee addresses of a provider event, or of a tool's ``attendees`` list, lower-cased."""
    return frozenset(address for address in map(_address, values or ()) if address)


def others(values, own):
    """The people on an event who are not the connection's own address."""
    return frozenset(values) - frozenset(own)


def invites(action, arguments, current, own):
    """Whether this change tells people other than the connection's own address about the event."""
    if action == "create":
        return bool(others(people(arguments.get("attendees")), own))
    attending = people((current or {}).get("attendees"))
    if action == "cancel":
        return bool(others(attending, own))
    added = people((arguments.get("changes") or {}).get("attendees"))
    return bool(others(attending | added, own))


def _here(value, zone):
    """A start or end in the owner's time zone, which it names; an all-day date and a time without any zone stay as they are."""
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None and zone and "T" in value:
            moment = moment.replace(tzinfo=ZoneInfo(zone))
    except (ValueError, KeyError):
        return value
    return local_time.shown(moment) if moment.tzinfo else value


def _time(event):
    start, end, zone = event.get("start"), event.get("end"), event.get("timezone")
    if not start:
        return None
    value = " – ".join(_here(item, zone) for item in (start, end) if item)
    return f"{value} (event in {zone})" if zone and zone != local_time.current_timezone() else value


def _invited(action, before, arguments, own):
    """Everyone other than the owner who hears about this change: those on the event and anyone it adds."""
    attending = people(before.get("attendees"))
    if action == "create":
        added = people(arguments.get("attendees"))
    elif action == "edit":
        added = people((arguments.get("changes") or {}).get("attendees"))
    else:
        added = frozenset()
    return ", ".join(sorted(others(attending | added, own))) or None


def _changes(action, changes):
    if action == "create":
        return "New event"
    if action == "cancel":
        return "Cancelled: the invited people are told"
    named = [WORDS[name] for name in FIELDS if name in changes]
    return "Changed: " + ", ".join(named) if named else "Changed"


def card(action, arguments, current, own):
    """The four facts the owner decides on, as ``(field, before, after)``: title, time, people, what changes.

    A creation had no event before it and a cancellation leaves none after it, so the unreadable row is the removal the
    prepared-record convention already means ("Removed"). The people row is a statement, not a difference: it names
    everyone the change reaches, which is the fact his approval turns on."""
    changes = ({name: value for name, value in arguments.items() if name in FIELDS} if action == "create"
               else dict(arguments.get("changes") or ()) if action == "edit" else {})
    before = dict(current or {})
    after = {} if action == "cancel" else {**before, **changes}
    fields = (("title", before.get("title"), after.get("title")),
              ("time", _time(before), _time(after)),
              ("people_invited", None, _invited(action, before, arguments, own)),
              ("what_changes", None, _changes(action, changes)))
    return tuple(field for field in fields if field[1] != field[2])


def mutation(action, arguments):
    """The provider operation this approved invitation makes and its own argument shape, as the adapter takes them."""
    if action == "create":
        return "calendar_event_create", {name: value for name, value in arguments.items()
                                         if name not in ("connection_id", "action", "task")}
    common = {"calendar_id": arguments["calendar_id"], "event_id": arguments["event_id"],
              "revision": arguments["revision"]}
    if action == "edit":
        return "calendar_event_update", {**common, "changes": dict(arguments["changes"])}
    return "calendar_event_delete", common
