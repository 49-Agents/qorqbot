from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping

from .catalog import Catalog, load_catalog
from .errors import AgenticError, RecoveryRequiredError
from .files import DiskSource, SafeTree
from .store import UNFINISHED_PUBLICATION, Store
from .util import Clock, ensure, iso, utc_now

_checking = threading.local()


@contextmanager
def check_effects_scope():
    """Refuses this thread's authored changes while the checks of an application run."""
    before = getattr(_checking, "active", False)
    _checking.active = True
    try:
        yield
    finally:
        _checking.active = before


class LayerContext:
    def __init__(self, *, root: Path, store: Store, git_executable: str | None, runtimes: Mapping[str, Any],
                 clock: Clock | None, attribution_source: str,
                 hooks: dict[str, Callable[..., None]] | None = None) -> None:
        self.root = root
        self.tree = SafeTree(root)
        self.store = store
        self.git_executable = git_executable
        self.runtimes = dict(runtimes)
        self.clock = clock or utc_now
        self.attribution_source = attribution_source
        self.hooks = {} if hooks is None else hooks

    def now(self) -> str:
        return iso(self.clock())

    def hook(self, name: str, **context: Any) -> None:
        if self.hooks.get(name) is not None:
            self.hooks[name](**context)

    def load_catalog_locked(self) -> Catalog:
        """The caller holds the authoring lock."""
        return load_catalog(DiskSource(self.tree))

    @contextmanager
    def reading(self):
        with self.store.lock(exclusive=False):
            self.require_no_recovery()
            yield self.load_catalog_locked()

    @contextmanager
    def writing(self, timeout: float = 30.0):
        with self.store.lock(exclusive=True, timeout=timeout):
            self.require_no_recovery()
            self.require_no_check_mutation()
            yield

    def _interrupted(self):
        """The change ids of the edits and of the publications that were cut off."""
        with self.store.reader() as conn:
            return [[row[0] for row in conn.execute("SELECT change_id FROM " + rest)] for rest in (
                "pending_changes ORDER BY created_at",
                f"overseer_publications WHERE {UNFINISHED_PUBLICATION} ORDER BY operation_id")]

    def pending_change_ids(self) -> list[str]:
        return sum(self._interrupted(), [])

    def require_no_recovery(self, *, publications_only: bool = False) -> None:
        edits, publications = self._interrupted()
        ensure(not publications, "an interrupted publication requires recovery", AgenticError,
               code="publication_recovery_required", pending_change_ids=publications)
        ensure(publications_only or not edits, "an interrupted change must be recovered before further authoring changes",
               RecoveryRequiredError, pending_change_ids=edits)

    def require_no_check_mutation(self) -> None:
        ensure(not getattr(_checking, "active", False), "mutations are forbidden from an application check callback",
               AgenticError, code="invalid_transition")

    def guard_overseer_admission(self, conn, *, application_id=None, delta_id=None, run_id=None,
                                 allow_uncertain_control=False) -> None:
        """Refuses a change to an application that is being published or, unless allowed, checked."""
        self.require_no_check_mutation()
        wanted = {"id": application_id, "delta_id": delta_id, "run_id": run_id}
        condition = " OR ".join(f"a.{name} = :{name}" for name, value in wanted.items() if value)
        if not condition:
            return
        row = conn.execute(f"SELECT p.change_id FROM overseer_publications p JOIN delta_applications a ON a.id = "
                           f"p.application_id WHERE p.{UNFINISHED_PUBLICATION} AND ({condition})", wanted).fetchone()
        ensure(not row, "application publication requires recovery", AgenticError, code="publication_recovery_required",
               pending_change_ids=[row and row[0]])
        ensure(allow_uncertain_control or not conn.execute(
            "SELECT 1 FROM overseer_operations o JOIN delta_applications a ON a.id = json_extract(o.result, "
            f"'$.application_id') WHERE json_extract(o.result, '$._state') = 'check_running' AND ({condition})",
            wanted).fetchone(), "application check is running", AgenticError, code="invalid_transition")
