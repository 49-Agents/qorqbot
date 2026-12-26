"""The three tools on installed extensions: the list, the set-up, and switching one on or off for an agent.

They are the owner's and Ordubashy's. The owner reaches the list and the switch on his own route; Ordubashy has all three
as tools, and the Learning Applier may read the list. The policy gives them to no other role, and each handler proves the
caller in person on every call: the installation owner, the configured Ordubashy, or for the list the active Learning
Applier, never a delegated identity. While no extension is found on the installation they are listed for no agent and
callable by none (``qorqut.agents.resolver.contract_tools_in_effect``), so every agent's tools are as they were.

``extensions_setup`` reads, starts, finishes and cancels a set-up. While the extension is not set up, ``status`` and
``start`` give its set-up guide (``setup.guide``, read from the agentic layer's copy of the plugin part) and, for set-up
kind ``key``, the fields to hand in. ``give`` hands in the values of a ``key`` set-up through
``ExtensionSetups.accept``, the path the owner's Connections card takes too. Typed values never reach the plan: ``hold``
takes them out of the arguments before the engine hashes them or builds a plan, and keeps them in this process's memory
only, under a reference the plan carries in their place, until ``external_setup`` hands them to the set-up (or a bounded
time has passed). So they are in no receipt, Signoff, log line, result, note or error. Signing in and scanning a code
stay the owner's, on the card.

A switch is written in the operation's own unit (``ExtensionRegistry.switch``); after it commits, the open session of
the agent is restarted when what the agent has in effect changed (``native_chat/extension_restart.py``).
"""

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
# Every tool that manages extensions, these three and the two of downloadable extensions (``domains.extension_tools``):
# no agent's while the registry has nothing in use (``ExtensionRegistry.in_use``), each by its policy once it has.
MANAGING = TOOLS | {"extensions_install", "extensions_remove"}
COMMON = {"scope_kinds": frozenset({"global"}), "global_capability": "read_global_context", "supports_signoff": False,
          "resolve_namespace": lambda ctx, args: "global"}
SCOPE = {"scope": {"const": "global"}}
EXTENSION = {"type": "string", "minLength": 1, "maxLength": 32}
SETUP_ACTIONS = ("status", "start", "give", "cancel")
# No type in the schema: a schema refusal quotes the refused value, so the shape is checked here with fixed sentences.
VALUES = {"description": "Only with give: an object with each field's id and its value as text."}
# The statuses at which status and start give the guide and the fields.
GUIDED = ("not_set_up", "setting_up", "needs_attention")
# Values held between ``hold`` and ``external_setup``: at most this many at once, each forgotten this many seconds after
# it was held, whether or not a later call takes it.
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
# What follows a refused check: its answer is in the record, so the same key would give that answer again.
GIVE_AGAIN = ("Hand in the values again with the action give and a new idempotency_key, or ask the owner to type them on "
              "the {name} card in Settings, under Connections.")
GIVE_ONLY = "values is given only with the action give."
NO_VALUES = "The action give needs values: each field's id with its value as text."
VALUES_SHAPE = "The values are text, each under the id of its field."
NOT_KEY = ("Only a set-up of kind key takes values. Signing in and scanning a code are the owner's, on the extension's "
           "card in Settings, under Connections.")
NOT_KEPT = "The values were not kept. Give them again."


def entry_view(item) -> dict:
    """What the tools show of one extension. Never a set-up value."""
    return {"id": item.id, "name": item.name, "summary": item.summary, "delivery": item.delivery,
            "version": item.version, "status": item.status, "note": item.note, "agents": list(item.agents)}


def _later(seconds, function):
    """Run ``function`` once, ``seconds`` from now, on a daemon thread: a value that reached no set-up is forgotten."""
    timer = threading.Timer(seconds, function)
    timer.daemon = True
    timer.start()


