"""Time-critical owner reminders 15 and 5 minutes before each timed calendar event.

A background read (one daemon thread, at most every ``FETCH_SECONDS``) asks every configured calendar connection for the
events around now and keeps the answer in memory. It never writes. The inbox reconcile pass calls ``apply`` inside its
write unit, and that turns the latest read into reminders: a one-off, time-critical reminder to the installation owner at
each lead time still ahead (a one-off ``message`` schedule plus its reminder payload, made through the reminder service: no
card). Its id comes from the event's start, its title and the lead, not from the connection or calendar it was read from,
so a pass that runs twice, a later read of the same event, or the same event seen through two connections (a Google
calendar that Fastmail also shows) makes one reminder. The reminders are delivered like any other owner reminder: the owner's
transport (Telegram), the Focus bell and the dashboard's alert sound.

A reminder whose event was cancelled, declined, moved or deleted is cancelled, and so is one whose event has started
(its due card has done its work). When the event comes back to that start, a reminder cancelled here is scheduled again
unless it has already fired; one the owner cancelled stays cancelled. The ids made here are kept in a small private file, so
those are found again after a restart. All-day events get no reminder."""
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
import uuid

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

from qorqut.management.identity import is_active_installation_owner
from qorqut.reminders import timing

LOG = logging.getLogger(__name__)

LEADS = (15, 5)                     # minutes before the start
FETCH_SECONDS = 120.0               # one calendar read at most this often
STALE_SECONDS = 600.0               # an older read makes and cancels nothing
BEHIND, AHEAD = timedelta(hours=2), timedelta(hours=2)
PAGES = 10
NAMESPACE = uuid.UUID("5d0e2f6a-1c3b-4b8e-9a77-3f1c0b6d8e21")
STATE_FILE = "calendar-alerts.json"


def event_start(value):
    """The start of a timed event as UTC, or None for an all-day event or a value that is not a time. A time without an
    offset (a floating time) is read in the installation's time zone."""
    if not isinstance(value, str) or len(value) <= 10:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_time.current_zone())
    return parsed.astimezone(timezone.utc)


def own_addresses(settings):
    found = settings.get("identities") if isinstance(settings.get("identities"), list) else []
    found = [*found, settings.get("username"), settings.get("email")]
    return {value.strip().lower() for value in found if isinstance(value, str) and value.strip()}


def declined(event, addresses):
    return any(isinstance(a, dict) and str(a.get("email", "")).lower() in addresses and a.get("status") == "declined"
               for a in event.get("attendees") or [])


def clock_text(when):
    local = when.astimezone(local_time.current_zone())
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def alerts(read):
    """``{reminder id: {"at", "start", "text"}}`` for every lead of every timed, live event in a read."""
    wanted = {}
    for event in read["events"]:
        start = event_start(event.get("start"))
        if start is None or event.get("status") == "cancelled" or declined(event, read["addresses"]):
            continue
        title = " ".join(str(event.get("title") or "").split()) or "Untitled event"
        # One reminder per start and title: copies of one event read through several connections or calendars carry
        # different ids, and two reminders with the same time and text tell the owner nothing more than one.
        key = "|".join((timing.stamp(start), title.casefold()))
        for lead in LEADS:
            text = f"In {lead} min: {title} at {clock_text(start)}"
            wanted[str(uuid.uuid5(NAMESPACE, f"{key}|{lead}"))] = {
                "at": start - timedelta(minutes=lead), "start": start,
                "text": text if len(text) <= 240 else text[:239] + "…"}
    return wanted


