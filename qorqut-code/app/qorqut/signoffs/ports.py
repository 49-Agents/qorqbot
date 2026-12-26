"""This host's ``SignoffPorts``. A port supplies vocabulary, a lookup or a narrowing filter, never authority.

The domain-backed ports resolve their domain through ``SignoffDomains`` at call time.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut.domains.tasks import ACTIVE_SQL
from qorqut.management.identity import configured_ordubashy
from qorqut.management.service import MANAGED_INPUT_SQL
from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs import ABSENT, ReferenceTarget, SignoffPorts
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.tasks import CLOSED_STATES
from qorqut_operations.tasks.scope import task_namespace

from .execution import EXECUTION_STATES, execution_sql, execution_state, job_state


class SignoffDomains:

    NAMES = ("management", "focus_board", "user_input")

    def __init__(self):
        self._bound = {}
        self._observers = []

    def observe(self, observer):
        """``observer(before, after, uow)`` runs inside the transaction of each Signoff status update."""
        if not callable(observer):
            raise AssemblyError("A Signoff observer must be callable")
        self._observers.append(observer)
        return self

    def observers(self):
        return tuple(self._observers)

    def bind(self, **domains):
        for name, value in domains.items():
            if name not in self.NAMES or value is None:
                raise AssemblyError(f"Unknown or empty Signoff domain: {name}")
            if name in self._bound:
                raise AssemblyError(f"Signoff domain already bound: {name}")
            self._bound[name] = value
        return self

    def require(self):
        missing = [name for name in self.NAMES if name not in self._bound]
        if missing:
            raise AssemblyError("Signoff domains are not bound: " + ", ".join(missing))
        return self

    def __getattr__(self, name):
        if name.startswith("_") or name not in SignoffDomains.NAMES:
            raise AttributeError(name)
        try:
            return self._bound[name]
        except KeyError:
            raise AssemblyError(f"Signoff domain {name} is used before assembly bound it") from None


class HostExecution:
    execution_states = EXECUTION_STATES
    execution_state = staticmethod(execution_state)
    execution_sql = staticmethod(execution_sql)
    job_state = staticmethod(job_state)

    def __init__(self, outcomes=None):
        self.outcomes = dict(outcomes or {})

    def outcome(self, row, uow, *, detail=False):
        callback = self.outcomes.get(row["operation_name"])
        return callback(row, uow, detail=detail) if callback else None


class HostPeers:
    @staticmethod
    def configured_ordubashy(uow):
        return configured_ordubashy(uow)


class HostTasks:
    @staticmethod
    def open_assigned_count(uow, project_id, principal_id, now):
        rows = uow.connection.execute('''SELECT t.status FROM tasks t
            WHERE t.project_id IS ? AND t.archived=0 AND EXISTS(SELECT 1 FROM relationships r
            WHERE r.project_id IS t.project_id AND r.from_type='task' AND r.from_id=t.id
            AND r.role='assigned_to' AND r.to_type='person' AND r.to_id=?) AND ''' + ACTIVE_SQL,
                                      (project_id, principal_id, now))
        return sum(task["status"] not in CLOSED_STATES for task in rows)


class HostReferences:

    targets = {"signoff": ReferenceTarget("signoffs_get", "signoff_id"),
               "task": ReferenceTarget("tasks_get", "task_id")}

    @staticmethod
    def task_namespace(context, arguments):
        return task_namespace(context, arguments)


class HostManagement:
    managed_input_sql = MANAGED_INPUT_SQL

    def __init__(self, domains):
        self.domains = domains

    def coordinator(self, uow):
        return self.domains.management._coordinator(uow)

    @staticmethod
    def routing_for(uow, signoff_id):
        return uow.connection.execute("SELECT * FROM management_routing WHERE source_type='signoffs' AND source_id=?",
                                      (signoff_id,)).fetchone()


class HostFocus:
    def __init__(self, domains):
        self.domains = domains

    def release_signoff(self, row, updated, uow):
        self.domains.focus_board.release_signoff(row, updated, uow)
        for observer in self.domains.observers():
            observer(row, updated, uow)


class PrivateSignoffVisibility:

    def __init__(self, contributed):
        from .privacy import PRIVATE_SIGNOFF_OPERATIONS
        self.rules = dict(contributed)
        self.operations = sorted(PRIVATE_SIGNOFF_OPERATIONS | self.rules.keys())

    def narrow(self, context, uow):
        installation = uow.repository("installation").get("service")
        if (context.principal_kind == "human" and installation
                and installation["owner_principal_id"] == context.principal_id):
            return "", []
        excluded = [name for name in self.operations if name not in self.rules or not self.rules[name](context, uow)]
        marks = ",".join("?" for _ in excluded)
        return (f" AND (s.operation_name NOT IN ({marks}))" if excluded else ""), excluded


class HostInputSources:
    @staticmethod
    def check(application, context, source, uow):
        from qorqut_operations.application.plans import ref
        service = application.private_conversations
        selected = service.select(context, source["project_id"], uow)
        kind, identity = source["type"], source["id"]
        if kind == "reference" and source["project_id"] is not None:
            raise DomainError("validation_error", "Reference threads are Global")
        service.source_check(selected, kind, identity, uow)
        # Linking needs direct write authority; an edit that itself needs approval stays linkable.
        operation, table, argument = {
            "task": ("tasks_comment", "tasks", "task_id"),
            "table": ("tables_comment", "data_tables", "table_id"),
            "project": ("project_items_link", "projects", "project_id"),
            "reference": ("focus_edit", "focus_cards", "item_id")}[kind]
        if kind in {"project", "reference"}:
            service.role(selected, uow)
        namespace = "project:" + selected.project_id if selected.project_id else "global"
        decision = application.authorize(
            selected, application.registry.get(operation), (ref(table, identity, selected.project_id),), uow,
            namespace=namespace, arguments={argument: identity})
        if decision.mode != "allow":
            raise DomainError("forbidden", "Linking input requires direct write authority over its source")


class HostTabs:
    def __init__(self, domains):
        self.domains = domains

    def check(self, application, context, tab_id, uow):
        from qorqut_operations.items import UNAVAILABLE
        user_input = self.domains.user_input
        ctx = application.current_context(replace(context, project_id=None, review_project_id=None), uow)
        try:
            found = user_input.tab(ctx, tab_id, uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            raise DomainError("not_found", "This tab is not open, or its browser is not answering. Run tab-reference "
                                           "in the page again and use the reference it prints") from None
        return {"title": found["title"], "url": found["url"]}

    def view(self, tab_id, uow):
        from qorqut.native_chat import references, store
        agent_id, chrome_id = references.tab_parts(tab_id)
        user_input = self.domains.user_input
        tab = (user_input._open_tabs(agent_id) or {}).get(chrome_id)
        agent = store.agent_identity(uow.connection, agent_id) if tab else None
        available = bool(tab and agent)
        return {"id": tab_id, "agent_id": agent_id, "tab_id": chrome_id, "available": available,
                "label": user_input.tab_label(tab["title"], tab["url"]) if available else None,
                "agent_label": agent["display_name"] if available else None}


def signoff_ports(domains: SignoffDomains, private_signoffs=None, outcomes=None) -> SignoffPorts:
    return SignoffPorts(
        execution=HostExecution(outcomes), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
        platform=ABSENT, email=ABSENT, management=HostManagement(domains), focus=HostFocus(domains),
        narrowing=PrivateSignoffVisibility(private_signoffs or {}), sources=HostInputSources(), tabs=HostTabs(domains))
