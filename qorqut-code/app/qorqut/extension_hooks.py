"""plugin/hooks.yaml entries as data, read from the agentic layer's copy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import uuid
import weakref

from qorqut import extension_contract
from qorqut.composition.extension_deliveries import TABLE
from qorqut_agentic.behavior.instructions import EXTENSION_REST_FILE as REST_FILE, extension_notes
from qorqut_operations.storage.database import labelled

__all__ = ["Composition", "Entry", "TimedNudges", "applies", "compose", "due", "entries_for", "read_entries", "record",
           "stop_issues", "tool_notes", "watched_tools"]

LOGGER = logging.getLogger(__name__)
STOP_CODE = "extension_stop"
NOTES_KEY = "extension_notes"  # beside a tool's result, which is never changed
# CHECK on agent_checkpoint_findings.message (composition/schema_ddl.py).
FINDING_MESSAGE_LIMIT = 1000
FLIPS = frozenset({"status", "switch", "plugin"})  # Change.what values whose agents flipped


@dataclass(frozen=True)
class Entry:
    extension_id: str
    extension_name: str
    entry_id: str
    at: str
    tools: tuple[str, ...] = ()
    every_seconds: int | None = None
    if_used: tuple[str, ...] = ()  # empty: no such condition
    unless_used: tuple[str, ...] = ()
    text: str = ""


@dataclass(frozen=True)
class Composition:
    text: str
    rest: str | None
    rest_file: str | None
    delivered: tuple[Entry, ...]
    spilled: tuple[Entry, ...]


def read_entries(extension_id, extension_name, read):
    items, findings = extension_contract.read_hooks(read, extension_id=extension_id)
    return tuple(Entry(extension_id, extension_name, item["id"], item["at"], tuple(item["tools"]),
                       item["every_seconds"], tuple(item["if_used"]), tuple(item["unless_used"]), item["text"].strip())
                 for item in items), findings


_PARSED: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # registry -> {ext_id: (key, entries)}


def _change_marker(registry):
    catalog = getattr(getattr(registry, "layer", None), "catalog", None)
    try:
        return None if catalog is None else catalog.change_marker()
    except Exception:
        return None


def entries_for(registry, agent_id, point=None, *, connection=None, role=None):
    """A broken layer copy gives no entries and refuses the extension."""
    if registry is None or not registry.found:
        return ()
    names = {item.id: item.manifest.name for item in registry.found}
    effect = registry.in_effect(agent_id, connection=connection, role=role)
    if not effect:
        return ()
    marker = _change_marker(registry)
    parsed = _PARSED.setdefault(registry, {})
    found = []
    for ext_id, version, revision in effect:
        key = (version, revision, marker)
        cached = parsed.get(ext_id)
        if marker is None or cached is None or cached[0] != key:
            entries, findings = read_entries(ext_id, names.get(ext_id, ext_id),
                                             lambda path: registry.plugin_file(ext_id, path))
            if findings:
                LOGGER.warning("The hooks of extension %s in the agentic layer break the contract, so none is used: %s",
                               ext_id, findings[0])
                entries = ()
                refuse = getattr(registry, "refuse", None)
                if refuse is not None:
                    refuse(ext_id, findings[0])
            cached = parsed[ext_id] = (key, entries)
        found += [entry for entry in cached[1] if point is None or entry.at == point]
    return tuple(found)


def watched_tools(entries):
    return sorted({name for entry in entries for name in (*entry.if_used, *entry.unless_used)})


def needs_owner_turn(entries):
    return any(entry.at == "stop" for entry in entries)


def applies(entry, used):
    """`used` None (unknown) fails any condition."""
    if not entry.if_used and not entry.unless_used:
        return True
    if used is None:
        return False
    used = set(used)
    return bool(not entry.if_used or used.intersection(entry.if_used)) and not used.intersection(entry.unless_used)


def compose(own, entries, limit, instructions, point):
    entries = tuple(entries)
    rest_file = REST_FILE.format(point=point)
    text, rest, count = extension_notes(instructions, own, [(entry.extension_name, entry.text) for entry in entries],
                                        limit, rest_file)
    return Composition(text, rest, rest_file if rest is not None else None, entries[:count], entries[count:])


def deliveries(composition):
    return [{"extension_id": entry.extension_id, "entry_id": entry.entry_id, "text": entry.text, "place": place}
            for place, entries in (("shown", composition.delivered), ("rest_file", composition.spilled))
            for entry in entries]


def hook_entries(entries):
    return [{"extension_id": entry.extension_id, "entry_id": entry.entry_id, "name": entry.extension_name,
             "text": entry.text} for entry in entries]


def text_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record(connection, agent_id, point, delivered, *, at, session_id=None, turn_id=None,
           request_id=None, native_input_id=None):
    """Items: {extension_id, entry_id, place, text | text_sha256}; the caller owns the transaction."""
    count = 0
    for item in delivered:
        digest = item.get("text_sha256") or text_digest(item["text"])
        connection.execute(
            f"INSERT INTO {TABLE}(id,agent_id,extension_id,entry_id,point,place,session_id,turn_id,request_id,"
            "native_input_id,text_sha256,delivered_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), agent_id, item["extension_id"], item["entry_id"], point, item["place"], session_id,
             turn_id, request_id, native_input_id, digest, at))
        count += 1
    return count


def write_rest(workspace, composition):
    if composition.rest is not None:
        from qorqut.bootstrap.client import write_text_private
        write_text_private(Path(workspace) / composition.rest_file, composition.rest)


def tool_entries(entries, names):
    """`names`: the tool as called and its canonical operation."""
    names = {name for name in names if name}
    return tuple(entry for entry in entries if entry.at == "after_tool" and names.intersection(entry.tools))


def tool_notes(value, entries, used, instructions, *, budget, size):
    """(result, Composition | None); `budget` and `size` bound the result as sent."""
    if not isinstance(value, dict) or value.get("status") != "ok":
        return value, None
    applicable = [entry for entry in entries if applies(entry, used)]
    if not applicable:
        return value, None
    room = budget - size(value) - len(json.dumps(NOTES_KEY)) - 4  # colon, quotes, comma
    composition = compose("", applicable, room, instructions, "after_tool")
    return {**value, NOTES_KEY: composition.text}, composition


def stop_issues(entries, native, instructions):
    if not native or native.get("owner_turn") is not True:
        return {}
    issues = {}
    for entry in entries:
        if entry.at != "stop" or not applies(entry, native.get("used")):
            continue
        message = instructions.render("extension-hook-text", NAME=entry.extension_name, TEXT=entry.text)
        spilled = len(message) > FINDING_MESSAGE_LIMIT
        if spilled:  # the row then holds the pointer to the rest file
            message = instructions.render("extension-hook-rest", FILE=REST_FILE.format(point="stop"))
        issues[f"extension:{entry.extension_id}:{entry.entry_id}:{native['root_turn_id']}"] = {
            "code": STOP_CODE, "project_id": None, "task_id": None, "spilled": spilled, "message": message,
            "extension_id": entry.extension_id, "entry_id": entry.entry_id, "extension_name": entry.extension_name,
            "text": entry.text}
    return issues


def due(entry, anchor, now):
    """`anchor`: last delivery, or when it came into effect."""
    return (entry.at == "timed" and entry.every_seconds is not None
            and now - anchor >= timedelta(seconds=entry.every_seconds))


def _stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class TimedNudges:
    """An `in_effect` delivery row restarts the clock."""

    def __init__(self, runtime, chat, *, clock=None):
        # `chat` gives probe, registry, arbiter and opener of the nudge pass.
        self.runtime, self.chat = runtime, chat
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._back: dict[tuple[str, str], datetime] = {}  # (agent, extension) -> back in effect since
        registry = getattr(runtime, "extension_registry", None)
        if registry is not None and registry.found:
            registry.subscribe(self._changed)

    def _changed(self, changes):
        now = self.clock()
        for change in changes:
            if change.what in FLIPS:
                for agent_id in change.affected:
                    self._back[agent_id, change.extension] = now

    def send_due(self, profile):
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is None or not registry.found:
            return "none"
        agent_id = profile["agent_id"]
        entries = entries_for(registry, agent_id, "timed")
        back = {ext: self._back.pop((agent_id, ext)) for agent, ext in list(self._back) if agent == agent_id}
        if not entries:
            return "none"
        from qorqut.native_chat import store
        now = self.clock()
        with labelled(self.runtime.database, 'extension_hooks.send_due'), self.runtime.database.read() as uow:
            last = {(row["extension_id"], row["entry_id"]): row["at"] for row in uow.connection.execute(
                f"SELECT extension_id,entry_id,max(delivered_at) AS at FROM {TABLE} WHERE agent_id=? AND point='timed' "
                "GROUP BY extension_id,entry_id", (agent_id,))}
            owner = uow.connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?",
                                           (agent_id,)).fetchone()
            waiting = bool(store.waiting_inputs(uow.connection, agent_id))

        def key(entry):
            return entry.extension_id, entry.entry_id

        starting = [entry for entry in entries if key(entry) not in last
                    or (entry.extension_id in back and _moment(last[key(entry)]) < back[entry.extension_id])]
        if starting:
            with self.runtime.database.transaction(operation="extension_hooks.timed_anchor") as uow:
                self.runtime.application.ensure_writes_open(uow)
                for entry in starting:
                    at = _stamp(back.get(entry.extension_id, now))
                    record(uow.connection, agent_id, "timed", [{"extension_id": entry.extension_id,
                           "entry_id": entry.entry_id, "text": entry.text, "place": "in_effect"}], at=at)
                    last[key(entry)] = at
        ready = [entry for entry in entries if due(entry, _moment(last[key(entry)]), now)]
        if not ready:
            return "not_due"
        if owner is not None and owner["desired_state"] in {"paused", "stopped"}:
            return "desired_" + owner["desired_state"]
        if waiting:
            return "chat_input_first"
        chat = self.chat
        observed = chat.probe.observe(profile)
        reconciled = chat.registry.reconcile(profile, observed)
        session = reconciled.session
        if not reconciled.live or session is None:
            opener = getattr(chat, "opener", None)
            if opener is None:
                return "asleep"
            opener.wake_quietly(profile, "extension")
            return "waking"
        from qorqut.native_chat.contracts import (MAX_TEXT_CHARS, STATE_SUBMITTED, STATE_SUBMITTING, STATE_UNCERTAIN,
                                                  STATE_WAITING)
        sent = (STATE_SUBMITTED, STATE_UNCERTAIN)
        instructions = self.runtime.resolver.require_agentic_view().runtime_instructions()
        composition = compose("", ready, MAX_TEXT_CHARS, instructions, "timed")
        # One slot per set of entries and anchors; a failed or undelivered send is retried under its next key.
        anchors = sorted([*key(entry), last[key(entry)]] for entry in ready)
        slot = "extension-timed:" + hashlib.sha256(json.dumps(anchors).encode()).hexdigest()[:32] + ":"
        with labelled(self.runtime.database, 'extension_hooks.send_due'), self.runtime.database.read() as uow:
            earlier = {row["source_key"]: dict(row) for row in uow.connection.execute(
                "SELECT source_key,state,id,session_id,settled_at,updated_at FROM native_inputs WHERE agent_id=? "
                "AND substr(source_key,1,?)=? ORDER BY attempt", (agent_id, len(slot), slot))}
        tries = 0
        for number, row in sorted((int(name.rsplit(":", 1)[1]), row) for name, row in earlier.items()):
            if row["state"] in sent:
                self._delivered(agent_id, composition, now, None, row["id"])
                return row["state"]
            if row["state"] in (STATE_WAITING, STATE_SUBMITTING):
                return "in_flight"
            tries = number + 1
        # Paced like an inbox nudge: a streak of failures in this session doubles the wait.
        from qorqut_operations.inbox_nudges.contracts import FAILED
        from qorqut_operations.inbox_nudges.state import TRAILING, retry_delay
        with labelled(self.runtime.database, 'extension_hooks.send_due'), self.runtime.database.read() as uow:
            trailing = [dict(row) for row in uow.connection.execute(
                "SELECT state,session_id,settled_at,updated_at FROM native_inputs WHERE agent_id=? "
                "AND substr(source_key,1,16)='extension-timed:' ORDER BY sequence DESC LIMIT ?", (agent_id, TRAILING))]
        streak = 0
        for row in trailing:
            if row["state"] not in ("failed", "undelivered") or row["session_id"] != session["id"]:
                break
            streak += 1
        if streak:
            settled = _moment(trailing[0]["settled_at"] or trailing[0]["updated_at"])
            if now < settled + timedelta(seconds=retry_delay(FAILED, streak)):
                return "retry_later"
        from qorqut.composition.locations import agent_workspace_of
        write_rest(agent_workspace_of(self.runtime.paths, agent_id), composition)
        result = chat.arbiter.admit_nudge(agent_id, slot + str(tries), composition.text,
                                          expected_binding=session["id"], metadata={"extension_timed": slot})
        if result.state in sent:
            self._delivered(agent_id, composition, now, session.get("conversation_id"), result.input_id)
        return result.state

    def _delivered(self, agent_id, composition, now, session_id, input_id):
        with self.runtime.database.transaction(operation="extension_hooks.timed_delivered") as uow:
            self.runtime.application.ensure_writes_open(uow)
            record(uow.connection, agent_id, "timed", deliveries(composition), at=_stamp(now), session_id=session_id,
                   native_input_id=input_id)
