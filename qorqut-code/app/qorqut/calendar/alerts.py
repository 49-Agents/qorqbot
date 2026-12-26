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

from . import invite

LOG = logging.getLogger(__name__)

LEADS = (15, 5)  # minutes before the start
FETCH_SECONDS = 120.0  # at most one calendar read in this time
STALE_SECONDS = 600.0  # an older read makes and cancels nothing
AROUND = timedelta(hours=2)  # how far before and after now events are read
PAGES = 10
NAMESPACE = uuid.UUID("5d0e2f6a-1c3b-4b8e-9a77-3f1c0b6d8e21")
STATE_FILE = "calendar-alerts.json"  # {reminder id: event start}


def event_start(value):
    """A timed start as UTC (a floating time is in the installation's zone); None for a date or a non-time."""
    if not isinstance(value, str) or len(value) <= 10:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=local_time.current_zone())
    return moment.astimezone(timezone.utc)


def event_pages(provider, window, limit):
    """The pages of one ``events`` window, then None if more remain after ``limit`` pages."""
    cursor = None
    for _ in range(limit):
        page = provider.events({**window, "cursor": cursor} if cursor else window)
        yield page
        cursor = page.get("next_cursor")
        if not cursor:
            return
    yield None


def own_addresses(settings):
    identities = settings.get("identities")
    return set(invite.addresses({**settings, "identities": identities if isinstance(identities, list) else ()}))


def declined(event, addresses):
    return any(isinstance(row, dict) and row.get("status") == "declined" and str(row.get("email", "")).lower() in addresses
               for row in event.get("attendees") or [])


def clock_text(when):
    local = when.astimezone(local_time.current_zone())
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def alerts(read):
    """``{reminder id: {"at", "start", "text"}}`` for each lead of each timed, live event of a read."""
    wanted = {}
    for event in read["events"]:
        start = event_start(event.get("start"))
        if start is None or event.get("status") == "cancelled" or declined(event, read["addresses"]):
            continue
        title = " ".join(str(event.get("title") or "").split()) or "Untitled event"
        key = f"{timing.stamp(start)}|{title.casefold()}"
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

    def kick(self):
        with self.lock:
            now = self.monotonic()
            if self.fetching or (self.kicked is not None and now - self.kicked < FETCH_SECONDS):
                return
            self.fetching, self.kicked = True, now
        self.spawn(self._fetch)

    def _fetch(self):
        read = None
        try:
            read = self.fetch()
        except Exception:
            LOG.debug("Calendar alert read failed", exc_info=True)
        with self.lock:
            self.fetching, self.read = False, read or self.read

    def fetch(self):
        calendar = getattr(self.runtime, "calendar", None)
        if calendar is None:
            return None
        now = self.clock()
        window = {"start": timing.stamp(now - AROUND), "end": timing.stamp(now + AROUND), "limit": 200}
        config = calendar.config()
        events, addresses, complete = [], set(), True
        for connection_id, settings in config.items():
            addresses |= own_addresses(settings if isinstance(settings, dict) else {})
            try:
                with calendar.provider(connection_id, config) as provider:
                    for listed in provider.calendars():
                        origin = {"connection_id": connection_id, "calendar_id": listed["id"]}
                        for page in event_pages(provider, {**window, "calendar_id": listed["id"]}, PAGES):
                            if page is None:
                                complete = False
                            else:
                                events.extend({**event, **origin} for event in page.get("events", []))
            except Exception:
                # Its events are then neither made nor cancelled.
                LOG.debug("Calendar alert read skipped %s", connection_id, exc_info=True)
                complete = False
        return {"at": now, "monotonic": self.monotonic(), "events": events, "addresses": addresses, "complete": complete}

    def tracked(self):
        try:
            saved = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        except (OSError, ValueError):
            return {}
        return {key: value for key, value in saved.items() if isinstance(value, str)} if isinstance(saved, dict) else {}

    def remember(self, tracked):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            private_files.replace_entry(self.state_path.parent, self.state_path.name,
                                        json.dumps(tracked, sort_keys=True).encode(),
                                        mode=0o600, prefix=".calendar-alerts-", chmod=False)
        except Exception:  # best effort: a lost id is kept again while its event is still listed
            LOG.debug("Calendar alert ids not saved", exc_info=True)

    @staticmethod
    def withdrawn(uow, identity):
        """Whether ``apply`` (which names no actor) cancelled this reminder before it ever fired."""
        return uow.connection.execute(
            "SELECT 1 FROM schedules WHERE id=? AND status='ended' AND updated_by IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM reminder_occurrences WHERE reminder_id=schedules.id)",
            (identity,)).fetchone() is not None

    def apply(self, uow):
        self.kick()
        with self.lock:
            read = self.read
        if read is not None and self.monotonic() - read["monotonic"] >= STALE_SECONDS:
            read = None
        tracked = self.tracked()
        if not read and not tracked:
            return
        installation = uow.repository("installation").get("service")
        owner = installation and installation["owner_principal_id"]
        if not owner or not is_active_installation_owner(uow, owner, "human"):
            return
        service = self.runtime.reminders
        ctx = service.app.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow)
        now = service.clock()
        wanted = alerts(read) if read else {}
        before = dict(tracked)
        for identity, alert in wanted.items():
            row = service.load(uow, identity)
            if alert["at"] > now and (row is None or self.withdrawn(uow, identity)):
                when = {"kind": "once", "at": timing.stamp(alert["at"])}
                try:
                    if row is None:
                        item = {"id": identity, "text": alert["text"], "time_critical": True}
                        service.create(uow, ctx, item, when, now=now)
                    else:
                        service.schedule_update(uow, row, {
                            "when_json": service.normalize_when(when, now), "status": "active",
                            "paused_reason": None, "paused_by": None}, owner, now)
                except DomainError as error:
                    # Raised before any write, so one unmakeable alert need not roll back the pass.
                    if error.code != "validation_error":
                        raise
                    LOG.debug("Calendar alert %s not made", identity, exc_info=True)
                    continue
                tracked[identity] = timing.stamp(alert["start"])
            elif row is not None and row["sched_status"] != "ended":
                tracked.setdefault(identity, timing.stamp(alert["start"]))  # again, should the saved ids be lost
                if row["state"] != "due" and row["text"] != alert["text"]:
                    service.edit(uow, ctx, identity, {"text": alert["text"]}, None, row["revision"])
        for identity, started in list(tracked.items()):
            start = timing.parse_at(started)
            # Only a complete read shows an event gone: cancelled, declined, moved or deleted.
            gone = read and read["complete"] and identity not in wanted and start > read["at"] - AROUND
            if gone or start <= now:
                row = service.load(uow, identity)
                if row is not None and row["sched_status"] != "ended":
                    service.cancel_row(uow, row, None, now)
                del tracked[identity]
        if tracked != before:
            self.remember(tracked)