class CalendarAlerts:
    def __init__(self, runtime, *, state_path=None, clock=None, monotonic=time.monotonic, spawn=None):
        self.runtime = runtime
        self.state_path = state_path or runtime.paths.runtime / STATE_FILE
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.monotonic = monotonic
        self.spawn = spawn or (lambda target: threading.Thread(target=target, name="calendar-alerts", daemon=True).start())
        self.lock = threading.Lock()
        self.fetching, self.kicked, self.read = False, None, None

    # ----- the background read -----------------------------------------------------------------------------------

    def kick(self):
        """Start one calendar read when none runs and the last began ``FETCH_SECONDS`` ago or more. Never waits."""
        with self.lock:
            now = self.monotonic()
            if self.fetching or (self.kicked is not None and now - self.kicked < FETCH_SECONDS):
                return
            self.fetching, self.kicked = True, now
        self.spawn(self._fetch)

    def _fetch(self):
        try:
            read = self.fetch()
        except Exception:
            LOG.debug("Calendar alert read failed", exc_info=True)
            read = None
        with self.lock:
            self.fetching = False
            if read is not None:
                self.read = read

    def fetch(self):
        calendar = getattr(self.runtime, "calendar", None)
        if calendar is None:
            return None
        now = self.clock()
        window = {"start": timing.stamp(now - BEHIND), "end": timing.stamp(now + AHEAD), "limit": 200}
        config = calendar.config()
        events, addresses, complete = [], set(), True
        for connection_id, settings in config.items():
            addresses |= own_addresses(settings if isinstance(settings, dict) else {})
            try:
                with calendar.provider(connection_id, config) as provider:
                    for listed in provider.calendars():
                        cursor = None
                        for _ in range(PAGES):
                            page = provider.events({**window, "calendar_id": listed["id"], **({"cursor": cursor} if cursor else {})})
                            events.extend({**event, "connection_id": connection_id, "calendar_id": listed["id"]}
                                          for event in page.get("events", []))
                            cursor = page.get("next_cursor")
                            if not cursor:
                                break
                        else:
                            complete = False
            except Exception:
                # One connection that cannot be read leaves the others; its events are neither made nor cancelled.
                LOG.debug("Calendar alert read skipped %s", connection_id, exc_info=True)
                complete = False
        return {"at": now, "monotonic": self.monotonic(), "events": events, "addresses": addresses, "complete": complete}

    # ----- the reconcile part ------------------------------------------------------------------------------------

    def tracked(self):
        try:
            saved = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        except (OSError, ValueError, UnicodeError):
            return {}
        return {key: value for key, value in saved.items() if isinstance(value, str)} if isinstance(saved, dict) else {}

    def remember(self, tracked):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            private_files.replace_entry(self.state_path.parent, self.state_path.name, json.dumps(tracked, sort_keys=True).encode(),
                                        mode=0o600, prefix=".calendar-alerts-", chmod=False)
        except Exception:
            # Best effort: a lost id is kept again on the next read that still lists its event.
            LOG.debug("Calendar alert ids not saved", exc_info=True)

    @staticmethod
    def withdrawn(uow, identity):
        """Whether ``apply`` cancelled this reminder (it names no actor; a person or agent is named) before it ever fired."""
        return uow.connection.execute(
            "SELECT 1 FROM schedules WHERE id=? AND status='ended' AND updated_by IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM reminder_occurrences WHERE reminder_id=schedules.id)", (identity,)).fetchone() is not None

    def apply(self, uow):
        """Make the reminders the latest read asks for and cancel the ones it no longer does; start the next read."""
        self.kick()
        with self.lock:
            read = self.read
        fresh = read is not None and self.monotonic() - read["monotonic"] < STALE_SECONDS
        tracked = self.tracked()
        if not fresh and not tracked:
            return
        installation = uow.repository("installation").get("service")
        owner = installation and installation["owner_principal_id"]
        if not owner or not is_active_installation_owner(uow, owner, "human"):
            return
        service = self.runtime.reminders
        ctx = service.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        now = service.clock()
        wanted = alerts(read) if fresh else {}
        before = dict(tracked)
        for identity, alert in wanted.items():
            row = service.load(uow, identity)
            if alert["at"] > now and (row is None or self.withdrawn(uow, identity)):
                when = {"kind": "once", "at": timing.stamp(alert["at"])}
                try:
                    if row is None:
                        service.create(uow, ctx, {"id": identity, "text": alert["text"], "time_critical": True}, when, now=now)
                    else:
                        service.schedule_update(uow, row, {"when_json": service.normalize_when(when, now), "status": "active",
                                                           "paused_reason": None, "paused_by": None}, owner, now)
                except DomainError as error:
                    # One alert that cannot be made must never roll back the whole pass (it writes nothing before it raises).
                    if error.code != "validation_error":
                        raise
                    LOG.debug("Calendar alert %s not made", identity, exc_info=True)
                    continue
                tracked[identity] = timing.stamp(alert["start"])
            elif row is not None and row["sched_status"] != "ended":
                # Kept again if the saved ids were lost, so it is still cancelled once its event starts.
                tracked.setdefault(identity, timing.stamp(alert["start"]))
                if row["state"] != "due" and row["text"] != alert["text"]:
                    service.edit(uow, ctx, identity, {"text": alert["text"]}, None, row["revision"])
        # A complete fresh read that no longer has the event at that start: cancelled, declined, moved or deleted.
        window = read["at"] - BEHIND if fresh else None
        for identity, started in list(tracked.items()):
            start = timing.parse_at(started)
            gone = fresh and read["complete"] and identity not in wanted and start > window
            if not gone and start > now:
                continue
            row = service.load(uow, identity)
            if row is not None and row["sched_status"] != "ended":
                service.cancel_row(uow, row, None, now)
            del tracked[identity]
        if tracked != before:
            self.remember(tracked)


__all__ = ["CalendarAlerts", "LEADS", "alerts", "event_start"]
