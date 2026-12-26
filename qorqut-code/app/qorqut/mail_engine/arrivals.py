from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from types import SimpleNamespace

from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion import emit_event

from . import files
from .client import engine_directory

LOGGER = logging.getLogger(__name__)

SOURCE_TYPE, EVENT_TYPE = "mail_arrivals", "new_mail"
REFUSED = "reconnect_required"  # the engine's state of an account whose saved access the provider refuses
CURSOR_FILE = "arrival-cursors.json"
INTERVAL_SECONDS, FIRST_PASS_SECONDS, NOTE_SPACING_SECONDS = 60.0, 10.0, 600.0
PAGE, PAGES_PER_PASS, LIST_LIMIT = 200, 50, 20


def _plain(value, limit):
    text = "".join(char if char.isprintable() else " " for char in str(value or ""))
    return " ".join(text.split())[:limit]


def _cursor(seq):
    # A new random epoch keeps this numbering apart from any earlier one of the same source.
    return {"seq": seq, "epoch": secrets.token_hex(4)}


def source_handler():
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
    """At most one note per ``spacing`` seconds for all sources together; ``clock`` is wall-clock seconds, kept
    across restarts. ``sources`` replaces the whole list of sources."""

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

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        with self.guard:
            if not self.running():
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
            except Exception as problem:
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

    def sources(self):
        if self._sources is not None:
            return tuple(self._sources)
        built_in = [] if self.engine is None else [SimpleNamespace(name="mail_engine", arrivals=self.engine.arrivals)]
        return (*built_in, *getattr(self.runtime.selection, "mail_arrival_sources", ()))

    def run_once(self) -> int:
        state, now = self._load(), self.clock()
        cursors, last = state["cursors"], state["last_note_at"]
        due = last is None or not 0 <= now - last < self.spacing  # a note from the future: the clock was set back
        before, found, outcome = dict(cursors), [], None
        for source in self.sources():
            try:
                batch = self._collect(source, cursors, due)
            except Exception as problem:
                kind = getattr(problem, "code", type(problem).__name__)
                if self.problems.get(source.name) != kind:
                    self.problems[source.name] = kind
                    LOGGER.warning("Mail arrivals source %s is not answering (%s)", source.name, kind)
                continue
            self.problems.pop(source.name, None)
            if batch:
                found.append(batch)
        if found:
            # The event first, cursors and note time second: a crash in between repeats a note at worst.
            outcome = self._write(found)
            cursors.update({batch["source"]: {"seq": batch["seq"], "epoch": batch["epoch"]} for batch in found})
            if outcome != "nobody":
                state["last_note_at"] = now
        if found or cursors != before:
            self._save(state)
        return int(outcome == "written")

    def _collect(self, source, cursors, due):
        name = source.name
        if name not in cursors:
            # Even when no note is due, so that mail from now on is not skipped.
            latest = source.arrivals(0, 1)["latest"]
            if latest is not None:
                cursors[name] = _cursor(latest)
            return None
        if not due:
            return None
        after, epoch = cursors[name]["seq"], cursors[name]["epoch"]
        reached, items = after, []
        for _ in range(PAGES_PER_PASS):
            page = source.arrivals(reached, PAGE)
            latest = page["latest"]
            if latest is None:
                return None
            if latest < after:
                cursors[name] = _cursor(latest)
                return None
            fresh = [item for item in page["items"]
                     if isinstance(item, dict) and type(item.get("seq")) is int and item["seq"] > reached]
            items += fresh
            reached = max([reached, *(item["seq"] for item in fresh)])
            if len(page["items"]) < PAGE:
                reached = max(reached, latest)  # mail pruned in between is passed over
                break
        if items:
            return {"source": name, "items": items, "seq": reached, "epoch": epoch}
        if reached > after:
            cursors[name] = {"seq": reached, "epoch": epoch}
        return None

    def _write(self, found) -> str:
        """``"written"``, ``"exists"`` (noted before a crash) or ``"nobody"`` (no Ordubashy: the mail is passed over)."""
        mailboxes, shown = [], 0
        for batch in found:
            groups = {}
            for item in batch["items"]:
                groups.setdefault(str(item.get("account_id") or ""), []).append(item)
            for items in groups.values():
                lines = [{"sender": _plain(item.get("sender"), 120), "subject": _plain(item.get("subject"), 200)}
                         for item in items[:LIST_LIMIT - shown]]
                shown += len(lines)
                mailboxes.append({"address": _plain(items[0].get("address"), 120), "count": len(items),
                                  "messages": lines})
        total = sum(box["count"] for box in mailboxes)
        mail = {"count": total, "mailboxes": mailboxes, "shown": shown, "more": total - shown}
        if total > shown:
            mail["and_more"] = f"and {total - shown} more"
        ranges = "|".join(f"{b['source']}:{b['epoch']}:{min(i['seq'] for i in b['items'])}-{b['seq']}" for b in found)
        source_id = "m" + hashlib.sha256(ranges.encode()).hexdigest()[:32]
        with self.runtime.database.transaction(operation="mail_arrivals.write") as uow:
            from qorqut.management.identity import configured_ordubashy

            agent_id = configured_ordubashy(uow)
            if agent_id is None:
                return "nobody"
            if uow.connection.execute("SELECT 1 FROM inbox_events WHERE source_type=? AND source_id=? LIMIT 1",
                                      (SOURCE_TYPE, source_id)).fetchone():
                return "exists"
            made = emit_event(uow, project_id=None, source_type=SOURCE_TYPE, source_id=source_id, source_revision=1,
                              actor_id=None, event_type=EVENT_TYPE,
                              summary=f"{total} new {'mail' if total == 1 else 'mails'}",
                              required=[agent_id], visibility={"mail": mail})
            return "nobody" if made is None else "written"

    def _load(self):
        """``{"cursors": {source: {"seq", "epoch"}}, "last_note_at": seconds | None}``; an unusable file is empty."""
        try:
            raw = files.read_private(engine_directory(self.runtime.paths) / CURSOR_FILE, max_bytes=65536)
            data = json.loads(raw) if raw else {}
        except (DomainError, ValueError, UnicodeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        saved, last, cursors = data.get("cursors"), data.get("last_note_at"), {}
        for name, value in (saved.items() if isinstance(saved, dict) else ()):
            seq, epoch = (value.get("seq"), value.get("epoch")) if isinstance(value, dict) else (None, None)
            if type(seq) is int and seq >= 0 and isinstance(epoch, str) and epoch.isalnum() and len(epoch) <= 32:
                cursors[name] = {"seq": seq, "epoch": epoch}
        return {"cursors": cursors, "last_note_at": float(last) if type(last) in (int, float) and last >= 0 else None}

    def _save(self, state):
        directory = files.private_directory(engine_directory(self.runtime.paths))
        files.write_private(directory, CURSOR_FILE, files.encoded({"version": 3, **state}))
