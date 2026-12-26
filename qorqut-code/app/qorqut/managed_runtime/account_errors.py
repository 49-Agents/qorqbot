from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

USAGE_LIMIT = "usage_limit"
SIGN_IN = "sign_in"
CONTEXT_FULL = "context_full"

_CLAUDE_SIGN_IN = ("authentication_failed", "oauth_org_not_allowed", "account_on_hold", "verification_required",
                   "stored_login_refused", "oauth_refresh_store_refused")      # four of ``error``, two of ``api_error``
_CLAUDE_LIMIT = ("usage_limit_reached", "model_requires_usage_credits", "long_context_credits_required")
_CODEX_KINDS = {"usageLimitExceeded": USAGE_LIMIT, "unauthorized": SIGN_IN, "contextWindowExceeded": CONTEXT_FULL}


def _words(pattern):
    return re.compile(pattern, re.IGNORECASE)


_SENTENCES = {
    "claude": {
        CONTEXT_FULL: _words(r"Prompt is too long\b"),
        USAGE_LIMIT: _words(r"You(?:['’]ve| have)\s+(?:hit|reached)\s+your\s+(?:[\w\- ]{1,30}\s)?limit\b"
                            r"|You(?:['’]re| are) out of (?:usage )?credits\b"),
        SIGN_IN: _words(r"Not logged in|Login expired|Invalid API key|OAuth token has expired|Please run /login"
                        r"|Your organization has disabled Claude subscription access"),
    },
    "codex": {
        CONTEXT_FULL: _words(r"Codex ran out of room in the model['’]s context window\b"),
        USAGE_LIMIT: _words(r"You(?:['’]ve| have) hit your usage limit"),
        SIGN_IN: _words(r"Your access token could not be refreshed|Your refresh token|You['’]re not logged in"
                        r"|Please log out and sign in again|Please log in again|Not signed in"),
    },
}
_RESETS = {"claude": _words(r"\bresets?\s+(?:at\s+)?(.{1,120}?)\s*$"),
           "codex": _words(r"\btry again\s+((?:at|in)\s+.{1,120}?)\s*\.?\s*$")}
_DATE = r"(?P<month>[a-z]{3,9})\s+(?P<day>\d{1,2})"
_NOON = r"\s*(?P<noon>am|pm)"
_CLAUDE_TIME = _words(rf"(?:{_DATE}(?:,|\s+at)?\s+)?(?P<hour>\d{{1,2}})(?::(?P<minute>\d\d))?{_NOON}"
                      r"\s*(?:\((?P<zone>[\w/+\-]{1,40})\))?")
