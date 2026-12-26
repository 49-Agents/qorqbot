"""The Google Calendar adapter: the ``google`` connection type of the host's ``calendar_*`` operations.

The host keeps the common provider interface and helpers (``qorqut.calendar.providers``: ``Provider``, event validation, time
parsing and error mapping); this module adds only Google's native API behavior. A connection is the owner's primary Google
calendar, authorized in one of two ways:

* by a Google key of this extension (``Tokens`` over a saved connection): the first account's is called ``google`` and a further
  account's ``google-<its account id>``; it needs no ``calendar.json`` entry and exists only while that account is connected
  (``Calendar.connections``); or
* by the OAuth client credentials and refresh token stored in a connection entry of the private calendar configuration, exactly
  as before (``./qorqbot calendar-connect``, ``calendar_connect.py``). An entry that holds its own refresh token never uses the
  shared key.

Nothing is read or contacted at import: the token exchange happens when a connection is opened (``__enter__``).

Everything marked ``# ASSUMED:`` is what Google's public documentation says and was not run against Google.
"""

from datetime import datetime
import re
import threading
import time
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

from qorqut.calendar.providers import Provider, instant, invalid, validate_event, window

from . import store

GOOGLE = "https://www.googleapis.com/calendar/v3"
# ASSUMED: Google's token endpoint answers a refresh with ``{"access_token", "expires_in"}`` (seconds) and refuses a revoked or
# expired key with HTTP 400 ``{"error": "invalid_grant"}``.
TOKEN_URL = "https://oauth2.googleapis.com/token"
# The one scope of the shared key that Calendar needs (the full calendar scope; the key also holds the Gmail scope).
# ASSUMED: it covers every call below (primary calendar read, event read, create, change, delete), as the two narrower scopes the
# old helper asked for (``calendar.events``, ``calendar.calendars.readonly``) did.
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
# The name the first account's calendar connection goes by in ``calendar_calendars_list`` and every ``connection_id``; a further
# account's is this, a dash and its account id.
CONNECTION_ID = "google"
FURTHER = re.compile(CONNECTION_ID + r"-g[0-9a-f]{16}")
REFRESH_MARGIN = 60  # seconds before expiry at which a cached access token is no longer used
RECONNECT = "Google needs to be connected again. Ask Ordubashy to run google_setup."


