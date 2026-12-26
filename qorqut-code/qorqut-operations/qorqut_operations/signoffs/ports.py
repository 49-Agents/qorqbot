"""What only the host knows of Signoffs. A port presents, names or narrows; none can grant authority or change a prepared plan.

* ``execution``: ``execution_state(row, uow=None)`` is one of ``execution_states`` for a stored row, ``execution_sql(alias)`` the same as
  fixed SQL, ``job_state(job)`` the one that an ended job leaves. ``outcome(row, uow, *, detail)`` is optional: a view of the work that
  an approval started, or None.
* ``peers``: ``configured_ordubashy(uow)`` is the id of the coordinator, or None when it cannot act.
* ``tasks``: ``open_assigned_count(uow, project_id, principal_id, now)`` counts the open, not snoozed Tasks of a person.
* ``references``: ``targets`` maps each kind of note reference, in order, to its ``ReferenceTarget``; ``task_namespace(context, arguments)``.
* ``platform``: ``staging_values(context, plan, old, uow)`` returns ``id`` and ``execution_job_id`` before the insert, ``staged(context,
  row, plan, old, uow)`` runs after it and ``transition(row, updated, uow)`` after every update of a ``platform_action``;
  ``replaceable_after_cancel(old, uow)``, ``view(row, uow=None)``, ``is_email_submission(plan)``.
* ``email``: ``visibility(context, uow)`` returns SQL over ``s``, empty or with its own leading `` AND ``, and its parameters;
  ``email_context(row, uow)``.
* ``management``: ``managed_input_sql`` over ``s``, ``coordinator(uow)``, ``routing_for(uow, signoff_id)``.
* ``focus``: ``release_signoff(row, updated, uow)`` runs after every update.
* ``narrowing``: ``narrow(context, uow)`` returns what ``checked_narrowing`` takes; it holds for every reader.
* ``sources``: ``check(application, context, source, uow)`` raises where the caller may not use the source.
* ``tabs``: ``check(application, context, tab_id, uow)`` returns ``title`` and ``url`` of an open tab or raises; ``view(tab_id, uow)``
  never raises."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import accumulate
import re
from typing import Any

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import require

ExecutionPresentation = PeerIdentities = OwnerTaskAttention = ReferenceVocabulary = PlatformActions = EmailDecisions = Any
ManagementQueries = FocusAttention = VisibilityNarrowing = SourceAuthority = BrowserTabs = Any
PLATFORM_UNAVAILABLE = "Platform action domain is not installed"


class Absent:
    """``ABSENT``, its one instance, declares that the host has no such domain."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self):
        return "ABSENT"

    def __bool__(self):
        return False


ABSENT = Absent()


@dataclass(frozen=True)
class ReferenceTarget:
    operation: str
    argument: str  # the one that names the record


# By port: its methods, then the attributes that it must have.
REQUIRED = {
    "execution": (("execution_state", "execution_sql", "job_state"), ("execution_states",)),
    "peers": (("configured_ordubashy",), ()),
    "tasks": (("open_assigned_count",), ()),
    "references": (("task_namespace",), ("targets",)),
}
OPTIONAL = {
    "platform": (("staging_values", "staged", "transition", "replaceable_after_cancel", "view", "is_email_submission"), ()),
    "email": (("visibility", "email_context"), ()),
    "management": (("coordinator", "routing_for"), ("managed_input_sql",)),
    "focus": (("release_signoff",), ()),
    "narrowing": (("narrow",), ()),
    "sources": (("check",), ()),
    "tabs": (("check", "view"), ()),
}


@dataclass(frozen=True)
class SignoffPorts:
    execution: ExecutionPresentation
    peers: PeerIdentities
    tasks: OwnerTaskAttention
    references: ReferenceVocabulary
    platform: PlatformActions | Absent
    email: EmailDecisions | Absent
    management: ManagementQueries | Absent
    focus: FocusAttention | Absent
    narrowing: VisibilityNarrowing | Absent = ABSENT
    sources: SourceAuthority | Absent = ABSENT
    tabs: BrowserTabs | Absent = ABSENT

    def __post_init__(self):
        for name in REQUIRED:
            port = getattr(self, name)
            require(port is not None and port is not ABSENT, f"Required Signoff port missing: {name}")
        for name, needed in REQUIRED.items():
            self._check(name, *needed)
        targets = self.references.targets
        require(isinstance(targets, Mapping) and targets and all(type(target) is ReferenceTarget for target in targets.values()),
                "Signoff port references must name ReferenceTarget values")
        for name, needed in OPTIONAL.items():
            port = getattr(self, name)
            require(port is not None, f"Optional Signoff domain {name} must be declared: pass a port or ABSENT")
            if port is not ABSENT:
                self._check(name, *needed)

    def _check(self, name, methods, attributes):
        port = getattr(self, name)
        missing = [method for method in methods if not callable(getattr(port, method, None))]
        missing += [attribute for attribute in attributes if getattr(port, attribute, None) is None]
        require(not missing, f"Signoff port {name} must provide {', '.join(missing)}")

    def require(self, name: str, message: str | None = None):
        port = getattr(self, name)
        if port is ABSENT:
            raise DomainError("operation_unavailable", message or f"The {name} domain is not installed")
        return port


def checked_narrowing(sql, params) -> tuple[str, list]:
    """Admits only an empty text or `` AND (<one balanced predicate>)`` with a parameter for each ``?``: anything else could widen what
    the engine shows."""
    require(isinstance(sql, str) and isinstance(params, Iterable) and not isinstance(params, (str, bytes)),
            "A Signoff narrowing port must return (sql, params)")
    params = [*params]
    if not sql:
        require(not params, "An empty Signoff narrowing cannot bind parameters")
        return sql, params
    opening = " AND ("
    require(sql.startswith(opening) and sql.endswith(")"), "A Signoff narrowing must be one parenthesized predicate with a leading AND")
    # Without its literals; what follows a quote that never ends counts as one.
    code, unended, _ = re.sub("'[^']*'", "", sql.removeprefix(opening)).partition("'")
    *depths, last = accumulate(({"(": 1, ")": -1}.get(char, 0) for char in code), initial=1)
    require(0 not in depths and not (unended and last == 0), "A Signoff narrowing must be one parenthesized predicate")
    require(last == 0 and not unended and code.count("?") == len(params) and not re.search(r";|--|/\*", sql),
            "A Signoff narrowing is unbalanced or binds the wrong parameters")
    return sql, params