_CODEX_TIME = _words(rf"at\s+{_DATE}(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{{4}}),?\s+)?(?P<hour>\d{{1,2}}):(?P<minute>\d\d){_NOON}")
_CODEX_WAIT = _words(r"in\s+(?:(\d+)\s*days?)?\s*(?:(\d+)\s*hours?)?\s*(?:(\d+)\s*(?:minutes?|mins?))?")
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _epoch_iso(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:        # past 1e11 it is milliseconds
        return _iso(datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _moment(words):
    now = datetime.now(timezone.utc)
    wait = _CODEX_WAIT.fullmatch(words)
    if wait and any(wait.groups()):
        days, hours, minutes = (int(item or 0) for item in wait.groups())
        return now + timedelta(days=days, hours=hours, minutes=minutes)
    found = _CODEX_TIME.fullmatch(words) or _CLAUDE_TIME.fullmatch(words)
    if not found:
        return None
    part = found.groupdict()
    hour, minute = int(part["hour"]), int(part["minute"] or 0)
    if not 1 <= hour <= 12:
        return None
    hour = hour % 12 + (12 if part["noon"].lower() == "pm" else 0)
    if part.get("zone"):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(part["zone"])
    else:
        zone = datetime.now().astimezone().tzinfo
    local = now.astimezone(zone)
    if not part["month"]:
        today = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return today if today > local else today + timedelta(days=1)
    month = _MONTHS.index(part["month"][:3].lower()) + 1
    moment = datetime(int(part.get("year") or local.year), month, int(part["day"]), hour, minute, tzinfo=zone)
    if "zone" in part and moment < local - timedelta(days=2):       # Claude's "Jan 3" said in December
        moment = moment.replace(year=local.year + 1)
    return moment


def _label(kind, resets_at=None, resets_text=None):
    return {"kind": kind, "resets_at": resets_at, "resets_text": resets_text}


def _limit(provider, text, resets_at=None):
    words = None
    for client, pattern in _RESETS.items():
        found = pattern.search(_one_line(text)) if provider in (None, client) and words is None else None
        words = found[1].strip(" .")[:120] if found else words
    if words and not resets_at:
        try:
            resets_at = _iso(_moment(words))
        except (AttributeError, ImportError, LookupError, OSError, OverflowError, ValueError):
            pass
    return _label(USAGE_LIMIT, resets_at, words)


def _one_line(text):
    return " ".join(text.split()) if isinstance(text, str) else ""


def _says(provider, kind, text):
    return _SENTENCES["claude" if provider == "claude" else "codex"][kind].match(_one_line(text)) is not None


def classify_claude(error=None, api_error=None, rate_limit_info=None, text=None, terminal_reason=None):
    """``rate_limit_info`` is the CLI's own ({status, resetsAt})."""
    if terminal_reason == "prompt_too_long" or _says("claude", CONTEXT_FULL, text):
        return _label(CONTEXT_FULL)
    info = rate_limit_info if isinstance(rate_limit_info, dict) else {}
    code = error if isinstance(error, str) else ""
    if code in _CLAUDE_SIGN_IN[:4] or api_error in _CLAUDE_SIGN_IN[4:]:
        return _label(SIGN_IN)
    limited = api_error in _CLAUDE_LIMIT or code and info.get("status") == "rejected"
    if code in ("", "rate_limit") and limited:
        return _limit("claude", text, _epoch_iso(info.get("resetsAt")))
    return None if code or api_error else classify_text("claude", text)


def classify_codex(info=None, text=None, rate_limits=None):
    if not isinstance(info, str) or not info:
        return classify_text("codex", text)
    kind = _CODEX_KINDS.get(info)
    if kind != USAGE_LIMIT:
        return _label(kind) if kind else None
    full = []
    for name in ("primary", "secondary"):
        window = rate_limits.get(name) if isinstance(rate_limits, dict) else None
        used = window.get("usedPercent") if isinstance(window, dict) else None
        if isinstance(used, (int, float)) and not isinstance(used, bool) and used >= 100 and _epoch_iso(window.get("resetsAt")):
            full.append(window["resetsAt"])
    return _limit("codex", text, _epoch_iso(max(full, default=None)))


def classify_text(provider, text):
    if _says(provider, CONTEXT_FULL, text):
        return _label(CONTEXT_FULL)
    if _says(provider, USAGE_LIMIT, text):
        return _limit(provider, text)
    return _label(SIGN_IN) if _says(provider, SIGN_IN, text) else None


def label_of(last_turn, provider):
    """Hosts older than ``error_kind``, or than its context_full, leave the sentence to be read here."""
    if not isinstance(last_turn, dict) or last_turn.get("status") != "error":
        return None
    kind, sentence, reason = (last_turn.get(key) for key in ("error_kind", "error", "reason"))
    if kind in (USAGE_LIMIT, SIGN_IN, CONTEXT_FULL):
        times = (last_turn.get(key) for key in ("resets_at", "resets_text"))
        return _label(kind, *(value if isinstance(value, str) else None for value in times))
    if "error_kind" in last_turn:
        return _label(CONTEXT_FULL) if _says(provider, CONTEXT_FULL, sentence) else None
    if provider == "codex" and isinstance(reason, str) and reason:
        return classify_codex(reason, sentence)
    return classify_text(provider, sentence)
