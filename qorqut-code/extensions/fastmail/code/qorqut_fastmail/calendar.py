"""Fastmail CalDAV calendar provider, registered with the host's narrow calendar-provider seam.

The host keeps the ``calendar_*`` public operations, the Google adapter and the shared ``Provider`` base; this module only
adds the ``fastmail`` connection type (CalDAV with a calendar app password) for a Qorqbot host that selects the optional
Fastmail extension. Without the extension a ``fastmail`` connection reports ``provider_unavailable``."""

from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlsplit
import threading
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError

from qorqut.calendar.providers import Provider, instant, invalid, validate_event, window

DAV = "DAV:"
CAL = "urn:ietf:params:xml:ns:caldav"
CYRUS = "http://cyrusimap.org/ns/"
FASTMAIL = "https://caldav.fastmail.com"
# The refusal for a calendar Fastmail only syncs from another service: that service emails the guests, not this connection.
SYNCED = ("Guests on the calendar \"{name}\" are invited by the service it is synced from (for a Google calendar, Google), "
          "not by this Fastmail connection, which cannot report whether they were told. Make this change through that "
          "account's own calendar connection (see calendar_calendars_list). If that account is not connected, tell the "
          "owner it must be connected before guests can be invited on this calendar; you may still add the event without "
          "guests.")
# The principal and calendar-home URLs each connection found once. Calendar names and events are never kept here.
DISCOVERY = {}
DISCOVERY_LOCK = threading.Lock()
# An answer that can mean a remembered URL is no longer the right one; the connection then discovers it once more.
REMEMBERED_URL_ERRORS = {"not_found", "forbidden", "calendar_auth_required"}


def email_of(value):
    """The address of an ORGANIZER or ATTENDEE; the scheme may be in capitals (Outlook writes ``MAILTO:``)."""
    value = str(value)
    return value[len("mailto:"):] if value.lower().startswith("mailto:") else value


def forget_discovery():
    """Forget the remembered principal and calendar-home URLs of every connection."""
    with DISCOVERY_LOCK:
        DISCOVERY.clear()


