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
SYNCED = ("Guests on the calendar \"{name}\" are invited by the service it is synced from (for a Google calendar, Google), "
          "not by this Fastmail connection, which cannot report whether they were told. Make this change through that "
          "account's own calendar connection (see calendar_calendars_list). If that account is not connected, tell the "
          "owner it must be connected before guests can be invited on this calendar; you may still add the event without "
          "guests.")
# (server, login) -> (principal URL, calendar-home URL)
DISCOVERY = {}
DISCOVERY_LOCK = threading.Lock()
REMEMBERED_URL_ERRORS = {"not_found", "forbidden", "calendar_auth_required"}
_NS = {"d": DAV, "c": CAL, "n": CYRUS}
_RECURRENCE = ("RRULE", "EXDATE", "RDATE")


def email_of(value):
    value = str(value)
    return value[7:] if value.lower().startswith("mailto:") else value


def forget_discovery():
    with DISCOVERY_LOCK:
        DISCOVERY.clear()


def _values(component, name):
    found = component.get(name, [])
    return found if isinstance(found, list) else [found]


def _replace(component, name, value):
    component.pop(name, None)
    component.add(name, value)


class FastmailCalendar(Provider):
    def __init__(self, identity, config, *, transport=None):
        super().__init__(identity, config, transport=transport)
        self.calendars_seen = {}    # calendar URL -> {"name", "synced"}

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

    def _own(self, address):
        return address.lower() in {own.lower() for own in self.identities}

    def other_people(self, values):
        """values: address strings or attendee rows."""
        return any(not self._own(str(value.get("email", "") if isinstance(value, dict) else value))
                   for value in values or ())

    def scheduling(self, calendar_id):
        url = self.url(calendar_id)
        if url not in self.calendars_seen:
            self.calendars()
        return self.calendars_seen.get(url)

    def own_guests(self, calendar_id):
        found = self.scheduling(calendar_id)
        return found is not None and not found["synced"]

    def guest_changes(self, calendar_id):
        """None when this connection invites the guests, else the refusal text."""
        if (found := self.scheduling(calendar_id)) is None:
            raise DomainError("not_found", "No such calendar on this Fastmail connection")
        return SYNCED.format(name=found["name"]) if found["synced"] else None

    @staticmethod
    def url(href):
        url = urljoin(FASTMAIL + "/", href)
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "caldav.fastmail.com" or parsed.query or parsed.fragment
                or {".", ".."} & set(unquote(parsed.path).split("/"))):
            invalid("Use a Fastmail calendar ID returned by calendar_calendars_list")
        return url

    def event_url(self, calendar_id, event_id):
        base, url = self.url(calendar_id), self.url(event_id)
        if not base.endswith("/") or not url.startswith(base) or "/" in unquote(url[len(base):]) or url == base:
            invalid("Event must belong to the selected calendar")
        return url

    def created_url(self, calendar_id, request_key):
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
        return FASTMAIL, self.config["username"]

    def remembered(self):
        with DISCOVERY_LOCK:
            return DISCOVERY.get(self.discovery_key)

    def _link(self, url, prop, missing):
        root = self.propfind(url, f"<{prop}/>")
        if not (href := root.findtext(f".//{prop}/d:href", namespaces=_NS)):
            raise DomainError("calendar_provider_error", "Fastmail did not return a calendar " + missing)
        return self.url(href)

    def discover(self):
        principal = self._link(FASTMAIL + "/dav/", "d:current-user-principal", "principal")
        found = principal, self._link(principal, "c:calendar-home-set", "home")
        with DISCOVERY_LOCK:
            DISCOVERY[self.discovery_key] = found
        return found

    def listing(self, home):
        root = self.propfind(home, '<d:displayname/><d:resourcetype/><d:current-user-privilege-set/>'
                                   f'<n:scheduling-enabled xmlns:n="{CYRUS}"/>', "1")
        rows = []
        for response in root.findall("d:response", _NS):
            if response.find(".//c:calendar", _NS) is None:
                continue
            href = response.findtext("d:href", namespaces=_NS)
            url = self.url(href)
            name = response.findtext(".//d:displayname", namespaces=_NS) or href
            # F: Fastmail only syncs this calendar; the source service invites its guests.
            synced = (response.findtext(".//n:scheduling-enabled", namespaces=_NS) or "").strip().upper() == "F"
            self.calendars_seen[url] = {"name": name, "synced": synced}
            rows.append({"connection_id": self.identity, "id": url, "provider": "fastmail", "provider_name": "Fastmail",
                         "name": name, "organizers": self.identities,
                         "guest_invitations": "synced_service" if synced else "this_connection",
                         "writable": response.find(".//d:write", _NS) is not None})
        return rows

    def calendars(self):
        if (found := self.remembered()) is not None:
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
        def text(name, default=""):
            return str(component.get(name, default))

        def moment(name):
            prop = component.get(name)
            return "" if prop is None else prop.dt.isoformat()

        recurrence = []
        for name in _RECURRENCE:
            for value in _values(component, name):
                params = value.params.to_ical().decode()
                recurrence.append(name + (";" + params if params else "") + ":" + value.to_ical().decode())
        reminders = [int(-trigger.dt.total_seconds() / 60) for alarm in component.subcomponents
                     if (trigger := alarm.get("TRIGGER")) and alarm.name == "VALARM"
                     and str(alarm.get("ACTION", "")) == "DISPLAY" and isinstance(trigger.dt, timedelta)]
        start, zone, end = component.get("DTSTART"), "", moment("DTEND")
        if start is not None:
            zone = str(start.params.get("TZID", ""))
            if not zone and isinstance(start.dt, datetime) and start.dt.utcoffset() == timedelta():
                zone = "UTC"
            if not end:
                duration = component.decoded("DURATION", timedelta(days=1 if type(start.dt) is date else 0))
                end = (start.dt + duration).isoformat()
        attendees = [{"email": email_of(person), "status": str(person.params.get("PARTSTAT", "NEEDS-ACTION")).lower()
                      .replace("needs-action", "needsAction")} for person in _values(component, "ATTENDEE")]
        series = href if component.get("RECURRENCE-ID") is not None or recurrence else None
        return self.shape({"id": href, "revision": revision, "uid": text("UID"), "title": text("SUMMARY"),
                           "start": moment("DTSTART"), "end": end, "timezone": zone, "description": text("DESCRIPTION"),
                           "location": text("LOCATION"), "organizer": email_of(component.get("ORGANIZER", "")),
                           "attendees": attendees, "recurrence": recurrence, "recurrence_edit_scope": "series",
                           "series_id": series, "reminders": reminders, "default_reminders": False,
                           "status": text("STATUS", "CONFIRMED").lower(), "meet_url": ""}, calendar_id)

    def events(self, args):
        start, end = (moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") for moment in window(args))
        calendar_id = args["calendar_id"]
        query = "\n          ".join((
            f'<c:calendar-query xmlns:d="DAV:" xmlns:c="{CAL}">',
            f'<d:prop><d:getetag/><c:calendar-data><c:expand start="{start}" end="{end}"/></c:calendar-data></d:prop>',
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{start}" end="{end}"/></c:comp-filter></c:comp-filter></c:filter>',
            '</c:calendar-query>'))
        rows = []
        for response in self.xml("REPORT", self.url(calendar_id), query, "1").findall("d:response", _NS):
            if not (data := response.findtext(".//c:calendar-data", namespaces=_NS)):
                continue
            href = self.event_url(calendar_id, response.findtext("d:href", namespaces=_NS))
            revision = response.findtext(".//d:getetag", namespaces=_NS) or ""
            rows += [self.with_delivery(calendar_id, event, self.normalize(event, calendar_id, href, revision))
                     for event in self.parse(data).walk("VEVENT")]
        rows.sort(key=lambda row: (row["start"], row["id"]))
        try:
            offset = int(args.get("cursor", "0"))
        except ValueError:
            offset = -1
        if offset < 0:
            invalid("Invalid calendar page cursor")
        end_index = offset + args.get("limit", 100)
        return {"events": rows[offset:end_index], "next_cursor": str(end_index) if len(rows) > end_index else None}

    def raw(self, calendar_id, event_id):
        response = self.request("GET", self.event_url(calendar_id, event_id))
        return self.parse(response.content), response.headers.get("etag", "")

    @staticmethod
    def master(document):
        if not (events := document.walk("VEVENT")):
            raise DomainError("calendar_provider_error", "Resource contains no event")
        return next((event for event in events if "RECURRENCE-ID" not in event), events[0])

    def _view(self, calendar_id, href, document, revision, delivery=True):
        component = self.master(document)
        event = self.normalize(component, calendar_id, href, revision)
        return self.with_delivery(calendar_id, component, event) if delivery else event

    def get(self, calendar_id, event_id):
        return self._view(calendar_id, event_id, *self.raw(calendar_id, event_id))

    def edit(self, document, event, fields):
        from icalendar import Alarm, Calendar, vCalAddress

        if fields.get("google_meet"):
            invalid("Automatic Google Meet links require a Google event; put a supplied meeting link in location for Fastmail")
        for field, name in (("title", "SUMMARY"), ("description", "DESCRIPTION"), ("location", "LOCATION")):
            if field in fields:
                _replace(event, name, fields[field])
        zone = fields.get("timezone")
        for field, name in (("start", "DTSTART"), ("end", "DTEND")):
            if field in fields:
                value = instant(fields[field])
            elif zone and event.get(name) is not None:
                value = event[name].dt
            else:
                continue
            if zone and isinstance(value, datetime):
                value = value.astimezone(ZoneInfo(zone))
            _replace(event, name, value)
            if field == "end":
                event.pop("DURATION", None)
        if "attendees" in fields:
            existing = {str(person).lower(): person for person in _values(event, "ATTENDEE")}
            event.pop("ATTENDEE", None)
            for email in fields["attendees"]:
                if (person := existing.get("mailto:" + email.lower())) is None:
                    person = vCalAddress("mailto:" + email)
                    person.params.update({"PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE"})
                event.add("ATTENDEE", person)
        if "recurrence" in fields:
            for name in _RECURRENCE:
                event.pop(name, None)
            if rules := fields["recurrence"]:
                text = "\r\n".join(("BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", *rules,
                                    "END:VEVENT", "END:VCALENDAR", ""))
                for name, value in self.master(Calendar.from_ical(text)).items():
                    event[name] = value
            else:
                document.subcomponents = [part for part in document.subcomponents if part.name != "VEVENT" or part is event]
        if "reminders" in fields:
            event.subcomponents = [part for part in event.subcomponents if part.name != "VALARM"]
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
            if not self._own(organizer):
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
                if not self._own(args["attendee"]):
                    invalid("Respond using a configured Fastmail address")
                address = "mailto:" + args["attendee"].lower()
                found = [person for person in _values(event, "ATTENDEE") if str(person).lower() == address]
                if not found:
                    invalid("This address is not an attendee")
                found[0].params["PARTSTAT"] = args["response"].upper()
            else:
                current = self.normalize(event, calendar_id, url, revision)
                fields = args["changes"]
                validate_event({**current, **fields})
                if current["timezone"]:     # a series keeps its zone when its times change
                    fields = {"timezone": current["timezone"], **fields}
                self.edit(document, event, fields)
                event["SEQUENCE"] = int(event.get("SEQUENCE", 0)) + 1
        _replace(event, "DTSTAMP", datetime.now(timezone.utc))
        response = self.request("PUT", url, content=document.to_ical(),
                                headers={**headers, "Content-Type": "text/calendar; charset=utf-8"},
                                allowed=(412,) if creating else ())
        try:
            if response.status_code == 412:
                existing, _ = self.raw(calendar_id, url)
                if str(self.master(existing).get("X-QORQUT-REQUEST", "")) != self.fingerprint(args):
                    raise DomainError("idempotency_conflict", "That calendar request key already created a different event")
            event = self._view(calendar_id, url, *self.raw(calendar_id, url), delivery=operation != "calendar_event_respond")
        except DomainError as error:
            # The write was answered: only a different event under the key means it was not accepted.
            error.accepted = error.code != "idempotency_conflict"
            raise
        return {"event": event}

    def with_delivery(self, calendar_id, component, event):
        if self.other_people(event.get("attendees")) and self.own_guests(calendar_id):
            return self.deliveries(component, event)
        return event

    @staticmethod
    def delivery(code):
        """RFC 6638 SCHEDULE-STATUS."""
        value = str(code or "").split(";", 1)[0].strip()
        if value in {"1.1", "1.2"}:
            return "sent"
        if value == "1.0":
            return "pending"
        return "failed" if value.split(".", 1)[0] in {"3", "5"} else "unknown"

    def deliveries(self, component, event):
        codes = {email_of(row).lower(): row.params.get("SCHEDULE-STATUS") for row in _values(component, "ATTENDEE")}
        attendees = []
        for attendee in event.get("attendees", []):
            code = codes.get(attendee["email"].lower())
            extra = {} if code is None else {"delivery_code": str(code)}
            attendees.append({**attendee, "delivery": self.delivery(code), **extra})
        return {**event, "attendees": attendees}
