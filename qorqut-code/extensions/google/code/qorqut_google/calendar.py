from datetime import datetime
import re
import threading
import time
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

from qorqut.calendar.providers import Provider, instant, invalid, validate_event, window

from . import store
from .oauth import SCOPES, TOKEN_URL, json_field

GOOGLE = "https://www.googleapis.com/calendar/v3"
CALENDAR_SCOPE = SCOPES[1]
CONNECTION_ID = "google"
FURTHER = re.compile(CONNECTION_ID + r"-g[0-9a-f]{16}")
REFRESH_MARGIN = 60  # seconds
RECONNECT = "Google needs to be connected again. Ask Ordubashy to run google_setup."
NO_CREDENTIALS = "Google Calendar needs OAuth client credentials and a refresh token"


def _form(key):
    return {**{name: key[name] for name in ("client_id", "client_secret", "refresh_token")}, "grant_type": "refresh_token"}


class Tokens:
    def __init__(self, folder, account=None, *, clock=time.monotonic):
        self.folder, self.account, self.clock = folder, account, clock
        self.lock = threading.RLock()  # re-entrant: a refused token inside a refresh calls forget()
        self.cached = None  # (refresh token, access token, expires at)

    def key(self):
        # Read on every call, so a disconnect or a new key is seen at once.
        try:
            if self.account is None:
                return store.load(self.folder)
            return next((key for key in store.load_all(self.folder) if store.account_id(key["email"]) == self.account), None)
        except DomainError:
            return None

    def forget(self):
        with self.lock:
            self.cached = None

    def access_token(self, post):
        with self.lock:
            key = self.key()
            if key is None:
                raise DomainError("invalid_configuration", NO_CREDENTIALS)
            cached = self.cached
            if cached and cached[0] == key["refresh_token"] and self.clock() < cached[2] - REFRESH_MARGIN:
                return cached[1]
            self.cached = None
            response = post(_form(key))
            status = response.status_code
            if status != 200:
                word = json_field(response, "error")
                if status == 401 or word in {"invalid_grant", "invalid_client"}:
                    raise DomainError("calendar_auth_required", RECONNECT)
                raise DomainError("calendar_provider_error", f"Calendar provider returned HTTP {status}")
            try:
                body = response.json()
                token, lifetime = body["access_token"], body.get("expires_in", 0)
            except (ValueError, KeyError, TypeError, AttributeError):
                token = None
            if not isinstance(token, str) or not token:
                raise DomainError("calendar_provider_error", "Calendar provider returned no access token")
            if isinstance(lifetime, (int, float)) and not isinstance(lifetime, bool) and lifetime > 0:
                self.cached = (key["refresh_token"], token, self.clock() + lifetime)
            return token