class ExtensionOperations:
    def __init__(self, extensions, restarts=None, *, runtime=None, clock=time.monotonic, later=None):
        # ``runtime`` gives the application and ``extension_setups``, read when a call needs them. ``later`` runs a
        # function once after a number of seconds.
        self.extensions, self.restarts, self.runtime = extensions, restarts, runtime
        self.outcomes, self.guard = {}, threading.Lock()
        # Values of give between ``hold`` and ``external_setup``: ``{reference: (value, held at)}``, oldest first. The key
        # of the references is this process's own, so a reference says nothing about its value.
        self.held, self.clock, self._key = {}, clock, secrets.token_bytes(32)
        self.later = later or _later

    def register(self, registry):
        registry.register(OperationDescriptor("extensions_list", schema(SCOPE), description=LIST_DESCRIPTION,
                                              effect_kind="read", read=self.list,
                                              exposure=frozenset({"dashboard", "mcp"}), **COMMON))
        registry.register(OperationDescriptor(
            "extensions_setup", schema({**SCOPE, "extension": EXTENSION, "action": {"enum": list(SETUP_ACTIONS)},
                                        "values": VALUES}, ["extension", "action"]),
            description=SETUP_DESCRIPTION, effect_kind="records", proof=True, prepare=self.prepare_setup, external=self.external_setup,
            apply=self.apply_setup, normalize_arguments=self.hold, exposure=frozenset({"mcp"}), **COMMON))
        registry.register(OperationDescriptor(
            "extensions_switch",
            schema({**SCOPE, "extension": EXTENSION, "agent_id": {"type": "string", "minLength": 1, "maxLength": 200},
                    "on": {"type": "boolean"}}, ["extension", "agent_id", "on"]),
            description=SWITCH_DESCRIPTION, effect_kind="records", proof=True, prepare=self.prepare, apply=self.apply,
            exposure=frozenset({"dashboard", "mcp"}), **COMMON))
        return self

    # ----- who may call ------------------------------------------------------------------------------------------------

    def caller(self, ctx, uow, *, reading=False) -> str:
        """``owner`` or ``ordubashy``, after proving the caller in person at Global; for the list also ``applier``."""
        from qorqut.agents.global_scope import active_role_holder
        from qorqut.agents.roles import LEARNING_APPLIER_ROLE
        from qorqut.management.identity import configured_ordubashy, installation_owner
        app = getattr(self.runtime, "application", None)
        if app is not None:
            ctx = app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        if ctx.principal_kind == "human" and ctx.principal_id == installation_owner(uow):
            return "owner"
        if ctx.principal_kind == "agent" and ctx.principal_id == configured_ordubashy(uow):
            return "ordubashy"
        if (reading and ctx.principal_kind == "agent"
                and ctx.principal_id == active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)):
            return "applier"
        raise DomainError("forbidden", "Extensions are managed by the owner and Ordubashy.")

    # ----- the list ----------------------------------------------------------------------------------------------------

    def list(self, ctx, args, options, uow):
        self.caller(ctx, uow, reading=True)
        return {"extensions": [entry_view(item) for item in self.extensions.list(connection=uow.connection)]}

    # ----- the values of give ------------------------------------------------------------------------------------------

    def hold(self, arguments):
        """The registry's ``normalize_arguments``: runs on the checked arguments before the engine hashes them, looks
        anything up or builds a plan. The engine may still end the call before a set-up takes the values, so each of them
        is also forgotten ``HELD_SECONDS`` after this call. ``values`` sent as text (a client showing the untyped
        argument as text) is read as JSON; any other shape becomes None, refused by ``prepare_setup`` with a fixed
        sentence."""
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
        """Forget the values one call held, each only while no later call has held its reference again."""
        with self.guard:
            for reference in references:
                if reference in self.held and self.held[reference][1] == at:
                    del self.held[reference]

    def _take(self, references) -> dict | None:
        """The held values of ``references`` by field id, each dropped from ``held``; None when any of them is gone."""
        with self.guard:
            self._prune(self.clock())
            taken = {name: self.held.pop(reference, None) for name, reference in (references or {}).items()
                     if isinstance(reference, str)}
        if not references or len(taken) != len(references) or any(item is None for item in taken.values()):
            return None
        return {name: value for name, (value, _) in taken.items()}

    def drop(self, args):
        """Forget the values a refused call held."""
        if isinstance(args.get("values"), Mapping):
            self._take(args["values"])

    # ----- the set-up --------------------------------------------------------------------------------------------------

    def prepare_setup(self, ctx, args, options, uow):
        try:
            if self.caller(ctx, uow) != "ordubashy":
                raise DomainError("forbidden", "The owner sets up an extension on its Connections card.")
            entry = self.extensions.get(args["extension"], connection=uow.connection)
            if args["action"] == "give":
                self._check_give(entry, args.get("values", {}))
            elif "values" in args:
                raise DomainError("validation_error", GIVE_ONLY)
        except Exception:
            self.drop(args)
            raise
        return PlanBuilder(ctx, "extensions_setup", args, f"Set-up of the extension {args['extension']}: {args['action']}",
                           namespace="global", affected_scope={"kind": "global"}).build()

    @staticmethod
    def _check_give(entry, values):
        """Refuse a give that cannot reach a key set-up. Field ids are not secret; values are never named."""
        manifest = entry.manifest
        if manifest is None or manifest.setup_kind != "key":
            raise DomainError("validation_error", NOT_KEY)
        if values is None:
            raise DomainError("validation_error", VALUES_SHAPE)
        if not values:
            raise DomainError("validation_error", NO_VALUES)
        fields = [field.id for field in manifest.setup_fields]
        if any(name not in fields for name in values):
            raise DomainError("validation_error", "Only these values are accepted: " + ", ".join(fields))
        missing = [name for name in fields if name not in values]
        if missing:
            raise DomainError("validation_error", "These values are missing: " + ", ".join(missing))

    def external_setup(self, ctx, plan):
        """The set-up step itself, outside any transaction: ``ExtensionSetups`` writes the status in its own."""
        args = plain(plan.arguments)
        values = self._take(args.get("values")) if args["action"] == "give" else None
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is None:
            raise DomainError("operation_unavailable", "Extensions cannot be set up in this composition.")
        ext_id, action = args["extension"], args["action"]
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
            while len(self.outcomes) > 64:      # an outcome whose apply never ran is not kept forever
                self.outcomes.pop(next(iter(self.outcomes)))

    def guidance(self, entry):
        """The extension and what Ordubashy is given to set it up while it is not set up: ``guide``, the text
        ``setup.guide`` names in the agentic layer's copy of the plugin part, and for kind ``key`` the ``fields`` to hand
        in. Nothing once it is ready or while set-up cannot work. A guide the layer copy no longer holds as the contract
        says refuses the extension until the next start, as a broken hook text does."""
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
    def next(entry, action, shown) -> str | None:
        """The one sentence on what comes next. After give, the check's note and how to hand in again when the values
        were refused."""
        name = entry.manifest.name if entry.manifest else entry.id
        kind = entry.manifest.setup_kind if entry.manifest else None
        status, guided = entry.status, "guide" in shown
        if action == "give" and status != "ready":
            if entry.note:
                return entry.note + " " + GIVE_AGAIN.format(name=name)
            return NEXT["again"].format(name=name)
        # Only start and status answer with the guide and the fields, so only they say to hand them in.
        if action in ("start", "status") and status in ("not_set_up", "setting_up") and can_set_up(entry) and (
                kind == "key" or status == "setting_up" or guided):
            step = NEXT["give" if kind == "key" else "setting_up"].format(name=name, guide=FOLLOW if guided else "")
            return NEXT["not_set_up"].format(name=name) + " " + step if status == "not_set_up" else step
        if status == "needs_attention" and kind == "key" and can_set_up(entry):
            return NEXT["again"].format(name=name)
        sentence = NEXT.get(status)
        return sentence.format(name=name) if sentence else entry.note

    # ----- the switch --------------------------------------------------------------------------------------------------

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        require_not_watcher(uow.connection, ctx, args["agent_id"])
        # Refused here, before a plan exists, as it would be when applied.
        self.extensions.check_switch(args["extension"], args["agent_id"], args["on"], connection=uow.connection)
        title = f"Switch the extension {args['extension']} {'on' if args['on'] else 'off'}"
        return PlanBuilder(ctx, "extensions_switch", args, title, namespace="global",
                           affected_scope={"kind": "global"}).build()

    def apply(self, ctx, plan, uow):
        self.caller(ctx, uow)
        args = plain(plan.arguments)
        require_not_watcher(uow.connection, ctx, args["agent_id"])
        before = self.extensions.is_on(args["extension"], args["agent_id"], connection=uow.connection)
        in_effect = self.extensions.switch(args["extension"], args["agent_id"], args["on"], uow=uow)
        # ``session`` says in one sentence what happens to the agent's session once this commits.
        session = (SESSION[self.restarts.expected(args["agent_id"], in_effect != before)]
                   if self.restarts is not None else None)
        return {"extension": args["extension"], "agent_id": args["agent_id"], "on": args["on"], "in_effect": in_effect,
                "session": session}


def register(registry, extensions, restarts=None, *, runtime=None):
    return ExtensionOperations(extensions, restarts, runtime=runtime).register(registry)
