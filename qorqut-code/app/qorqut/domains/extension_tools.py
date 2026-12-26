from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from qorqut import extension_index
from qorqut.bootstrap import extension_change as change
from qorqut.extensions import EXTENSION_ID
from qorqut.management.identity import configured_ordubashy
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult
from qorqut_operations.contracts import (DomainError, FieldChange, InvocationContext, PreviewResource, Principal,
                                         StructuredPreview, plain)

INSTALL_TOOL, REMOVE_TOOL = "extensions_install", "extensions_remove"
PROGRAM = "extensions.change"
MARKER = "extensions_change"
INSTALL_DESCRIPTION = (
    "Ask the owner to install a downloadable extension by its id, or to update an installed one when the index has a "
    "newer version. The owner decides on a card. After approval Qorqbot downloads it and restarts once, and the result "
    "comes to your inbox.")
REMOVE_DESCRIPTION = (
    "Ask the owner to remove a downloaded extension by its id. On the card the owner also decides whether its private "
    "data is deleted. After approval Qorqbot restarts once, and the result comes to your inbox. Projects, tables and "
    "records it created always stay.")
_ID = {"type": "string", "pattern": EXTENSION_ID.pattern}
_TEXT = {"type": ["string", "null"]}
ARGUMENTS = schema({"extension": _ID}, ("extension",))
_JOB = {"scope": {"const": "global"}, "action": {"enum": list(change.ACTIONS)}, "extension": _ID, "version": _TEXT,
        "url": _TEXT, "sha256": _TEXT, "size": {"type": ["integer", "null"], "minimum": 1}, "platform": _TEXT,
        "delete_data": {"type": "boolean"}}
RESTARTING = "Qorqbot restarts to apply this change."
ONLY_ORDUBASHY = "Only Ordubashy can ask the owner to install or remove an extension."
RESTARTS = "Qorqbot restarts once."
DELETE_LABEL = "Remove and delete its data"
DELETE_NOTE = "Chose to delete the extension's private data as well."
DONE_WORDS = {change.INSTALL: "installed", change.UPDATE: "updated", change.REMOVE: "removed"}


def _not_done(name, action, note):
    return f"{name} was not {DONE_WORDS[action]}. {note}"


def _problem(code, message, kind):
    """A DomainError carrying the kind of reason that its log line gives."""
    problem = DomainError(code, message)
    problem.kind = kind
    return problem


def result_sentence(name, applied):
    action, result = applied["action"], applied["result"]
    if result["state"] == change.FAILED:
        return _not_done(name, action, result["note"])
    done = (f"Removed {name}." if action == change.REMOVE else f"Installed {name} {applied['version']}."
            if action == change.INSTALL else f"Updated {name} to {applied['version']}.")
    return " ".join(filter(None, (done, "Qorqbot restarted.", result["note"])))


