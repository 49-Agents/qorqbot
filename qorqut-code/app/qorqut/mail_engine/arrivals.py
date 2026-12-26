"""Service ``mail_arrivals``: one inbox note, at most every 10 minutes, for the configured Ordubashy when new mail arrives.

Every 60 seconds each arrival source (the built-in email engine, always, and any ``Extension.mail_arrival_sources`` of the
selection) is looked at. The cursors, and the time of the last note, live in
``<instance>/private/extensions/mail/arrival-cursors.json`` (a cursor is a count and a random epoch word, not a secret). A source
seen for the first time starts at its ``latest`` and notes nothing, and so does a source whose numbering went back (a new engine
database, which also gets a new epoch): only mail that arrives while Qorqbot is looking is ever noted.

The owner's rule is at most ONE note to Ordubashy per 10 minutes in total, across all sources and mailboxes. When the last note
was written 600 seconds ago or more (or none was ever written) the sources are asked for all mail after their cursors and, if
there is any, ONE merged event is written through the core ``emit_event`` (as a due reminder is): ``source_type="mail_arrivals"``,
``event_type="new_mail"``, the summary "N new mails" and, in the inbox item's ``mail`` field, one entry per mailbox with its
count and who each mail is from and its subject (20 entries in all at most, then how many more). Never a body. Until the 10
minutes are up nothing is read and no cursor moves: the mail keeps collecting at its source and goes into the next note.

The event is written first and the cursors and the note time second, in one write of the one file, so a crash between them
repeats a note at worst: the event's ``source_id`` names the exact ranges of mail within each cursor's epoch, and an event that
already exists for them is not written twice (the next pass only records that it was written). A new epoch never collides with
an older source's numbers.

Each pass also looks at the built-in engine's own word for its accounts. When an account's saved access begins or ceases to be
refused, the extensions that list mail accounts report their status anew, so their cards say it without anybody asking.

``source_handler`` is the SourceHandler of ``mail_arrivals``: only the configured, active, Global, non-delegated Ordubashy
sees these events, in no project and for nobody else. What the nudge backend does with an event of a source it has no rule for
(it waits while Ordubashy is on a Todo focus) is left as it is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion import emit_event

from . import files
from .client import engine_directory

LOGGER = logging.getLogger(__name__)

SOURCE_TYPE = "mail_arrivals"
EVENT_TYPE = "new_mail"
BUILT_IN = "mail_engine"
REFUSED = "reconnect_required"          # the engine's state of an account whose saved access the provider refuses
CURSOR_FILE = "arrival-cursors.json"
INTERVAL_SECONDS = 60.0
FIRST_PASS_SECONDS = 10.0
NOTE_SPACING_SECONDS = 600.0
PAGE = 200
PAGES_PER_PASS = 50
LIST_LIMIT = 20
SENDER_LIMIT, SUBJECT_LIMIT, ADDRESS_LIMIT = 120, 200, 120


def _plain(value, limit) -> str:
    """One short line of printable text: whitespace and control characters collapsed, cut to ``limit``."""
    text = "".join(" " if not character.isprintable() else character for character in str(value or ""))
    return " ".join(text.split())[:limit]


def _epoch() -> str:
    """A new random word for a cursor that starts (again): the numbers of one engine database never meet those of another."""
    return secrets.token_hex(4)


class BuiltInSource:
    """The built-in engine as an arrival source."""

    name = BUILT_IN

    def __init__(self, engine):
        self.engine = engine

    def arrivals(self, after, limit):
        return self.engine.arrivals(after, limit)


def source_handler():
    """``SourceHandler("mail_arrivals")``: visible to the configured Ordubashy only; ``mail`` shows the list."""
    from qorqut.extensions import SourceHandler
    from qorqut.management.identity import configured_ordubashy

    def event_visible(service, ctx, row, uow):
        return bool(row["project_id"] is None and ctx.principal_kind == "agent"
                    and ctx.project_id is None and ctx.principal_id == configured_ordubashy(uow))

    def pointer(ctx, row, uow):
        try:
            data = json.loads(row["visibility_json"] or "{}")
        except ValueError:
            return None
        return data.get("mail") if isinstance(data, dict) else None

    return SourceHandler(SOURCE_TYPE, event_visible=event_visible, pointer=("mail", pointer))


class Arrivals:
    """``Arrivals(runtime, *, engine=None, sources=None, interval=60.0, spacing=600.0, clock=time.time)``: ``runtime.database``,
    ``runtime.paths`` and ``runtime.selection``. ``engine`` is the ``client.Engine`` of the built-in source; ``sources``
    replaces the whole list of sources (tests); ``spacing`` is the least time between two notes; ``clock`` is wall-clock seconds
    (the time of the last note is kept across restarts)."""

    def __init__(self, runtime, *, engine=None, sources=None, interval=INTERVAL_SECONDS, first_pass=FIRST_PASS_SECONDS,
                 spacing=NOTE_SPACING_SECONDS, clock=time.time):
        self.runtime, self.interval, self.first_pass = runtime, interval, first_pass
        self.spacing, self.clock = spacing, clock
        self._sources = sources
        self.engine = engine
        self.thread = None
        self.stopping = threading.Event()
        self.guard = threading.Lock()
        self.problems = {}
        self.refused = None                             # the engine's refused accounts at the last look; None before the first

    # -- the service -----------------------------------------------------------------------------------------------
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        with self.guard:
            if self.running():
                return
            self.stopping.clear()
            self.thread = threading.Thread(target=self._run, name="mail-arrivals", daemon=True)
            self.thread.start()

    def stop(self, timeout=5):
        self.stopping.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("The mail arrivals writer did not stop; it is not quiescent")
        self.thread = None

    def _run(self):
        wait = self.first_pass
        while not self.stopping.wait(wait):
            wait = self.interval
            try:
                self.run_once()
            except Exception as problem:  # noqa: BLE001 - a failed pass never ends the loop
                LOGGER.warning("A mail arrivals pass failed (%s)", type(problem).__name__)
            try:
                self.look_at_accounts()
            except Exception as problem:  # noqa: BLE001 - a card that could not be brought up to date never ends the loop
                LOGGER.warning("The mail accounts' status could not be read (%s)", type(problem).__name__)

    def look_at_accounts(self):
        """Have the extensions with mail accounts report their status when the set of refused accounts is another one than at
        the last look (and at the first, for a card written before a restart). An engine that is down says nothing."""
        setups = getattr(self.runtime, "extension_setups", None)
        if self.engine is None or setups is None:
            return
        try:
            refused = frozenset(item.get("account_id") for item in self.engine.accounts() if item.get("state") == REFUSED)
        except DomainError:
            return
        if refused == self.refused:
            return
        selection = self.runtime.selection
        for extension in selection.extensions:
            if selection.ready(extension.id) and extension.mail_accounts():
                setups.kept(extension.id)
        self.refused = refused

    # -- one pass --------------------------------------------------------------------------------------------------
    def sources(self):
        if self._sources is not None:
            return tuple(self._sources)
        built_in = (BuiltInSource(self.engine),) if self.engine is not None else ()
        return (*built_in, *getattr(self.runtime.selection, "mail_arrival_sources", ()))

    def run_once(self) -> int:
        """One pass over every source; returns how many inbox events were written (0 or 1). One source failing never stops
        the others, and mail that could not be read this time is read at the next note."""
        state, now = self._load(), self.clock()
        due = self._due(state, now)
        changed, found = False, []
        for source in self.sources():
            try:
                collected = self._collect(source, state, due)
                self.problems.pop(source.name, None)
            except Exception as problem:  # noqa: BLE001 - quiet about a source that is down; say it once per kind of failure
                kind = getattr(problem, "code", type(problem).__name__)
                if self.problems.get(source.name) != kind:
                    self.problems[source.name] = kind
                    LOGGER.warning("Mail arrivals source %s is not answering (%s)", source.name, kind)
                continue
            changed = changed or collected["changed"]
            if collected["items"]:
                found.append(collected)
        written = 0
        if found:
            outcome = self._write(found)
            written = 1 if outcome == "written" else 0
            for collected in found:                     # the event first, the cursors and the note time second
                state["cursors"][collected["source"]] = {"seq": collected["seq"], "epoch": collected["epoch"]}
            if outcome != "nobody":
                state["last_note_at"] = now
            changed = True
        if changed:
            self._save(state)
        return written

    def _due(self, state, now) -> bool:
        """Whether a note may be written now: none was written yet, the last one is ``spacing`` seconds old or more, or the
        recorded time is in the future (the clock was set back, so the record cannot be trusted)."""
        last = state["last_note_at"]
        return last is None or now - last >= self.spacing or now < last

    def _collect(self, source, state, due) -> dict:
        """What one source has after its cursor, when a note may be written now. ``changed``: the cursors moved without a note
        (a source seen first, one whose numbering went back, or one whose mail was all pruned) and are to be saved."""
        name, cursors = source.name, state["cursors"]
        result = {"source": name, "items": [], "seq": None, "epoch": None, "changed": False}
        entry = cursors.get(name)
        if entry is None:
            # Always at once, even before a note may be written: mail from now on must not fall below the cursor.
            latest = source.arrivals(0, 1)["latest"]
            if latest is not None:
                cursors[name] = {"seq": latest, "epoch": _epoch()}
                result["changed"] = True
            return result
        if not due:
            return result
        after, epoch = entry["seq"], entry["epoch"]
        reached, items = after, []
        for _ in range(PAGES_PER_PASS):
            page = source.arrivals(reached, PAGE)
            latest = page["latest"]
            if latest is None:
                return result                          # not supported, or nothing to say: keep the cursor
            if latest < after:
                # The source's numbering went back (its database was made again): start from where it is now.
                cursors[name] = {"seq": latest, "epoch": _epoch()}
                result["changed"] = True
                return result
            fresh = [item for item in page["items"] if isinstance(item, dict) and type(item.get("seq")) is int and item["seq"] > reached]
            items.extend(fresh)
            reached = max([reached, *(item["seq"] for item in fresh)])
            if len(page["items"]) < PAGE:
                reached = max(reached, latest)         # nothing is left after this page: mail pruned in between is passed over
                break
        if items:
            result.update(items=items, seq=reached, epoch=epoch)
        elif reached > after:
            cursors[name] = {"seq": reached, "epoch": epoch}
            result["changed"] = True
        return result

    # -- the note --------------------------------------------------------------------------------------------------
    def _write(self, found) -> str:
        """Write the ONE event for all collected mail. ``"written"``; ``"exists"`` when this exact mail was already noted before a
        crash; ``"nobody"`` when there is no configured Ordubashy to tell (the mail is then passed over)."""
        mailboxes, total, shown = [], 0, 0
        for collected in found:
            groups = {}
            for item in collected["items"]:
                groups.setdefault(str(item.get("account_id") or ""), []).append(item)
            for items in groups.values():
                # Mailbox after mailbox, each with its own count; 20 lines in all, then "and M more".
                lines = [{"sender": _plain(item.get("sender"), SENDER_LIMIT), "subject": _plain(item.get("subject"), SUBJECT_LIMIT)}
                         for item in items[:LIST_LIMIT - shown]]
                mailboxes.append({"address": _plain(items[0].get("address"), ADDRESS_LIMIT), "count": len(items), "messages": lines})
                total, shown = total + len(items), shown + len(lines)
        mail = {"count": total, "mailboxes": mailboxes, "shown": shown, "more": total - shown}
        if mail["more"]:
            mail["and_more"] = f"and {mail['more']} more"
        ranges = "|".join(f"{c['source']}:{c['epoch']}:{min(i['seq'] for i in c['items'])}-{c['seq']}" for c in found)
        source_id = "m" + hashlib.sha256(ranges.encode()).hexdigest()[:32]
        summary = f"{total} new {'mail' if total == 1 else 'mails'}"
        with self.runtime.database.transaction(operation="mail_arrivals.write") as uow:
            from qorqut.management.identity import configured_ordubashy
            agent_id = configured_ordubashy(uow)
            if agent_id is None:
                return "nobody"
            if uow.connection.execute("SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? LIMIT 1",
                                      (SOURCE_TYPE, source_id)).fetchone():
                return "exists"
            made = emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1, actor_id=None,
                              event_type=EVENT_TYPE, summary=summary, required=[agent_id], visibility={"mail": mail})
            return "written" if made is not None else "nobody"

    # -- the cursors and the note time -----------------------------------------------------------------------------
    def _path(self) -> Path:
        return engine_directory(self.runtime.paths)

    def _load(self) -> dict:
        """``{"cursors": {source name: {"seq": count, "epoch": word}}, "last_note_at": seconds or None}``. A missing, damaged or
        unreadable file is no cursors at all: every source then starts at its latest and notes nothing, which is the safe way to
        lose a cursor (and the next mail is noted at once, as the first one is)."""
        try:
            raw = files.read_private(self._path() / CURSOR_FILE, max_bytes=65536)
            data = json.loads(raw) if raw else {}
        except (DomainError, ValueError, UnicodeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        cursors = data.get("cursors") if isinstance(data.get("cursors"), dict) else {}
        last = data.get("last_note_at")
        return {"cursors": {name: {"seq": value["seq"], "epoch": value["epoch"]} for name, value in cursors.items()
                            if isinstance(name, str) and isinstance(value, dict) and type(value.get("seq")) is int and value["seq"] >= 0
                            and isinstance(value.get("epoch"), str) and value["epoch"].isalnum() and len(value["epoch"]) <= 32},
                "last_note_at": float(last) if type(last) in (int, float) and last >= 0 else None}

    def _save(self, state):
        directory = files.private_directory(self._path())
        files.write_private(directory, CURSOR_FILE, json.dumps({"version": 3, **state}, sort_keys=True).encode())
