from __future__ import annotations

import re
import threading
from dataclasses import replace

from qorqut_operations import local_time
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.records import public_ids

from qorqut import account, agent_trust, connectors, dashboard_preferences, owner_settings
from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import require_not_watcher
from qorqut.browser import setup, sign_in
from qorqut.extension_setup import CHECK_FAILED, KEY_REFUSED
from qorqut.managed_runtime import mode, options as stored_options
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.native_chat import launch_options
from qorqut.service import local

SECTIONS = ("connections", "agents", "display", "about")
NOTIFY = ("replies", "signoffs", "reminders", "routines")
# The extensions whose key may come from Global Settings.
KEY_FROM_SETTINGS = frozenset({"openrouter"})

GET_DESCRIPTION = (
    "Coordinator read. The owner's Settings page as it is now. sections is optional (connections, agents, display, about; "
    "all when omitted). Never returns a key, a password or a token. Changes nothing. How to use it: the qorqut-role-owner-settings skill.")
SET_DESCRIPTION = (
    "Coordinator write. Changes one of the owner's settings through the same checks as the owner's own Settings page. "
    "How to use it: the qorqut-role-owner-settings skill. setting and the fields of value:\n"
    "- extension_key: {extension: openrouter, environment_key: a Global Settings variable holding the key} or "
    "{extension, remove: true}. Never a key itself. treg's key is not set here: the owner types it on the treg card in "
    "Settings, Connections, or Ordubashy hands it in with extensions_setup.\n"
    "- agent_options: {agent_id, client?: claude or codex, model?, effort?}; null clears a field.\n"
    "- agent_client: {provider: claude or codex, action: download, cancel_download, connect or cancel_connect}.\n"
    "- agent_run_mode: {mode: managed or terminal, force?, trust?}. Ends every session, yours too; needs force true.\n"
    "- agent_folder_trust: {granted}. testing_mode: {enabled}. Both true or false. Testing mode off switches the Learning Applier off and sends him nothing.\n"
    "- website_sign_out: {site}. agent_browser: {action: retry}.\n"
    "- appearance: {theme?: dark, light or system, text_size?: small, default or large}.\n"
    "- notifications: {replies?, signoffs?, reminders?, routines?}, each true or false.\n"
    "- timezone: {timezone: an IANA zone such as America/Puerto_Rico}. The one clock of the whole installation; applies at once.\n"
    "- account: {action: start, email}, {action: verify, email, code, use: personal or work, company?} or {action: sign_out}.\n"
    "Returns setting and result, the new state of what changed.")


def _text(limit):
    return lambda value: isinstance(value, str) and 0 < len(value) <= limit


def _clearable(limit):
    return lambda value: value is None or isinstance(value, str) and len(value) <= limit


def _one_of(*allowed):
    return lambda value: isinstance(value, (str, bool)) and value in allowed


def _flag(value):
    return type(value) is bool


