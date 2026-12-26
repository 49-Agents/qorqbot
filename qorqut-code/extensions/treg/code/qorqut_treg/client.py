from dataclasses import dataclass
import json
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from qorqut_operations.contracts import DomainError

BASE = "https://treg.to"
AGENT = "Qorqbot"
CATALOG_TIMEOUT = 10
ACCOUNT_TIMEOUT = 15
CALL_TIMEOUT = 100
CATALOG_LIMIT = 4 * 1024 * 1024
# An answer can be close to 10 MB.
CALL_LIMIT = 16 * 1024 * 1024
CEILING_HEADER = "X-Treg-Route-Max-Cost"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


_OPENER = build_opener(_NoRedirect)


@dataclass(frozen=True)
class Answer:
    status: int
    headers: dict          # lower-case names
    body: object           # parsed JSON, or text when the answer is not JSON
    truncated: bool = False

    @property
    def ok(self):
        return 200 <= self.status < 300


def _compact(value):
    return json.dumps(value, separators=(",", ":"))


def _unavailable(message):
    return DomainError("operation_unavailable", message + " Try again in a moment.")


def send(method, path, *, query=None, body=None, headers=None, timeout=CATALOG_TIMEOUT, limit=CATALOG_LIMIT):
    """A 4xx or 5xx is an Answer; only a failed connection raises."""
    sent = {"Accept": "application/json", "User-Agent": AGENT, **(headers or {})}
    data = None
    if body is not None:
        data = _compact(body).encode()
        sent["Content-Type"] = "application/json"
    request = Request(BASE + path + ("?" + query if query else ""), data=data, headers=sent, method=method)
    try:
        try:
            response = _OPENER.open(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read(limit + 1)
            status = response.status
            received = {name.lower(): value for name, value in response.headers.items()}
    except (OSError, ValueError):
        raise _unavailable("treg could not be reached.") from None
    truncated = len(raw) > limit
    parsed = raw[:limit].decode("utf-8", "replace")
    if not truncated:
        try:
            parsed = json.loads(parsed)
        except ValueError:
            pass
    return Answer(status, received, parsed, truncated)


def query_string(params):
    pairs = []
    for name, value in (params or {}).items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (bool, dict, list)):
                item = _compact(item)
            if item is not None:
                pairs.append((name, str(item)))
    return urlencode(pairs)


class TregClient:
    def __init__(self, send=send):
        self.send = send

    def _catalog(self, answer, part, kind):
        if not (answer.ok and isinstance(answer.body, dict) and isinstance(answer.body.get(part), kind)):
            raise _unavailable("treg's tool list could not be read.")
        return answer.body

    def search(self, query, limit):
        answer = self.send("GET", "/catalog/search", query=urlencode({"q": query, "limit": limit}))
        return self._catalog(answer, "results", list)

    def tool(self, tool_id):
        answer = self.send("GET", "/catalog/endpoints/" + quote(tool_id, safe=""))
        if answer.status == 404:
            return None
        body = self._catalog(answer, "endpoint", dict)
        entry = body["endpoint"]
        if entry.get("id") != tool_id or not isinstance(entry.get("kind"), str):
            raise _unavailable("treg's tool list could not be read.")
        return body

    def call(self, tool_id, method, params, *, key, ceiling_usd):
        options = {"headers": {"X-Treg-Token": key, CEILING_HEADER: f"{ceiling_usd:.6f}".rstrip("0").rstrip(".")},
                   "timeout": CALL_TIMEOUT, "limit": CALL_LIMIT}
        if method == "GET":
            options["query"] = query_string(params)
        else:
            options["body"] = {} if params is None else params
        return self.send(method, "/call/" + quote(tool_id, safe=""), **options)

    def _read(self, path, headers):
        return self.send("GET", path, headers=headers, timeout=ACCOUNT_TIMEOUT)

    def _signed_in(self, path, headers):
        answer = self._read(path, headers)
        if answer.status in (401, 403):
            raise DomainError("invalid_key", "treg did not accept this key")
        return answer

    def account(self, key):
        headers = {"X-Treg-Token": key}
        me = self._signed_in("/auth/me", headers)
        if me.ok and isinstance(me.body, dict) and me.body.get("org_id") is not None:
            return {"org_id": me.body["org_id"], "org": me.body.get("org")}
        # A personal key names no team: take the active one, or the only one.
        teams = self._signed_in("/orgs", headers)
        listed = teams.body if teams.ok and isinstance(teams.body, list) else []
        listed = [team for team in listed if isinstance(team, dict)]
        active = [team for team in listed if team.get("active")] or (listed if len(listed) == 1 else [])
        if not active or active[0].get("org_id") is None:
            raise DomainError("invalid_key", "This treg key does not name one team. Create a team key at treg and use that.")
        return {"org_id": active[0]["org_id"], "org": active[0].get("slug")}

    def balance(self, key):
        account = self.account(key)
        headers = {"X-Treg-Token": key}
        if account["org"]:
            headers["X-Treg-Org"] = str(account["org"])
        answer = self._read(f"/orgs/{quote(str(account['org_id']), safe='')}/balance", headers)
        if not answer.ok or not isinstance(answer.body, dict):
            raise _unavailable("treg did not report the balance.")
        micro = answer.body.get("balance_micro")
        known = isinstance(micro, (int, float)) and not isinstance(micro, bool)
        return {"balance_usd": round(micro / 1_000_000, 6) if known else None}