class FastmailCalendar(Provider):
    def __init__(self, identity, config, *, transport=None):
        super().__init__(identity, config, transport=transport)
        # Each calendar's display name and whether another service supplies its guests, read with the list and kept for
        # this adapter only: a later call reads Fastmail again.
        self.calendars_seen = {}

    def __enter__(self):
        try:
            self.client.auth = (self.config["username"], self.config["app_password"])
        except KeyError:
            self.client.close()
            raise DomainError("invalid_configuration", "Fastmail Calendar needs a username and calendar app password") from None
        return self

    @property
    def identities(self):
        return self.config.get("identities", [self.config["username"]])

    def other_people(self, values):
        """Whether these addresses (strings or event attendee rows) include anyone but the connection's own."""
        own = {address.lower() for address in self.identities}
        return any(str(value.get("email", "") if isinstance(value, dict) else value).lower() not in own
                   for value in values or ())

    def scheduling(self, calendar_id):
        """The calendar's display name and whether another service invites its guests, read from the home once per adapter;
        None when the listing does not have it. The key is the calendar URL the listing itself uses."""
        url = self.url(calendar_id)
        if url not in self.calendars_seen:
            self.calendars()
        return self.calendars_seen.get(url)

    def own_guests(self, calendar_id):
        """Whether this connection invites the calendar's guests itself; False for a calendar it only syncs."""
        found = self.scheduling(calendar_id)
        return found is not None and not found["synced"]

    def guest_changes(self, calendar_id):
        """None when this connection itself invites the calendar's guests, else the text to give the agent."""
        found = self.scheduling(calendar_id)
        if found is None:
            raise DomainError("not_found", "No such calendar on this Fastmail connection")
        return None if not found["synced"] else SYNCED.format(name=found["name"])

    @staticmethod
    def url(href):
        url = urljoin(FASTMAIL + "/", href)
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "caldav.fastmail.com" or parsed.query or parsed.fragment
                or any(part in {".", ".."} for part in unquote(parsed.path).split("/"))):
            invalid("Use a Fastmail calendar ID returned by calendar_calendars_list")
        return url

    def event_url(self, calendar_id, event_id):
        base, url = self.url(calendar_id), self.url(event_id)
        if not base.endswith("/") or not url.startswith(base) or "/" in unquote(url[len(base):]) or url == base:
            invalid("Event must belong to the selected calendar")
        return url

    def created_url(self, calendar_id, request_key):
        """Where a create sent with this request key puts its event."""
        return self.url(calendar_id).rstrip("/") + "/" + request_key + ".ics"

    def find_created(self, calendar_id, request_key):
        return self.get(calendar_id, self.created_url(calendar_id, request_key))

    def xml(self, method, url, body, depth="0"):
        response = self.request(method, url, content=body,
                                headers={"Content-Type": "application/xml; charset=utf-8", "Depth": depth})
        try:
            return ET.fromstring(response.content)
        except ET.ParseError:
            raise DomainError("calendar_provider_error", "Invalid CalDAV response") from None

    def propfind(self, url, prop, depth="0"):
        return self.xml("PROPFIND", url, f'<d:propfind xmlns:d="DAV:" xmlns:c="{CAL}"><d:prop>{prop}</d:prop></d:propfind>', depth)

    @property
    def discovery_key(self):
        """The server and login the remembered URLs belong to; the password is never part of the key."""
        return FASTMAIL, self.config["username"]

    def remembered(self):
        with DISCOVERY_LOCK:
            return DISCOVERY.get(self.discovery_key)

    def discover(self):
        """Find the principal and calendar-home URLs, remember them and return them."""
        root = self.propfind(FASTMAIL + "/dav/", "<d:current-user-principal/>")
        principal = root.findtext(f".//{{{DAV}}}current-user-principal/{{{DAV}}}href")
        if not principal:
            raise DomainError("calendar_provider_error", "Fastmail did not return a calendar principal")
        root = self.propfind(self.url(principal), "<c:calendar-home-set/>")
        home = root.findtext(f".//{{{CAL}}}calendar-home-set/{{{DAV}}}href")
        if not home:
            raise DomainError("calendar_provider_error", "Fastmail did not return a calendar home")
        found = self.url(principal), self.url(home)
        with DISCOVERY_LOCK:
            DISCOVERY[self.discovery_key] = found
        return found

    def listing(self, home):
        """The calendars under the home, read fresh on every call."""
        root = self.propfind(home, '<d:displayname/><d:resourcetype/><d:current-user-privilege-set/>'
                                   '<n:scheduling-enabled xmlns:n="http://cyrusimap.org/ns/"/>', "1")
        rows = []
        for response in root.findall(f"{{{DAV}}}response"):
            if response.find(f".//{{{CAL}}}calendar") is None:
                continue
            href = response.findtext(f"{{{DAV}}}href")
            url = self.url(href)
            name = response.findtext(f".//{{{DAV}}}displayname") or href
            # Fastmail marks a calendar it only syncs from another service with scheduling-enabled=F: that service invites
            # the guests, so this connection cannot say whether they were told.
            synced = (response.findtext(f".//{{{CYRUS}}}scheduling-enabled") or "").strip().upper() == "F"
            self.calendars_seen[url] = {"name": name, "synced": synced}
            rows.append({"connection_id": self.identity, "id": url, "provider": "fastmail", "provider_name": "Fastmail",
                         "name": name, "organizers": self.identities,
                         "guest_invitations": "synced_service" if synced else "this_connection",
                         "writable": response.find(f".//{{{DAV}}}write") is not None})
        return rows

    def calendars(self):
        """List the calendars, reusing the remembered discovery URLs and finding them again once when they fail."""
        found = self.remembered()
        if found is not None:
            try:
                return self.listing(found[1])
            except DomainError as error:
                if error.code not in REMEMBERED_URL_ERRORS:
                    raise
                with DISCOVERY_LOCK:
                    DISCOVERY.pop(self.discovery_key, None)
        return self.listing(self.discover()[1])

    @staticmethod
    def parse(data):
        from icalendar import Calendar
        try:
            return Calendar.from_ical(data)
        except (ValueError, TypeError):
            raise DomainError("calendar_provider_error", "Invalid calendar event") from None

    def normalize(self, component, calendar_id, href, revision):
        def dt(name):
            prop = component.get(name)
            return prop.dt.isoformat() if prop is not None else ""
        attendees = component.get("ATTENDEE", [])
        if not isinstance(attendees, list):
            attendees = [attendees]
        recurrence = []
        for name in ("RRULE", "EXDATE", "RDATE"):
            values = component.get(name, [])
            for value in values if isinstance(values, list) else [values]:
                params = value.params.to_ical().decode()
                recurrence.append(name + (";" + params if params else "") + ":" + value.to_ical().decode())
        reminders = []
        for alarm in component.subcomponents:
            trigger = alarm.get("TRIGGER")
            if alarm.name == "VALARM" and str(alarm.get("ACTION", "")) == "DISPLAY" and trigger and isinstance(trigger.dt, timedelta):
                reminders.append(int(-trigger.dt.total_seconds() / 60))
        start = component.get("DTSTART")
        zone = str(start.params.get("TZID", "")) if start is not None else ""
        if not zone and start is not None and isinstance(start.dt, datetime) and start.dt.utcoffset() == timedelta():
            zone = "UTC"
        end = dt("DTEND")
        if not end and start is not None:
            duration = component.decoded("DURATION", timedelta(days=1) if type(start.dt) is date else timedelta())
            end = (start.dt + duration).isoformat()
        return self.shape({"id": href, "revision": revision, "uid": str(component.get("UID", "")),
            "title": str(component.get("SUMMARY", "")), "start": dt("DTSTART"), "end": end,
            "timezone": zone,
            "description": str(component.get("DESCRIPTION", "")), "location": str(component.get("LOCATION", "")),
            "organizer": email_of(component.get("ORGANIZER", "")),
            "attendees": [{"email": email_of(a), "status": str(a.params.get("PARTSTAT", "NEEDS-ACTION")).lower().replace("needs-action", "needsAction")} for a in attendees],
            "recurrence": recurrence, "recurrence_edit_scope": "series", "series_id": href if component.get("RECURRENCE-ID") is not None or recurrence else None,
            "reminders": reminders, "default_reminders": False,
            "status": str(component.get("STATUS", "CONFIRMED")).lower(), "meet_url": ""}, calendar_id)

    def events(self, args):
        start, end = window(args)
        utc = lambda t: t.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        root = self.xml("REPORT", self.url(args["calendar_id"]), f'''<c:calendar-query xmlns:d="DAV:" xmlns:c="{CAL}">
          <d:prop><d:getetag/><c:calendar-data><c:expand start="{utc(start)}" end="{utc(end)}"/></c:calendar-data></d:prop>
          <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"><c:time-range start="{utc(start)}" end="{utc(end)}"/></c:comp-filter></c:comp-filter></c:filter>
          </c:calendar-query>''', "1")
        rows = []
        for response in root.findall(f"{{{DAV}}}response"):
            data = response.findtext(f".//{{{CAL}}}calendar-data")
            if not data:
                continue
            href = self.event_url(args["calendar_id"], response.findtext(f"{{{DAV}}}href"))
            for event in self.parse(data).walk("VEVENT"):
                row = self.normalize(event, args["calendar_id"], href, response.findtext(f".//{{{DAV}}}getetag") or "")
                rows.append(self.with_delivery(args["calendar_id"], event, row))
        rows.sort(key=lambda r: (r["start"], r["id"]))
        try:
            offset = int(args.get("cursor", "0"))
            if offset < 0:
                raise ValueError
        except ValueError:
            invalid("Invalid calendar page cursor")
        limit = args.get("limit", 100)
        return {"events": rows[offset:offset + limit], "next_cursor": str(offset + limit) if len(rows) > offset + limit else None}

    def raw(self, calendar_id, event_id):
        response = self.request("GET", self.event_url(calendar_id, event_id))
        return self.parse(response.content), response.headers.get("etag", "")

    @staticmethod
    def master(document):
        events = document.walk("VEVENT")
        if not events:
            raise DomainError("calendar_provider_error", "Resource contains no event")
        return next((e for e in events if "RECURRENCE-ID" not in e), events[0])

    def get(self, calendar_id, event_id):
        document, revision = self.raw(calendar_id, event_id)
        event = self.normalize(self.master(document), calendar_id, event_id, revision)
        return self.with_delivery(calendar_id, self.master(document), event)

    def edit(self, document, event, fields):
        from icalendar import Alarm, Calendar, vCalAddress
        if fields.get("google_meet"):
            invalid("Automatic Google Meet links require a Google event; put a supplied meeting link in location for Fastmail")
        for source, name in (("title", "SUMMARY"), ("description", "DESCRIPTION"), ("location", "LOCATION")):
            if source in fields:
                event.pop(name, None)
                event.add(name, fields[source])
        for name in ("start", "end"):
            property_name = "DT" + name.upper()
            if name not in fields and not (fields.get("timezone") and event.get(property_name) is not None):
                continue
            value = instant(fields[name]) if name in fields else event[property_name].dt
            if isinstance(value, datetime) and fields.get("timezone"):
                value = value.astimezone(ZoneInfo(fields["timezone"]))
            event.pop(property_name, None)
            event.add(property_name, value)
            if name == "end":
                event.pop("DURATION", None)
        if "attendees" in fields:
            previous = event.get("ATTENDEE", [])
            previous = previous if isinstance(previous, list) else [previous]
            existing = {str(a).lower(): a for a in previous}
            event.pop("ATTENDEE", None)
            for email in fields["attendees"]:
                address = existing.get("mailto:" + email.lower())
                if address is None:
                    address = vCalAddress("mailto:" + email)
                    address.params.update({"PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE"})
                event.add("ATTENDEE", address)
        if "recurrence" in fields:
            for name in ("RRULE", "EXDATE", "RDATE"):
                event.pop(name, None)
            if fields["recurrence"]:
                parsed = Calendar.from_ical("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n" + "\r\n".join(fields["recurrence"]) + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
                for name, value in self.master(parsed).items():
                    event[name] = value
            else:
                document.subcomponents = [c for c in document.subcomponents if c.name != "VEVENT" or c is event]
        if "reminders" in fields:
            event.subcomponents = [c for c in event.subcomponents if c.name != "VALARM"]
            for minutes in fields["reminders"]:
                alarm = Alarm()
                alarm.add("ACTION", "DISPLAY")
                alarm.add("DESCRIPTION", str(event.get("SUMMARY", "Reminder")))
                alarm.add("TRIGGER", -timedelta(minutes=minutes))
                event.add_component(alarm)

    def mutate(self, operation, args):
        from icalendar import Calendar, Event, vCalAddress
        calendar_id = args["calendar_id"]
        creating = operation == "calendar_event_create"
        if creating:
            validate_event(args)
            organizer = args.get("organizer", self.identities[0])
            if organizer.lower() not in {a.lower() for a in self.identities}:
                invalid("Use a configured Fastmail organizer address")
            url = self.created_url(calendar_id, args["request_key"])
            document, event = Calendar(), Event()
            document.add("PRODID", "-//Qorqut//Calendar//EN")
            document.add("VERSION", "2.0")
            document.add_component(event)
            event.add("UID", args["request_key"] + "@qorqut")
            event.add("ORGANIZER", vCalAddress("mailto:" + organizer))
            event.add("X-QORQUT-REQUEST", self.fingerprint(args))
            self.edit(document, event, args)
            headers = {"If-None-Match": "*"}
        else:
            url = self.event_url(calendar_id, args["event_id"])
            document, revision = self.raw(calendar_id, args["event_id"])
            if not revision or revision != args["revision"]:
                raise DomainError("revision_conflict", "Read the event again before changing it")
            headers = {"If-Match": revision}
            event = self.master(document)
            if operation == "calendar_event_delete":
                self.request("DELETE", url, headers=headers)
                return {"deleted": True, "event_id": args["event_id"]}
            if operation == "calendar_event_respond":
                if args["attendee"].lower() not in {a.lower() for a in self.identities}:
                    invalid("Respond using a configured Fastmail address")
                attendees = event.get("ATTENDEE", [])
                attendees = attendees if isinstance(attendees, list) else [attendees]
                found = [a for a in attendees if str(a).lower() == "mailto:" + args["attendee"].lower()]
                if not found:
                    invalid("This address is not an attendee")
                found[0].params["PARTSTAT"] = args["response"].upper()
            else:
                fields = args["changes"]
                current = self.normalize(event, calendar_id, url, revision)
                validate_event({**current, **fields})
                # Preserve the series timezone when changing its times.
                fields = {**fields, **({"timezone": current["timezone"]} if current["timezone"] and "timezone" not in fields else {})}
                self.edit(document, event, fields)
                event["SEQUENCE"] = int(event.get("SEQUENCE", 0)) + 1
        event.pop("DTSTAMP", None)
        event.add("DTSTAMP", datetime.now(timezone.utc))
        response = self.request("PUT", url, content=document.to_ical(),
            headers={**headers, "Content-Type": "text/calendar; charset=utf-8"}, allowed=(412,) if creating else ())
        try:
            if response.status_code == 412:
                existing, _ = self.raw(calendar_id, url)
                if str(self.master(existing).get("X-QORQUT-REQUEST", "")) != self.fingerprint(args):
                    raise DomainError("idempotency_conflict", "That calendar request key already created a different event")
            document, revision = self.raw(calendar_id, url)
            event = self.normalize(self.master(document), calendar_id, url, revision)
            if operation != "calendar_event_respond":
                event = self.with_delivery(calendar_id, self.master(document), event)
        except DomainError as error:
            # The write was answered, so a failure to read it back refuses nothing; a different event under the key does.
            error.accepted = error.code != "idempotency_conflict"
            raise
        return {"event": event}

    def with_delivery(self, calendar_id, component, event):
        """Add each attendee's delivery to an event on a calendar Fastmail schedules itself; a synced calendar has none."""
        if self.other_people(event.get("attendees")) and self.own_guests(calendar_id):
            return self.deliveries(component, event)
        return event

    @staticmethod
    def delivery(code):
        """RFC 6638 3.2.9 SCHEDULE-STATUS: 1.1 and 1.2 sent, 1.0 pending, 3.x and 5.x failed, anything else unknown."""
        value = str(code or "").split(";", 1)[0].strip()
        if value in {"1.1", "1.2"}:
            return "sent"
        if value == "1.0":
            return "pending"
        if value.split(".", 1)[0] in {"3", "5"}:
            return "failed"
        return "unknown"

    def deliveries(self, component, event):
        """The event read back after a change, each attendee's delivery added from its SCHEDULE-STATUS parameter."""
        codes = {}
        rows = component.get("ATTENDEE", [])
        rows = rows if isinstance(rows, list) else [rows]
        for row in rows:
            code = row.params.get("SCHEDULE-STATUS")
            codes[email_of(row).lower()] = str(code) if code is not None else None
        attendees = []
        for attendee in event.get("attendees", []):
            code = codes.get(attendee["email"].lower())
            attendee = {**attendee, "delivery": self.delivery(code)}
            if code is not None:
                attendee["delivery_code"] = code
            attendees.append(attendee)
        return {**event, "attendees": attendees}