def _variable(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", value) is not None


# Per setting the shapes ``value`` may have, each ``(required, optional)`` of field name -> check. The function behind the
# owner's own route checks the rest (a model's name, a site, an email).
SHAPES = {
    "extension_key": (({"extension": _text(40), "environment_key": _variable}, {}),
                      ({"extension": _text(40), "remove": _one_of(True)}, {})),
    "agent_options": (({"agent_id": _text(200)}, {"client": _clearable(20), "model": _clearable(100), "effort": _clearable(20)}),),
    "agent_client": (({"provider": _one_of("claude", "codex"),
                       "action": _one_of("download", "cancel_download", "connect", "cancel_connect")}, {}),),
    "agent_run_mode": (({"mode": _one_of("managed", "terminal")}, {"force": _flag, "trust": _flag}),),
    "agent_folder_trust": (({"granted": _flag}, {}),),
    "testing_mode": (({"enabled": _flag}, {}),),
    "website_sign_out": (({"site": _text(300)}, {}),),
    "agent_browser": (({"action": _one_of("retry")}, {}),),
    "appearance": (({}, {"theme": _one_of("dark", "light", "system"), "text_size": _one_of("small", "default", "large")}),),
    "notifications": (({}, dict.fromkeys(NOTIFY, _flag)),),
    "timezone": (({"timezone": _text(64)}, {}),),
    "account": (({"action": _one_of("start"), "email": _text(320)}, {}),
                ({"action": _one_of("verify"), "email": _text(320), "code": _text(20), "use": _one_of("personal", "work")},
                 {"company": _text(200), "marketing_ok": _flag}),
                ({"action": _one_of("sign_out")}, {})),
}
SETTINGS = tuple(SHAPES)
AT_LEAST_ONE = frozenset({"agent_options", "appearance", "notifications"})


def check_value(setting: str, value) -> dict:
    shapes = SHAPES[setting]
    for required, optional in shapes if isinstance(value, dict) else ():
        checks = {**required, **optional}
        if (required.keys() <= value.keys() <= checks.keys() and all(checks[name](item) for name, item in value.items())
                and (setting not in AT_LEAST_ONE or value.keys() & optional.keys())):
            return dict(value)
    takes = "; or ".join(", ".join([*required, *(f"{name}?" for name in optional)]) for required, optional in shapes)
    raise DomainError("validation_error", f"The value of {setting} is not valid. It takes: {takes}. "
                                          "settings_set's description gives the allowed values.")


def _pick(view, *names):
    return {name: view.get(name) for name in names}


def _try(reader, *args, **options):
    """What ``reader`` returns or, so that one unreadable part never hides the others, why it cannot be read."""
    try:
        return reader(*args, **options)
    except DomainError as problem:
        return {"unavailable": str(problem)}
    except Exception:  # noqa: BLE001
        return {"unavailable": "This could not be read right now."}


class SettingsTools:
    """The owner's Settings page for the configured coordinator in person. Every change calls the function behind the owner's
    own route as the owner. No key is ever taken or returned: a call names the Global Settings variable that holds it."""

    def __init__(self, runtime, *, environment=None):
        self.runtime, self.app = runtime, runtime.application
        self.environment = environment or self._global_environment
        # Results of ``external`` by plan hash, until ``apply`` hands them back.
        self.outcomes, self.guard = {}, threading.Lock()

    def register(self):
        scope = {"scope": {"const": "global"}}
        sections = {"type": "array", "items": {"enum": list(SECTIONS)}, "uniqueItems": True, "minItems": 1}
        common = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context", supports_signoff=False,
                      exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global")
        register = self.runtime.registry.register
        register(OperationDescriptor("settings_get", schema({**scope, "sections": sections}), description=GET_DESCRIPTION,
                                     effect_kind="read", read=self.read, **common))
        register(OperationDescriptor(
            "settings_set", schema({**scope, "setting": {"enum": list(SETTINGS)}, "value": {"type": "object"}}, ("setting", "value")),
            description=SET_DESCRIPTION, effect_kind="records", prepare=self.prepare, proof=True, external=self.external,
            apply=self.apply, **common))
        self.runtime.settings_tools = self
        return self

    def caller(self, ctx, uow) -> str:
        """The installation owner's id, once the caller is proven to be the configured coordinator."""
        current = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        owner, coordinator = installation_owner(uow), configured_ordubashy(uow)
        if owner and coordinator and (current.principal_kind, current.principal_id) == ("agent", coordinator):
            return owner
        raise DomainError("forbidden", "The owner's settings are for the owner and Ordubashy")

    @staticmethod
    def _require_changeable(ctx, setting, value, uow):
        """The Watcher's options are the owner's alone. ``value`` is opaque to the call's translation of public ids, so the
        id is looked up here."""
        if setting == "agent_options":
            found = public_ids.resolve(uow.connection, value["agent_id"])
            require_not_watcher(uow.connection, ctx, found[1] if found else value["agent_id"])

    def read(self, ctx, args, options, uow):
        owner = self.caller(ctx, uow)
        result = {name: getattr(self, "_" + name)(owner) for name in args.get("sections") or SECTIONS}
        return plain({**result, "environment": "Read with environment_list and environment_get; change with environment_set."})

    def _part(self, name, message):
        part = getattr(self.runtime, name, None)
        if part is None:
            raise DomainError("operation_unavailable", message)
        return part

    def _switch(self):
        return self._part("runtime_switch", "Switching how agents run is not available")

    def _chat(self):
        return self._part("native_chat", "Agent options are not available")

    @property
    def _directory(self):
        return self.runtime.paths.runtime

    def _connections(self, owner):
        return {"extensions": _try(lambda: connectors.view(self.runtime)["connectors"]),
                "agent_browser": _try(lambda: self._browser(setup.view)), "websites": _try(sign_in.accounts, self.runtime)}

    def _browser(self, view):
        return _pick(view(self.runtime), "state", "ready", "explanation", "diagnostic")

    def _roster(self):
        """``(agent_id, name)`` of the active global agents."""
        with self.runtime.database.read() as uow:
            return [(row["agent_id"], row["name"]) for row in uow.connection.execute(
                "SELECT agent_id,name FROM agent_profiles WHERE status='active' ORDER BY name").fetchall()
                if active_global(uow.connection, row["agent_id"]) is not None]

    def _agents(self, owner):
        def agents():
            chat, ready, rows = self._chat(), stored_options.ready_function(), []
            for agent_id, name in self._roster():
                view = _try(launch_options.view, chat, self.runtime, owner, agent_id, ready=ready)
                rows.append({"agent_id": agent_id, "name": name, **{key: view[key] for key in (
                    "client", "model", "effort", "default_model", "default_effort", "effective_client", "session_open",
                    "unavailable") if key in view}})
            return rows

        return {"run_mode": _try(lambda: _pick(self._switch().view(owner), "mode", "recommended", "busy", "switching", "last")),
                "clients": _try(lambda: owner_settings.for_agents(owner_settings.agent_clients_view())),
                "folder_trust": _try(lambda: agent_trust.consent(self._directory)["granted"]),
                "testing_mode": _try(lambda: dashboard_preferences.testing_mode(self._directory, owner)["enabled"]),
                "agents": _try(agents)}

    def _display(self, owner):
        def display():
            fields = dashboard_preferences.display(self._directory, owner)["fields"]

            def chosen(prefix, names):
                return {name: fields[prefix + name]["value"] for name in names if prefix + name in fields}

            return {"appearance": chosen("", ("theme", "text_size")), "notifications": chosen("notify_", NOTIFY),
                    "timezone": {"timezone": local_time.current_timezone(), "source": local_time.timezone_source()},
                    "note": "Only what you set is listed. Each of the owner's browsers keeps its own choice after applying yours."}
        return _try(display)

    def _about(self, owner):
        about = _try(lambda: owner_settings.about_view(runtime_directory=self._directory))
        return {**(about if isinstance(about, dict) else {"about": about}), "account": _try(lambda: account.owner_view(self._directory))}

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        setting = args["setting"]
        value = check_value(setting, args["value"])
        if setting == "extension_key" and value["extension"] not in KEY_FROM_SETTINGS:
            raise DomainError("validation_error", "A key can be set for: " + ", ".join(sorted(KEY_FROM_SETTINGS)))
        self._require_changeable(ctx, setting, value, uow)
        return PlanBuilder(ctx, "settings_set", args, f"Change the owner's setting {setting}").build()

    def external(self, ctx, plan):
        """Makes the change, outside any transaction: the owner's functions take their own locks and may ask a provider."""
        args = plain(plan.arguments)
        value = check_value(args["setting"], args["value"])
        with self.runtime.database.read() as uow:
            owner = self.caller(ctx, uow)
            self._require_changeable(ctx, args["setting"], value, uow)      # the change happens here, not in ``apply``
        outcome = getattr(self, "_set_" + args["setting"])(owner, value)
        with self.guard:
            self.outcomes[plan.payload_hash] = outcome
            while len(self.outcomes) > 64:  # an outcome whose ``apply`` never ran
                del self.outcomes[next(iter(self.outcomes))]

    def apply(self, ctx, plan, uow):
        self.caller(ctx, uow)
        with self.guard:
            if plan.payload_hash not in self.outcomes:
                raise DomainError("operation_failed", "The setting was not changed. Try again.", retryable=True)
            return plain({"setting": plan.arguments["setting"], "result": self.outcomes.pop(plan.payload_hash)})

    def _global_environment(self, name):
        if name in local.IDENTITY_KEYS:  # never read: the runtime's own identity bindings
            return None
        try:
            pairs = local.LocalFiles(self.runtime).environment_pairs(None)
        except (OSError, UnicodeError):
            raise DomainError("configuration_unavailable", "Settings could not be read") from None
        return next((pair["value"] for pair in pairs if pair["key"] == name), None)

    def _key_field(self, extension):
        """The id of the one secret field of a loaded extension that is set up with a key, or None."""
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is None or getattr(self.runtime, "extension_setups", None) is None or extension not in registry.loaded:
            return None
        try:
            manifest = registry.get(extension).manifest
        except DomainError:
            return None
        fields = manifest.setup_fields if manifest is not None and manifest.setup_kind == "key" else ()
        return fields[0].id if len(fields) == 1 and fields[0].secret else None

    def _set_extension_key(self, owner, value):
        extension = value["extension"]
        field = self._key_field(extension)
        if field is None:
            raise DomainError("operation_unavailable", f"{extension} is not part of this installation")
        setups = self.runtime.extension_setups
        if value.get("remove"):
            return {"status": setups.disconnect(extension).status}
        key = self.environment(value["environment_key"])
        if not key:
            raise DomainError("not_found", f"Global Settings has no value named {value['environment_key']}. Save the key there "
                                           "first with environment_set, or ask the owner which variable holds it.")
        # A refused key leaves an extension that was ready with its old key and status.
        entry = setups.accept(extension, {field: key}, keep_ready=True)
        if entry.status == "needs_attention":
            raise DomainError(KEY_REFUSED, entry.note or CHECK_FAILED)
        return {"status": entry.status}

    def _set_agent_options(self, owner, value):
        body = {name: item for name, item in value.items() if name != "agent_id"}
        return launch_options.change(self._chat(), self.runtime, owner, value["agent_id"], body)

    def _set_agent_client(self, owner, value):
        return owner_settings.for_agents(owner_settings.agent_clients_action(value["provider"], value["action"]))

    def _set_agent_run_mode(self, owner, value):
        view = self._switch().start(owner, value["mode"], force=bool(value.get("force")), trust=bool(value.get("trust")))
        return {name: view[name] for name in ("accepted", "changed", "mode", "busy", "switching", "last") if name in view}

    def _set_agent_folder_trust(self, owner, value):
        if not mode.is_terminal(self.runtime.paths):
            raise DomainError("terminal_mode_off", "Agents run as managed sessions on this installation, so folder trust "
                                                   "is not needed.")
        return agent_trust.owner_view(self.runtime, value)

    def _set_testing_mode(self, owner, value):
        return dashboard_preferences.testing_mode(self._directory, owner, value)

    def _set_website_sign_out(self, owner, value):
        return sign_in.sign_out(self.runtime, value["site"])

    def _set_agent_browser(self, owner, value):
        return self._browser(setup.ensure_all)

    def _set_appearance(self, owner, value):
        dashboard_preferences.display(self._directory, owner, value)
        return self._display(owner)

    def _set_notifications(self, owner, value):
        return self._set_appearance(owner, {"notify_" + kind: on for kind, on in value.items()})

    def _set_timezone(self, owner, value):
        return dashboard_preferences.operational_timezone(self._directory, value)

    def _set_account(self, owner, value):
        action = value.pop("action")
        if action == "sign_out":
            return account.logout(self._directory)
        return (account.start if action == "start" else account.verify)(self._directory, value)