class ExtensionTools:
    """The two tools, their job program and the reports of their results.

    Nothing changes in the running service: a change is staged and applied at the restart it asks for."""

    def __init__(self, runtime, extensions, *, index=None, app_version=None, platform=None, machine=None, restart=None):
        from qorqut import extension_registry
        self.runtime, self.extensions, self.machine, self.restart = runtime, extensions, machine, restart
        self.app, self.paths, self.programs = runtime.application, runtime.paths, runtime.programs
        self.signoffs = runtime.signoffs
        self.index = index or (lambda: extension_index.app_index(self.paths))
        self.app_version = extension_registry.app_version() if app_version is None else app_version
        self.platform = platform or extension_registry.current_platform()
        # By extension id, for the owner's card: the last change's sentence, and whether it failed or left it unusable.
        self.results, self.failures = {}, {}

    def register(self):
        for name, description, prepare, more in (
                (INSTALL_TOOL, INSTALL_DESCRIPTION, self.prepare_install, {}),
                (REMOVE_TOOL, REMOVE_DESCRIPTION, self.prepare_remove,
                 {"editable_fields": ("delete_data",), "revise": self.revise_remove})):
            self.app.registry.register(OperationDescriptor(
                name, ARGUMENTS, description=description, prepare=prepare, effect_kind="compound", supports_signoff=True,
                signoff_category="internal_change", scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}),
                resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context", apply=self.apply,
                validate_targets=self.validate_targets, takes_revision=False, proof=True, **more))
        run = ChangeProgram(self).run
        self.programs.register(Program(PROGRAM, 1, schema(_JOB, tuple(_JOB)), run, scope_kinds=("global",), external=True,
                                       recover=run, routine_allowed=False))
        return self

    def register_worker(self, uow):
        self.programs.authority.register_worker(PROGRAM, uow)

    def caller(self, ctx, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind != "agent" or ctx.project_id is not None or configured_ordubashy(uow) != ctx.principal_id:
            raise DomainError("forbidden", ONLY_ORDUBASHY)
        return ctx

    @staticmethod
    def no_change_waiting(paths):
        if change.pending(paths) is not None:
            raise DomainError("invalid_transition", change.WAITING)

    def installed(self, connection):
        return {item.id: item for item in self.extensions.list(connection=connection) if item.folder is not None}

    def install_target(self, ext_id, connection, index=None):
        """``(action, index entry, bundle)`` of installing or updating ``ext_id`` now; raises why it cannot be."""
        from qorqut.extension_registry import DOWNLOADABLE, admits

        def refuse(message):
            raise DomainError("validation_error", message)

        index = self.index() if index is None else index
        entry = None if index is None else index.entry(ext_id)
        if entry is None:
            raise DomainError("not_found", f"No extension {ext_id!r} is in the index of downloadable extensions.")
        installed = self.installed(connection)
        # Without the installed copy among the found ones, the offer judges the index version itself.
        others = [item for item in self.extensions.found if item.id != ext_id]
        offers = extension_index.offered(index, others, app_version=self.app_version, platform=self.platform, machine=self.machine)
        offer = next(item for item in offers if item.id == ext_id)
        if offer.status == extension_index.UNSUPPORTED:
            refuse(offer.note)
        action, current = change.INSTALL, installed.get(ext_id)
        if current is not None:
            action, name = change.UPDATE, current.name or ext_id
            if current.delivery != DOWNLOADABLE:
                refuse(f"{name} comes with Qorqbot, so it changes only with Qorqbot's own updates.")
            if current.version is None or not admits(entry.version, ">" + current.version):
                refuse(f"{' '.join(filter(None, (name, current.version)))} is installed, and the index has no newer version.")
        for other in entry.requires_extensions:
            if other not in installed:
                refuse(f"It needs the extension {other!r}, which is not installed. Install that one first.")
        return action, entry, index.entry_for(ext_id, extension_index.bundle_platform(self.platform, self.machine))[1]

    def prepare_install(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self.no_change_waiting(self.paths)
        action, entry, bundle = self.install_target(args["extension"], uow.connection)
        title, after = f"Install the extension {entry.name} {entry.version}", RESTARTS
        if action == change.UPDATE:
            title = f"Update the extension {entry.name} to {entry.version}"
            after += " Changes made to the extension's texts on this installation are replaced."
        return self._plan(ctx, INSTALL_TOOL, args, title, uow, {
            "extension": entry.name, "version": entry.version, "summary": entry.summary, "after_approval": after},
            action=action, version=entry.version, url=bundle.url, sha256=bundle.sha256, size=bundle.size,
            platform=bundle.platform)

    def removal_target(self, ext_id, connection):
        from qorqut.extension_registry import DOWNLOADABLE
        installed = self.installed(connection)
        current = installed.get(ext_id)
        if current is None:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        if current.delivery != DOWNLOADABLE:
            raise DomainError("validation_error", f"{current.name or ext_id} comes with Qorqbot and cannot be removed.")
        needed_by = [item.name or item.id for item in installed.values()
                     if item.manifest is not None and ext_id in item.manifest.requires_extensions]
        if needed_by:
            raise DomainError("validation_error", f"The extension {min(needed_by)} needs it. Remove that one first.")
        return current

    def prepare_remove(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self.no_change_waiting(self.paths)
        current = self.removal_target(args["extension"], uow.connection)
        # The dashboard draws the card's second button from amend_and_approve: that edit, then the approval of the result.
        return self._removal(ctx, args, current.name or current.id, current.version or "", uow, False, {
            "approve_label": "Remove", "amend_and_approve": {"label": DELETE_LABEL, "changes": {"delete_data": True}}})

    def revise_remove(self, ctx, original, changes, uow):
        if changes != {"delete_data": True}:
            raise DomainError("validation_error", "Only deleting the extension's private data can be chosen here.")
        self.caller(ctx, uow)
        fields = self.fields(plain(original.preview))
        return self._removal(ctx, plain(original.arguments), fields.get("extension", ""), fields.get("version", ""), uow, True,
                             {"approve_label": DELETE_LABEL, "amend_note": DELETE_NOTE})

    def _removal(self, ctx, args, name, version, uow, delete_data, card):
        plan = self._plan(ctx, REMOVE_TOOL, args, f"Remove the extension {name}", uow, {
            "extension": name, "version": version,
            "after_approval": f"{RESTARTS} Projects, tables and records it created stay."},
            action=change.REMOVE, delete_data=delete_data)
        return replace(plan, preview={**plain(plan.preview), **card})

    def _plan(self, ctx, operation, args, title, uow, fields, **job):
        job = {**dict.fromkeys(_JOB), "scope": "global", "extension": args["extension"], "delete_data": False, **job}
        builder = PlanBuilder(ctx, operation, plain(args), title, namespace="global", affected_scope={"kind": "global"})
        resource = PreviewResource("extension", job["extension"], "Extension")
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(resource, tuple(FieldChange(path, None, value) for path, value in fields.items())))
        shown = [(part, len(part)) for part in (builder.resources, builder.previews, builder.effects)]
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={MARKER: {"operation": operation, "agent_id": ctx.principal_id}})
        for part, count in shown:  # the owner's card does not show the queue row
            del part[count:]
        return builder.build()

    @staticmethod
    def fields(preview):
        return {field["path"]: field["after"] for item in preview.get("changes", []) for field in item.get("fields", [])}

    @staticmethod
    def _job_change(plan):
        jobs = [item for item in plan.changes if item.resource.resource_type == "jobs"]
        if len(jobs) != 1:
            raise DomainError("invalid_plan", "The prepared extension change is invalid.")
        return jobs[0]

    def validate_targets(self, ctx, plan, uow):
        self.caller(ctx, uow)
        values, removal = plain(self._job_change(plan).values), plan.operation_name == REMOVE_TOOL
        job = values.get("arguments_json") or {}
        if (values.get("kind") != PROGRAM or job.get("extension") != plan.arguments.get("extension")
                or (job.get("action") == change.REMOVE) != removal):
            raise DomainError("invalid_plan", "The prepared extension change is invalid.")
        # Another extension's waiting change is no obstacle: the job runs after that restart.
        waiting = change.pending(self.paths)
        if waiting is not None and waiting["id"] == job["extension"]:
            raise DomainError("invalid_transition", change.WAITING)
        if removal:
            self.removal_target(job["extension"], uow.connection)
            return
        action, entry, bundle = self.install_target(job["extension"], uow.connection)
        if (action, entry.version, bundle.sha256) != (job["action"], job["version"], job["sha256"]):
            raise DomainError("invalid_transition", "The index has changed since this was asked. Ask again.")

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        apply_records(ctx, plan, uow)
        return {"job_id": self._job_change(plan).resource.resource_id}

    def offers(self, ext_id, connection, index=None):
        """What the owner's card may offer now: at most one install or update, and a removal."""
        if change.pending(self.paths) is not None:
            return []

        def installing():
            action, entry, _ = self.install_target(ext_id, connection, index)
            return {"action": action, "version": entry.version}

        def removing():
            self.removal_target(ext_id, connection)
            return {"action": change.REMOVE}

        found = []
        for offer in (installing, removing):
            try:
                found.append(offer())
            except DomainError:
                pass
        return found

    def owner_change(self, ctx, ext_id, action, *, version=None, delete_data=False):
        """The owner's own click, which is its approval: stages at once and answers the sentence to show until the restart.

        ``version`` is the one the card showed. A refusal is logged and raised, and changes nothing."""
        try:
            with self.app.database.read() as uow:
                self.app.ensure_writes_open(uow)
                self.no_change_waiting(self.paths)
                if action == change.REMOVE:
                    name, bundle = self.removal_target(ext_id, uow.connection).name or ext_id, None
                else:
                    found, entry, bundle = self.install_target(ext_id, uow.connection)
                    name = entry.name
                    if (found, entry.version) != (action, version):
                        raise _problem("invalid_transition", "The index has changed since the card was shown. Look again.",
                                       "index_changed")
            outcome = _stage(self, action, ext_id, version, bundle, delete_data, requested_by=ctx.principal_id)
            if not outcome.staged:
                sentence = _not_done(name, action, outcome.note)
                self.not_staged(ext_id, sentence, outcome)
                raise _problem("operation_failed", sentence, outcome.kind)
        except DomainError as problem:
            kind = getattr(problem, "kind", None) or ("waiting" if problem.message == change.WAITING else problem.code)
            change.not_done(action, ext_id, ctx.principal_id, kind, delete_data)
            raise
        return self.results[ext_id]

    def counted(self):
        """The extensions whose code, and so whose dependency wheels, is on the import path now."""
        return set(self.extensions.code)

    def _found(self, ext_id):
        try:
            return self.extensions.get(ext_id)
        except DomainError:
            return next((item for item in self.extensions.offered if item.id == ext_id), None)

    def name_of(self, ext_id):
        return getattr(self._found(ext_id), "name", None) or ext_id

    def not_staged(self, ext_id, sentence, outcome):
        if outcome.kind != "waiting":  # then the card keeps showing the change that waits
            self.results[ext_id], self.failures[ext_id] = sentence, True

    def tell(self, signoff_id, author_id, sentence):
        """Adds ``sentence(name)`` to the Signoff as a note, which reaches the inbox of the agent that proposed it."""
        with self.app.database.transaction() as uow:
            row = uow.repository("signoffs", project_id=None).get(signoff_id)
            if row is not None:
                name = self.fields(row["preview_json"]).get("extension") or "The extension"
                self.signoffs.notes.append(InvocationContext(Principal(author_id, "system"), source="worker"), row,
                                           sentence(name), uow)

    def _kept_setup(self, ext_id):
        """Takes up the set-up again when an earlier removal kept the extension's private folder."""
        from qorqut.extension_private import PrivateFolder
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is not None and PrivateFolder(self.paths.instance_root, ext_id).path.is_dir():
            try:
                setups.kept(ext_id)
            except DomainError:
                pass  # its status stays as the start found it

    def report(self, applied):
        """Reports one change applied at this start: in the log, on the owner's card and on the Signoff it came from."""
        change.report(applied)
        ext_id, action, failed = applied["id"], applied["action"], applied["result"]["state"] == change.FAILED
        if action == change.INSTALL and not failed:
            self._kept_setup(ext_id)
        found, extra = self._found(ext_id), ""
        if (action != change.REMOVE and not failed and found is not None and found.folder is not None
                and found.status in ("needs_attention", "unsupported") and found.note):
            extra = f" It cannot be used yet: {found.note}"
        sentence = lambda name: result_sentence(name, applied) + extra
        self.results[ext_id] = sentence(getattr(found, "name", None) or ext_id)
        self.failures[ext_id] = failed or bool(extra)
        if applied.get("signoff_id"):
            with self.app.database.read() as uow:
                worker = self.programs.authority.worker_id(PROGRAM, uow)
            self.tell(applied["signoff_id"], worker, sentence)


def _stage(tools, action, ext_id, version, bundle, delete_data, **asked):
    if action == change.REMOVE:
        outcome = change.stage_removal(tools.paths, ext_id, delete_data=delete_data, restart=tools.restart, **asked)
    else:
        outcome = change.stage(tools.paths, SimpleNamespace(id=ext_id, version=version), bundle, restart=tools.restart,
                               counted=tools.counted(), **asked)
    if outcome.staged:
        tools.results[ext_id], tools.failures[ext_id] = outcome.note or RESTARTING, False
    return outcome


class ChangeProgram:
    """The job of an approved change: it stages exactly what that Signoff bound."""

    def __init__(self, tools):
        self.tools = tools

    def run(self, control, args):
        from qorqut.background.approved_send import approved_send_plan
        job, tools, action, ext_id = control.job, self.tools, args["action"], args["extension"]
        delete_data = args.get("delete_data", False)
        operation, asked = REMOVE_TOOL if action == change.REMOVE else INSTALL_TOOL, job.get("initiated_by_principal_id")
        if (job.get("definition_ref_json") or {}).get(MARKER) != {"operation": operation, "agent_id": asked}:
            raise DomainError("forbidden", "This extension change is not backed by an approved owner Signoff.")
        with control.service.database.read() as uow:
            approved_send_plan(job, args, operation, uow)
            signoff_id = uow.connection.execute(
                "SELECT id FROM signoffs WHERE operation_name=? AND state='applied' "
                "AND json_extract(apply_result_json,'$.data.job_id')=?", (operation, job["id"])).fetchone()[0]
        if not self.done(job, signoff_id):
            control.check()
            bundle = None if action == change.REMOVE else extension_index.Bundle(
                args["platform"], args["url"], args["sha256"], args["size"])
            outcome = _stage(tools, action, ext_id, args["version"], bundle, delete_data, requested_by=asked,
                                   signoff_id=signoff_id)
            if outcome.kind == "waiting":
                return ProgramPending(retry_after=60)  # seconds; one change at a time waits for the restart
            if not outcome.staged:
                change.not_done(action, ext_id, asked, outcome.kind, delete_data)
                tools.not_staged(ext_id, _not_done(tools.name_of(ext_id), action, outcome.note), outcome)
                tools.tell(signoff_id, job["principal_id"], lambda name: _not_done(name, action, outcome.note))
                raise DomainError("operation_failed", outcome.note)
            if outcome.note:
                tools.tell(signoff_id, job["principal_id"], lambda name: outcome.note)
        return ProgramResult(data={"operation": operation, "staged": True})

    def done(self, job, signoff_id):
        """Whether an earlier run staged this change: it still waits, or this program's worker noted its result."""
        waiting = change.pending(self.tools.paths)
        if waiting is not None and waiting["signoff_id"] == signoff_id:
            return True
        with self.tools.app.database.read() as uow:
            return uow.connection.execute("SELECT 1 FROM signoff_notes WHERE signoff_id=? AND created_by=? LIMIT 1",
                                          (signoff_id, job["principal_id"])).fetchone() is not None
