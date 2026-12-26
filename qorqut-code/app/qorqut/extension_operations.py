"""The tools on installed extensions; typed values never reach a plan (`hold`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import hashlib
import hmac
import json
import secrets
import threading
import time

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, plain

from qorqut import extension_contract
from qorqut.agents.roles import require_not_watcher
from qorqut.extension_setup import can_set_up
from qorqut.extensions import SetupStart
from qorqut.native_chat.extension_restart import SESSION

TOOLS = frozenset({"extensions_list", "extensions_setup", "extensions_switch"})
# Plus the two of domains.extension_tools: no agent's while ExtensionRegistry.in_use() is false.
MANAGING = TOOLS | {"extensions_install", "extensions_remove"}
COMMON = {"scope_kinds": frozenset({"global"}), "global_capability": "read_global_context", "supports_signoff": False,
          "resolve_namespace": lambda ctx, args: "global"}
SCOPE = {"scope": {"const": "global"}}
EXTENSION = {"type": "string", "minLength": 1, "maxLength": 32}
SETUP_ACTIONS = ("status", "start", "give", "cancel")
# Untyped because a schema refusal quotes the refused value.
VALUES = {"description": "Only with give: an object with each field's id and its value as text."}
GUIDED = ("not_set_up", "setting_up", "needs_attention")
HELD_LIMIT = 64
HELD_SECONDS = 60.0
LIST_DESCRIPTION = ("List the extensions found on this computer. For each one it gives its id, name, summary, delivery, "
                    "version, status with its note, and the agents it is on for.")
SETUP_DESCRIPTION = (
    "Read, start or finish the set-up of one extension. action is status, start, give or cancel. While the extension is "
    "not set up, status and start give its set-up guide as guide, and for a key set-up the values to hand in as fields. "
    "Follow the guide. Then hand in the values with give, with values holding each field's id and its value. The owner "
    "can instead type them himself on the extension's card in Settings, under Connections. Signing in and scanning a "
    "code are the owner's, on that card. cancel stops a set-up that has not finished.")
SWITCH_DESCRIPTION = ("Switch one extension on or off for one agent. Switching on is refused for an agent whose role the "
                      "extension does not allow. The result says what happens to that agent's open session.")
NEXT = {
    "ready": "{name} is set up.",
    "not_set_up": "{name} is not set up.",
    "give": "{guide}Hand in the values listed in fields with the action give. The owner can instead type them on the "
            "{name} card in Settings, under Connections.",
    "setting_up": "{guide}Ask the owner to open Settings, then Connections, and finish setting up {name} on its card.",
    "needs_attention": "{name} needs attention. Ask the owner to open Settings, then Connections, and look at its card.",
    "again": "{name} needs attention: see its note. Hand in the values again with the action give and a new "
             "idempotency_key, or ask the owner to type them on its card in Settings, under Connections.",
}
FOLLOW = "Follow the guide. "
# A refused check is in the record, so the same key would repeat its answer.
GIVE_AGAIN = ("Hand in the values again with the action give and a new idempotency_key, or ask the owner to type them on "
              "the {name} card in Settings, under Connections.")
GIVE_ONLY = "values is given only with the action give."
NO_VALUES = "The action give needs values: each field's id with its value as text."
VALUES_SHAPE = "The values are text, each under the id of its field."
NOT_KEY = ("Only a set-up of kind key takes values. Signing in and scanning a code are the owner's, on the extension's "
           "card in Settings, under Connections.")
NOT_KEPT = "The values were not kept. Give them again."


def entry_view(item):
    return {"id": item.id, "name": item.name, "summary": item.summary, "delivery": item.delivery,
            "version": item.version, "status": item.status, "note": item.note, "agents": list(item.agents)}


def _later(seconds, function):
    timer = threading.Timer(seconds, function)
    timer.daemon = True
    timer.start()


def _refused(message):
    return DomainError("validation_error", message)


def _global_plan(ctx, operation, args, title):
    return PlanBuilder(ctx, operation, args, title, namespace="global", affected_scope={"kind": "global"}).build()


class ExtensionOperations:
    def __init__(self, extensions, restarts=None, *, runtime=None, clock=time.monotonic, later=None):
        # `later(seconds, function)` runs a function once; `runtime` is read only when a call needs it.
        self.extensions, self.restarts, self.runtime = extensions, restarts, runtime
        self.outcomes, self.guard = {}, threading.Lock()
        # {reference: (value, held at)}, oldest first; a per-process key keeps references saying nothing about values.
        self.held, self.clock, self._key = {}, clock, secrets.token_bytes(32)
        self.later = later or _later

    def register(self, registry):
        both, mcp = frozenset({"dashboard", "mcp"}), frozenset({"mcp"})
        records = {"effect_kind": "records", "proof": True, **COMMON}
        registry.register(OperationDescriptor("extensions_list", schema(SCOPE), description=LIST_DESCRIPTION,
                                              effect_kind="read", read=self.list, exposure=both, **COMMON))
        registry.register(OperationDescriptor(
            "extensions_setup", schema({**SCOPE, "extension": EXTENSION, "action": {"enum": list(SETUP_ACTIONS)},
                                        "values": VALUES}, ["extension", "action"]),
            description=SETUP_DESCRIPTION, prepare=self.prepare_setup, external=self.external_setup,
            apply=self.apply_setup, normalize_arguments=self.hold, exposure=mcp, **records))
        registry.register(OperationDescriptor(
            "extensions_switch",
            schema({**SCOPE, "extension": EXTENSION, "agent_id": {"type": "string", "minLength": 1, "maxLength": 200},
                    "on": {"type": "boolean"}}, ["extension", "agent_id", "on"]),
            description=SWITCH_DESCRIPTION, prepare=self.prepare, apply=self.apply, exposure=both, **records))
        return self

    def caller(self, ctx, uow, *, reading=False):
        from qorqut.agents.global_scope import active_role_holder
        from qorqut.agents.roles import LEARNING_APPLIER_ROLE
        from qorqut.management.identity import configured_ordubashy, installation_owner
        app = getattr(self.runtime, "application", None)
        if app is not None:
            ctx = app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        kind, who = ctx.principal_kind, ctx.principal_id
        if kind == "human" and who == installation_owner(uow):
            return "owner"
        if kind == "agent" and who == configured_ordubashy(uow):
            return "ordubashy"
        if reading and kind == "agent" and who == active_role_holder(uow.connection, LEARNING_APPLIER_ROLE):
            return "applier"
        raise DomainError("forbidden", "Extensions are managed by the owner and Ordubashy.")

    def list(self, ctx, args, options, uow):
        self.caller(ctx, uow, reading=True)
        return {"extensions": [entry_view(item) for item in self.extensions.list(connection=uow.connection)]}

    def hold(self, arguments):
        """`values` may arrive as JSON text."""
        if "values" not in arguments:
            return arguments
        values = arguments["values"]
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except ValueError:
                values = None
        if not (isinstance(values, Mapping)
                and all(isinstance(name, str) and isinstance(value, str) for name, value in values.items())):
            return {**arguments, "values": None}
        references = {}
        with self.guard:
            now = self.clock()
            self._prune(now)
            for name, value in values.items():
                digest = hmac.new(self._key, json.dumps([name, value]).encode(), hashlib.sha256).hexdigest()
                reference = "held:" + digest[:32]
                self.held.pop(reference, None)
                self.held[reference] = (value, now)
                references[name] = reference
            while len(self.held) > HELD_LIMIT:
                self.held.pop(next(iter(self.held)))
        held = list(references.values())
        self.later(HELD_SECONDS, lambda: self._forget(held, now))
        return {**arguments, "values": references}

    def _prune(self, now):
        for reference in [key for key, (_, at) in self.held.items() if now - at > HELD_SECONDS]:
            del self.held[reference]

    def _forget(self, references, at):
        with self.guard:
            for reference in references:
                if reference in self.held and self.held[reference][1] == at:  # not held again since
                    del self.held[reference]

    def _take(self, references):
        with self.guard:
            self._prune(self.clock())
            taken = {name: self.held.pop(reference, None) for name, reference in (references or {}).items()
                     if isinstance(reference, str)}
        if not references or len(taken) != len(references) or None in taken.values():
            return None
        return {name: value for name, (value, _) in taken.items()}

    def drop(self, args):
        if isinstance(args.get("values"), Mapping):
            self._take(args["values"])

    def prepare_setup(self, ctx, args, options, uow):
        try:
            if self.caller(ctx, uow) != "ordubashy":
                raise DomainError("forbidden", "The owner sets up an extension on its Connections card.")
            entry = self.extensions.get(args["extension"], connection=uow.connection)
            if args["action"] == "give":
                self._check_give(entry, args.get("values", {}))
            elif "values" in args:
                raise _refused(GIVE_ONLY)
        except Exception:
            self.drop(args)
            raise
        return _global_plan(ctx, "extensions_setup", args,
                            f"Set-up of the extension {args['extension']}: {args['action']}")

    @staticmethod
    def _check_give(entry, values):
        manifest = entry.manifest
        if manifest is None or manifest.setup_kind != "key":
            raise _refused(NOT_KEY)
        if values is None:
            raise _refused(VALUES_SHAPE)
        if not values:
            raise _refused(NO_VALUES)
        fields = [field.id for field in manifest.setup_fields]
        if any(name not in fields for name in values):
            raise _refused("Only these values are accepted: " + ", ".join(fields))
        missing = [name for name in fields if name not in values]
        if missing:
            raise _refused("These values are missing: " + ", ".join(missing))

    def external_setup(self, ctx, plan):
        args = plain(plan.arguments)
        ext_id, action = args["extension"], args["action"]
        values = self._take(args.get("values")) if action == "give" else None
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is None:
            raise DomainError("operation_unavailable", "Extensions cannot be set up in this composition.")
        if action == "give":
            if values is None:
                raise DomainError("operation_failed", NOT_KEPT, retryable=True)
            entry = setups.accept(ext_id, values)
        elif action == "start":
            entry = setups.start(ext_id, SetupStart("ordubashy", agent_id=ctx.principal_id))
        elif action == "cancel":
            entry = setups.cancel(ext_id)
        else:
            entry = setups.status(ext_id)
        shown = {}
        if action in ("start", "status"):
            entry, shown = self.guidance(entry)
        with self.guard:
            self.outcomes[plan.payload_hash] = (entry, shown)
            while len(self.outcomes) > 64:
                self.outcomes.pop(next(iter(self.outcomes)))

    def guidance(self, entry):
        manifest = entry.manifest
        if manifest is None or entry.status not in GUIDED or not can_set_up(entry):
            return entry, {}
        shown = {}
        if manifest.setup_guide is not None and getattr(self.extensions, "layer", None) is not None:
            text, findings = extension_contract.read_guide(lambda path: self.extensions.plugin_file(entry.id, path),
                                                           manifest.setup_guide)
            if findings:
                self.extensions.refuse(entry.id, f"Its plugin part in the agentic layer cannot be used: {findings[0]}")
                return self.extensions.get(entry.id), {}
            shown["guide"] = text.strip()
        if manifest.setup_kind == "key":
            shown["fields"] = [{"id": field.id, "label": field.label, "secret": field.secret}
                               for field in manifest.setup_fields]
        return entry, shown

    def apply_setup(self, ctx, plan, uow):
        with self.guard:
            outcome = self.outcomes.pop(plan.payload_hash, None)
        if outcome is None:
            raise DomainError("operation_failed", "The set-up was not changed. Try again.", retryable=True)
        entry, shown = outcome
        return {"extension": entry_view(entry), "next": self.next(entry, plain(plan.arguments)["action"], shown),
                **shown}

    @staticmethod
    def next(entry, action, shown):
        manifest, status = entry.manifest, entry.status
        name = manifest.name if manifest else entry.id
        kind = manifest.setup_kind if manifest else None
        guided = "guide" in shown
        if action == "give" and status != "ready":
            return entry.note + " " + GIVE_AGAIN.format(name=name) if entry.note else NEXT["again"].format(name=name)
        # Only start and status answer with the guide and fields.
        if (action in ("start", "status") and status in ("not_set_up", "setting_up") and can_set_up(entry)
                and (kind == "key" or status == "setting_up" or guided)):
            step = NEXT["give" if kind == "key" else "setting_up"].format(name=name, guide=FOLLOW if guided else "")
            return NEXT["not_set_up"].format(name=name) + " " + step if status == "not_set_up" else step
        if status == "needs_attention" and kind == "key" and can_set_up(entry):
            return NEXT["again"].format(name=name)
        sentence = NEXT.get(status)
        return sentence.format(name=name) if sentence else entry.note

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        require_not_watcher(uow.connection, ctx, args["agent_id"])
        self.extensions.check_switch(args["extension"], args["agent_id"], args["on"], connection=uow.connection)
        return _global_plan(ctx, "extensions_switch", args,
                            f"Switch the extension {args['extension']} {'on' if args['on'] else 'off'}")

    def apply(self, ctx, plan, uow):
        self.caller(ctx, uow)
        args = plain(plan.arguments)
        require_not_watcher(uow.connection, ctx, args["agent_id"])
        ext_id, agent_id, on = args["extension"], args["agent_id"], args["on"]
        before = self.extensions.is_on(ext_id, agent_id, connection=uow.connection)
        in_effect = self.extensions.switch(ext_id, agent_id, on, uow=uow)
        session = SESSION[self.restarts.expected(agent_id, in_effect != before)] if self.restarts is not None else None
        return {"extension": ext_id, "agent_id": agent_id, "on": on, "in_effect": in_effect, "session": session}


def register(registry, extensions, restarts=None, *, runtime=None):
    return ExtensionOperations(extensions, restarts, runtime=runtime).register(registry)