class Tokens:
    """The access token of one Google key (``account``'s, or the first account's without it), cached until a minute before it expires; one refresh at a time.

    The key itself is read from ``store`` (the extension's private folder) on every call: a disconnect, or a different account
    connected afterwards, is seen at once, and a cached token is used only for the refresh key it was made with."""

    def __init__(self, folder, account=None, *, clock=time.monotonic):
        self.folder, self.account, self.clock = folder, account, clock
        self.lock = threading.RLock()  # re-entrant: a refused token inside a refresh may call ``forget``
        self.cached = None  # (refresh key, access token, expires at)

    def key(self):
        """The account's saved key, or None while it is not connected (or the saved file cannot be used)."""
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
        """A current access token. ``post(data)`` sends one form to Google's token endpoint and returns its response."""
        with self.lock:
            key = self.key()
            if key is None:
                raise DomainError("invalid_configuration", "Google Calendar needs OAuth client credentials and a refresh token")
            cached = self.cached
            if cached and cached[0] == key["refresh_token"] and self.clock() < cached[2] - REFRESH_MARGIN:
                return cached[1]
            self.cached = None
            response = post({"client_id": key["client_id"], "client_secret": key["client_secret"],
                             "refresh_token": key["refresh_token"], "grant_type": "refresh_token"})
            if response.status_code != 200:
                try:
                    word = response.json().get("error")
                except (ValueError, AttributeError):
                    word = None
                if response.status_code == 401 or word in {"invalid_grant", "invalid_client"}:
                    raise DomainError("calendar_auth_required", RECONNECT)
                raise DomainError("calendar_provider_error", f"Calendar provider returned HTTP {response.status_code}")
            try:
                body = response.json()
                token, lifetime = body["access_token"], body.get("expires_in", 0)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise DomainError("calendar_provider_error", "Calendar provider returned no access token") from None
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
        if self.tokens is not None and "refresh_token" not in self.config:
            # The shared Google key: no client or key in this connection's own configuration.
            try:
                token = self.tokens.access_token(lambda data: self.request("POST", TOKEN_URL, data=data, allowed=(400, 401)))
            except BaseException:
                self.client.close()
                raise
            self.client.headers["Authorization"] = "Bearer " + token
            return self
        try:
            token = self.request("POST", TOKEN_URL, data={
                "client_id": self.config["client_id"], "client_secret": self.config["client_secret"],
                "refresh_token": self.config["refresh_token"], "grant_type": "refresh_token"}).json()["access_token"]
        except KeyError:
            self.client.close()
            raise DomainError("invalid_configuration", "Google Calendar needs OAuth client credentials and a refresh token") from None
        except Exception:
            self.client.close()
            raise
        self.client.headers["Authorization"] = "Bearer " + token
        return self

    def request(self, method, url, **kwargs):
        try:
            return super().request(method, url, **kwargs)
        except DomainError as problem:
            if problem.code == "calendar_auth_required" and self.tokens is not None:
                self.tokens.forget()  # Google no longer accepts the cached token: the next call asks for a new one
            raise

    def calendars(self):
        # This connection represents the owner's primary Google calendar.
        row = self.request("GET", GOOGLE + "/calendars/primary").json()
        return [{"connection_id": self.identity, "id": "primary", "name": row.get("summary", row["id"]),
                 "provider": "google", "provider_name": "Google", "timezone": row.get("timeZone"), "organizers": [row["id"]], "writable": True}]

    @staticmethod
    def base(calendar_id):
        if calendar_id != "primary":
            invalid("This Google connection uses its primary calendar")
        return GOOGLE + "/calendars/primary/events"

    def normalize(self, row, calendar_id):
        start, end = row.get("start", {}), row.get("end", {})
        return self.shape({"id": row["id"], "revision": row.get("etag", ""), "title": row.get("summary", ""),
            "start": start.get("dateTime", start.get("date", "")), "end": end.get("dateTime", end.get("date", "")),
            "timezone": start.get("timeZone", ""), "description": row.get("description", ""), "location": row.get("location", ""),
            "organizer": row.get("organizer", {}).get("email", ""), "status": row.get("status", "confirmed"),
            "attendees": [{"email": a["email"], "status": a.get("responseStatus", "needsAction")} for a in row.get("attendees", []) if "email" in a],
            "recurrence": row.get("recurrence", []), "series_id": row.get("recurringEventId"),
            "reminders": [r["minutes"] for r in row.get("reminders", {}).get("overrides", []) if r.get("method") == "popup"],
            "default_reminders": row.get("reminders", {}).get("useDefault", True),
            "meet_url": row.get("hangoutLink", ""), "conference_status": row.get("conferenceData", {}).get("createRequest", {}).get("status", {}).get("statusCode"),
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
        return self.get(calendar_id, request_key)  # A create sends the request key as the event ID.

    def raw(self, calendar_id, event_id):
        return self.request("GET", self.base(calendar_id) + "/" + quote(event_id, safe="")).json()

    def body(self, fields, key, previous=None):
        result = {}
        for source, target in (("title", "summary"), ("description", "description"), ("location", "location"), ("recurrence", "recurrence")):
            if source in fields:
                result[target] = fields[source]
        for name in ("start", "end"):
            if name in fields or ("timezone" in fields and previous):
                value = fields.get(name) or previous[name].get("dateTime", previous[name].get("date"))
                parsed = instant(value)
                result[name] = {"dateTime" if isinstance(parsed, datetime) else "date": value}
                if isinstance(parsed, datetime) and fields.get("timezone"):
                    result[name]["timeZone"] = fields["timezone"]
                elif isinstance(parsed, datetime) and previous and previous.get(name, {}).get("timeZone"):
                    result[name]["timeZone"] = previous[name]["timeZone"]
        if "attendees" in fields:
            existing = {a["email"].lower(): a for a in (previous or {}).get("attendees", []) if "email" in a}
            result["attendees"] = [existing.get(email.lower(), {"email": email}) for email in fields["attendees"]]
        if "reminders" in fields:
            result["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": m} for m in fields["reminders"]]}
        if fields.get("google_meet") and not (previous or {}).get("conferenceData"):
            result["conferenceData"] = {"createRequest": {"requestId": key, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}
        return result

    def mutate(self, operation, args):
        calendar_id, key = args["calendar_id"], args["request_key"]
        base = self.base(calendar_id)
        if operation == "calendar_event_create":
            validate_event(args)
            if args.get("organizer") and args["organizer"].lower() != self.config.get("email", "").lower():
                invalid("Google invitations use the connected Google calendar's organizer")
            body = self.body(args, key)
            body.update(id=key, extendedProperties={"private": {"qorqut_request": self.fingerprint(args)}})
            response = self.request("POST", base, json=body, params={"sendUpdates": "all", "conferenceDataVersion": 1}, allowed=(409,))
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
                current = self.normalize(previous, calendar_id)
                validate_event({**current, **args["changes"]})
                body = self.body(args["changes"], key, previous)
            row = self.request("PATCH", url, headers=headers, json=body,
                               params={"sendUpdates": "all", "conferenceDataVersion": 1}).json()
        return {"event": self.normalize(row, calendar_id)}


class Calendar:
    """What the ``google`` extension hands the host's calendar seam: the adapter factory and the connection it holds.

    It is the ``adapter`` of ``CalendarProvider("google", ...)`` (called as ``adapter(connection_id, config, transport=None)``)
    and its ``connections`` is the provider's ``connections`` function. The extension builds it with its constructor and calls
    ``bind(folder)`` from ``install``, when the private folder exists; until then there is no connection and a call to a
    connection that names no refresh key of its own cannot open."""

    def __init__(self, folder=None, *, clock=time.monotonic):
        self.clock, self.folder = clock, None
        self.tokens = None          # the first account's
        self.further = {}           # a further account's id -> its ``Tokens``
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
        """``{connection_id: config}`` of the connections this extension holds, one for each account connected with the
        Calendar scope. A config is the address only; no key, secret or token."""
        if self.folder is None:
            return {}
        try:
            first, keys = store.load(self.folder), store.load_all(self.folder)
        except DomainError:
            return {}
        return {CONNECTION_ID if key == first else CONNECTION_ID + "-" + store.account_id(key["email"]):
                {"provider": "google", "email": key["email"]} for key in keys if CALENDAR_SCOPE in key["scopes"]}