class GoogleCalendar(Provider):
    def __init__(self, identity, config, *, transport=None, tokens=None):
        super().__init__(identity, config, transport=transport)
        self.tokens = tokens

    def __enter__(self):
        try:
            # An entry with its own refresh token never uses the shared key.
            if self.tokens is not None and "refresh_token" not in self.config:
                token = self.tokens.access_token(lambda data: self.request("POST", TOKEN_URL, data=data, allowed=(400, 401)))
            else:
                try:
                    token = self.request("POST", TOKEN_URL, data=_form(self.config)).json()["access_token"]
                except KeyError:
                    raise DomainError("invalid_configuration", NO_CREDENTIALS) from None
        except BaseException:
            self.client.close()
            raise
        self.client.headers["Authorization"] = "Bearer " + token
        return self

    def request(self, method, url, **kwargs):
        try:
            return super().request(method, url, **kwargs)
        except DomainError as problem:
            if problem.code == "calendar_auth_required" and self.tokens is not None:
                self.tokens.forget()
            raise

    def calendars(self):
        row = self.request("GET", GOOGLE + "/calendars/primary").json()
        return [{"connection_id": self.identity, "id": "primary", "name": row.get("summary", row["id"]),
                 "provider": "google", "provider_name": "Google", "timezone": row.get("timeZone"),
                 "organizers": [row["id"]], "writable": True}]

    @staticmethod
    def base(calendar_id):
        if calendar_id != "primary":
            invalid("This Google connection uses its primary calendar")
        return GOOGLE + "/calendars/primary/events"

    def normalize(self, row, calendar_id):
        start, end, reminders = row.get("start", {}), row.get("end", {}), row.get("reminders", {})
        return self.shape({"id": row["id"], "revision": row.get("etag", ""), "title": row.get("summary", ""),
            "start": start.get("dateTime", start.get("date", "")), "end": end.get("dateTime", end.get("date", "")),
            "timezone": start.get("timeZone", ""), "description": row.get("description", ""),
            "location": row.get("location", ""), "organizer": row.get("organizer", {}).get("email", ""),
            "status": row.get("status", "confirmed"),
            "attendees": [{"email": a["email"], "status": a.get("responseStatus", "needsAction")}
                          for a in row.get("attendees", []) if "email" in a],
            "recurrence": row.get("recurrence", []), "series_id": row.get("recurringEventId"),
            "reminders": [r["minutes"] for r in reminders.get("overrides", []) if r.get("method") == "popup"],
            "default_reminders": reminders.get("useDefault", True), "meet_url": row.get("hangoutLink", ""),
            "conference_status": row.get("conferenceData", {}).get("createRequest", {}).get("status", {}).get("statusCode"),
            "url": row.get("htmlLink", "")}, calendar_id)

    def events(self, args):
        start, end = window(args)
        params = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                  "orderBy": "startTime", "maxResults": args.get("limit", 100)}
        if args.get("cursor"):
            params["pageToken"] = args["cursor"]
        data = self.request("GET", self.base(args["calendar_id"]), params=params).json()
        return {"events": [self.normalize(row, args["calendar_id"]) for row in data.get("items", [])],
                "next_cursor": data.get("nextPageToken")}

    def get(self, calendar_id, event_id):
        return self.normalize(self.raw(calendar_id, event_id), calendar_id)

    def find_created(self, calendar_id, request_key):
        return self.get(calendar_id, request_key)  # a create sends the request key as the event id

    def raw(self, calendar_id, event_id):
        return self.request("GET", self.base(calendar_id) + "/" + quote(event_id, safe="")).json()

    def body(self, fields, key, previous=None):
        result = {target: fields[source] for source, target in (
            ("title", "summary"), ("description", "description"), ("location", "location"), ("recurrence", "recurrence"))
            if source in fields}
        for name in ("start", "end"):
            if name in fields or ("timezone" in fields and previous):
                value = fields.get(name) or previous[name].get("dateTime", previous[name].get("date"))
                timed = isinstance(instant(value), datetime)
                result[name] = {"dateTime" if timed else "date": value}
                if timed:
                    zone = fields.get("timezone") or (previous or {}).get(name, {}).get("timeZone")
                    if zone:
                        result[name]["timeZone"] = zone
        if "attendees" in fields:
            existing = {a["email"].lower(): a for a in (previous or {}).get("attendees", []) if "email" in a}
            result["attendees"] = [existing.get(email.lower(), {"email": email}) for email in fields["attendees"]]
        if "reminders" in fields:
            result["reminders"] = {"useDefault": False,
                                   "overrides": [{"method": "popup", "minutes": m} for m in fields["reminders"]]}
        if fields.get("google_meet") and not (previous or {}).get("conferenceData"):
            result["conferenceData"] = {"createRequest": {"requestId": key, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
        return result

    def mutate(self, operation, args):
        calendar_id, key = args["calendar_id"], args["request_key"]
        base = self.base(calendar_id)
        params = {"sendUpdates": "all", "conferenceDataVersion": 1}
        if operation == "calendar_event_create":
            validate_event(args)
            if args.get("organizer") and args["organizer"].lower() != self.config.get("email", "").lower():
                invalid("Google invitations use the connected Google calendar's organizer")
            body = self.body(args, key)
            body.update(id=key, extendedProperties={"private": {"qorqut_request": self.fingerprint(args)}})
            response = self.request("POST", base, json=body, params=params, allowed=(409,))
            if response.status_code != 409:
                row = response.json()
            else:
                try:
                    row = self.raw(calendar_id, key)
                except DomainError as error:
                    error.accepted = True  # the key already names an event, so this failure refuses nothing
                    raise
            if row.get("extendedProperties", {}).get("private", {}).get("qorqut_request") != self.fingerprint(args):
                raise DomainError("idempotency_conflict", "That calendar request key already created a different event")
        else:
            url = base + "/" + quote(args["event_id"], safe="")
            previous = self.raw(calendar_id, args["event_id"])
            if previous.get("etag") != args["revision"]:
                raise DomainError("revision_conflict", "Read the event again before changing it")
            headers = {"If-Match": args["revision"]}
            if operation == "calendar_event_delete":
                self.request("DELETE", url, headers=headers, params={"sendUpdates": "all"})
                return {"deleted": True, "event_id": args["event_id"]}
            if operation == "calendar_event_respond":
                if args["attendee"].lower() != self.config.get("email", "").lower():
                    invalid("Respond using the connected Google account address")
                attendees = previous.get("attendees", [])
                matches = [a for a in attendees if a.get("email", "").lower() == args["attendee"].lower()]
                if not matches:
                    invalid("This address is not an attendee")
                matches[0]["responseStatus"] = args["response"]
                body = {"attendees": attendees}
            else:
                validate_event({**self.normalize(previous, calendar_id), **args["changes"]})
                body = self.body(args["changes"], key, previous)
            row = self.request("PATCH", url, headers=headers, json=body, params=params).json()
        return {"event": self.normalize(row, calendar_id)}


class Calendar:
    def __init__(self, folder=None, *, clock=time.monotonic):
        self.clock, self.folder, self.tokens = clock, None, None
        self.further = {}  # account id -> Tokens of a further account
        if folder is not None:
            self.bind(folder)

    def bind(self, folder):
        self.folder, self.tokens, self.further = folder, Tokens(folder, clock=self.clock), {}

    def __call__(self, identity, config, *, transport=None):
        tokens = self.tokens
        if tokens is not None and FURTHER.fullmatch(identity):
            account = identity.removeprefix(CONNECTION_ID + "-")
            tokens = self.further.setdefault(account, Tokens(self.folder, account, clock=self.clock))
        return GoogleCalendar(identity, config, transport=transport, tokens=tokens)

    def connections(self):
        if self.folder is None:
            return {}
        try:
            first, keys = store.load(self.folder), store.load_all(self.folder)
        except DomainError:
            return {}
        return {CONNECTION_ID if key == first else CONNECTION_ID + "-" + store.account_id(key["email"]):
                {"provider": "google", "email": key["email"]} for key in keys if CALENDAR_SCOPE in key["scopes"]}
