"""What the Connections card of a contract extension reads and sends: the one place for its shapes.

The card is drawn by Qorqbot from the manifest and the status (EXTENSION-CONTRACT.md section 10, rule 13). Every
extension has one entry of ``kind`` ``contract`` in the list ``qorqut.connectors`` gives:

    {"id": "keyed", "kind": "contract", "name": "Keyed", "summary": "...", "version": "1.0.0",
     "delivery": "downloadable", "status": "not_set_up", "note": null, "can_set_up": true,
     "setup": {"kind": "key", "fields": [{"id": "token", "label": "Token", "secret": true}]},
     "agents": [{"agent_id": "...", "name": "Ordubashy", "role": "ordubashy", "on": true, "in_effect": false}],
     "offers": [{"action": "update", "version": "1.0.1"}, {"action": "remove"}], "result": null, "restarting": false}

``setup`` is None for a folder that is refused before its manifest could be read. ``can_set_up`` is false when set-up
cannot work (``extension_setup.can_set_up``: the folder or its code was refused, or it cannot run here); the card then
shows the note with no set-up step and no switches. ``name`` of an agent is the name the dashboard shows for it. ``agents`` are the agents that exist
whose role the manifest allows; ``on`` is the switch somebody made, or with none whether the role is in
``agents.on_after_setup``; ``in_effect`` is ``on`` while the extension is ``ready``. Nothing in an entry is a value the
owner typed, an image or a private path. ``offers`` are the downloads the owner can make himself now
(``ExtensionTools.offers``): ``install`` for an index entry that is not installed, ``update`` when the index has a newer
version that fits, ``remove`` for a downloaded one; none while a change waits for the restart. ``result`` is the sentence
of the last change of this extension in this process: that Qorqbot restarts to apply it, then, after the restart, what
happened. ``restarting`` is true while a change of this extension waits for the restart.

The card sends one action to ``POST /api/root/connections/<id>`` (``parse_action`` checks it) and is answered with the
entry as it is then:

    {"action": "start"}
    {"action": "accept", "values": {"token": "..."}}
    {"action": "sign_in"}                            only with ``setup.sign_in``; answered with the entry and ``open_url``
    {"action": "sign_in_finish", "values": {"code": "..."}}
    {"action": "cancel"}
    {"action": "disconnect"}
    {"action": "refresh"}                            only for set-up kind ``pairing``; answered with the entry as it is then,
                                                    and for a pairing that links, with ``"link"`` in its ``setup``
    {"action": "switch", "agent_id": "...", "on": true}
    {"action": "install", "version": "1.0.0"}       the version the card showed; "update" the same
    {"action": "remove", "delete_data": false}

The owner's click on install, update or remove is his approval: no Signoff is made, and the change is staged at once.

A card of set-up kind ``sign-in`` or ``pairing`` whose manifest names a set-up guide has ``"guide_intro"`` in its ``setup``: the
first paragraph of that guide, as one line of text, which the card shows in place of a sentence that the step is not here yet.

A card whose manifest has ``setup.sign_in`` (set-up kind ``key`` only) has ``"sign_in": true`` in its ``setup``, and the
owner may sign in to the outside service instead of typing a key. ``sign_in`` answers the entry as it is then with one
more member, ``open_url``, the address the owner's browser opens; it is in that answer only and is stored nowhere. The
service sends the browser back to the dashboard with a one-time ``code``, which ``sign_in_finish`` hands over. The return
address is the dashboard's own origin and a slash: ``act`` is given the origin the request came to and builds it itself.

A card of set-up kind ``pairing`` shows the code image from ``GET /api/root/connections/<id>/image`` and posts ``refresh``
every few seconds while its status is ``setting_up``: the scan or the end of the code happens outside any request, so
``refresh`` asks the extension's set-up handler for its status now and stores it as any action's outcome is stored.

A card of set-up kind ``pairing`` whose manifest lists ``setup.fields`` (such as a bot token, given before any code can be
shown) has them in its ``setup`` too: while its status is ``not_set_up`` the card posts them with ``accept``, exactly as a
key's values are posted, and shows the code from then on. They are never part of the ``note``.

A pairing that links instead of showing a code has ``"link"`` in its ``setup``, in the answer to ``refresh`` only: the
address the owner opens on the device that has the outside service, where pressing Start finishes the set-up (Telegram
does this). It is served to the owner's card and stored nowhere, never in the status row, its note, a log line or a tool
result, and the card reads it again with every ``refresh``.

``GET /api/root/connections/<id>`` answers the entry; ``GET /api/root/connections/<id>/image`` the pairing image.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import dropwhile

from qorqut_operations.contracts import DomainError

from qorqut.agents.roles import profile_role
from qorqut.extension_setup import can_set_up
from qorqut.extensions import SetupStart
from qorqut.native_chat.store import profile_label

KIND = "contract"
ACTIONS = ("start", "accept", "sign_in", "sign_in_finish", "cancel", "disconnect", "refresh", "switch", "install",
           "update", "remove")
NO_ORIGIN = "Sign-in needs the dashboard's own address."
INTRO_KINDS = ("sign-in", "pairing")
_AGENTS = "SELECT agent_id, name, profile_json FROM agent_profiles WHERE status='active' ORDER BY name, agent_id"
_MEMBERS = {"accept": ("values",), "sign_in_finish": ("values",), "switch": ("agent_id", "on"),
            "install": ("version",), "update": ("version",), "remove": ("delete_data",)}


def agents(connection):
    return [{"agent_id": row["agent_id"], "name": profile_label(row), "role": profile_role(row)}
            for row in connection.execute(_AGENTS)]


def guide_intro(registry, entry):
    """First paragraph of the set-up guide, for kinds whose card has no form."""
    manifest = entry.manifest
    if manifest is None or manifest.setup_kind not in INTRO_KINDS or not manifest.setup_guide:
        return None
    try:
        data = registry.plugin_file(entry.id, manifest.setup_guide)
        text = data.decode("utf-8") if data else ""
    except Exception:
        return None
    for block in text.strip().split("\n\n"):
        lines = dropwhile(lambda line: line.lstrip().startswith("#"), block.split("\n"))
        if intro := " ".join(" ".join(lines).split()):
            return intro
    return None


def item(entry, existing, downloads=None, intro=None):
    manifest = entry.manifest
    setup, rows = None, []
    if manifest is not None:
        setup = {"kind": manifest.setup_kind,
                 "fields": [{"id": field.id, "label": field.label, "secret": field.secret}
                            for field in manifest.setup_fields]}
        if manifest.setup_sign_in:
            setup["sign_in"] = True
        if intro:
            setup["guide_intro"] = intro
        for agent in existing:
            if agent["role"] in manifest.agents_allowed:
                on = agent["agent_id"] in entry.agents
                rows.append({**agent, "on": on, "in_effect": on and entry.status == "ready"})
    return {"id": entry.id, "kind": KIND, "name": entry.name or entry.id,
            "summary": entry.summary or "", "version": entry.version, "delivery": entry.delivery,
            "status": entry.status, "note": entry.note, "can_set_up": can_set_up(entry), "setup": setup, "agents": rows,
            **(downloads or {"offers": [], "result": None, "failed": False, "restarting": False})}


def downloads(runtime, ext_id, connection, index=None):
    tools = getattr(runtime, "extension_tools", None)
    if tools is None:
        return None
    from qorqut.bootstrap.extension_change import pending
    from qorqut.domains.extension_tools import RESTARTING
    waiting = pending(tools.paths)
    return {"offers": tools.offers(ext_id, connection, index), "result": tools.results.get(ext_id),
            "failed": tools.failures.get(ext_id, False),
            # Not when the restart could not be asked for: the result then says it applies at the next start.
            "restarting": waiting is not None and waiting["id"] == ext_id
                          and tools.results.get(ext_id, RESTARTING) == RESTARTING}


def items(registry, connection, *, runtime=None):
    existing = agents(connection)
    tools = getattr(runtime, "extension_tools", None)
    index = tools.index() if tools is not None else None
    return [item(entry, existing, downloads(runtime, entry.id, connection, index), guide_intro(registry, entry))
            for entry in registry.list(connection=connection)]


def parse_action(body):
    """Refusals never quote what was sent."""
    def require(condition, message):
        if not condition:
            raise DomainError("validation_error", message)

    require(isinstance(body, Mapping) and body.get("action") in ACTIONS,
            "The action is one of " + ", ".join(ACTIONS) + ".")
    action = body["action"]
    members = _MEMBERS.get(action, ())
    allowed = {"action", *members}
    require(set(body) == allowed, f"The action {action} takes only: " + ", ".join(sorted(allowed)) + ".")
    given = {key: body[key] for key in members}
    values = given.get("values")
    if action == "accept":
        require(isinstance(values, Mapping)
                and all(isinstance(key, str) and isinstance(value, str) for key, value in values.items()),
                "The values are text, each under the id of its field.")
        given["values"] = dict(values)
    elif action == "sign_in_finish":
        require(isinstance(values, Mapping) and set(values) == {"code"} and isinstance(values["code"], str),
                "A sign-in finish gives the code, as text, under the value code.")
        given = {"code": values["code"]}
    elif action == "switch":
        require(isinstance(given["agent_id"], str) and given["agent_id"] and type(given["on"]) is bool,
                "A switch names the agent and is true or false.")
    elif action in ("install", "update"):
        require(isinstance(given["version"], str) and given["version"],
                "An install or update names the version the card showed.")
    elif action == "remove":
        require(type(given["delete_data"]) is bool,
                "A removal says whether to delete its private data, true or false.")
    return {"action": action, **given}


def _entry(registry, ext_id, connection):
    try:
        return registry.get(ext_id, connection=connection)
    except DomainError:
        offered = next((entry for entry in registry.offered if entry.id == ext_id), None)
        if offered is None:
            raise
        return offered


def current(runtime, ext_id):
    with runtime.database.read() as uow:
        entry = _entry(runtime.extension_registry, ext_id, uow.connection)
        return item(entry, agents(uow.connection), downloads(runtime, ext_id, uow.connection),
                    guide_intro(runtime.extension_registry, entry))


def act(runtime, context, ext_id, request, origin=None):
    """A refused switch answers its OperationResult; `origin` is the dashboard's, needed by a sign-in."""
    from qorqut_operations.contracts import InvocationOptions, new_id
    current(runtime, ext_id)
    action, link = request["action"], None
    if action in ("install", "update", "remove"):
        tools = getattr(runtime, "extension_tools", None)
        if tools is None:
            raise DomainError("operation_unavailable", "Extensions cannot be downloaded in this composition.")
        try:
            tools.owner_change(context, ext_id, action, version=request.get("version"),
                               delete_data=request.get("delete_data", False))
        except DomainError as problem:  # an ordinary answer: the card shows the sentence
            return {**current(runtime, ext_id), "result": problem.message, "failed": True}
    elif action == "switch":
        result = runtime.application.invoke(context, "extensions_switch", {
            "scope": "global", "extension": ext_id, "agent_id": request["agent_id"], "on": request["on"]},
            InvocationOptions(idempotency_key=new_id()))
        if result.status != "ok":
            return result
    else:
        setups = runtime.extension_setups
        if setups is None:
            raise DomainError("operation_unavailable", "Extensions cannot be set up in this composition.")
        if action in ("sign_in", "sign_in_finish"):
            if not origin:
                raise DomainError("operation_unavailable", NO_ORIGIN)
            if action == "sign_in":
                _, address = setups.sign_in_start(ext_id, origin + "/")
                return {**current(runtime, ext_id), "open_url": address}
            setups.sign_in_finish(ext_id, request["code"], origin + "/")
        elif action == "start":
            setups.start(ext_id, SetupStart("owner"))
        elif action == "accept":
            setups.accept(ext_id, request["values"], keep_ready=True)
        else:
            getattr(setups, action)(ext_id)
        if action == "refresh":
            link = setups.link(ext_id)
    entry = current(runtime, ext_id)
    if link:  # in this answer only, stored nowhere
        return {**entry, "setup": {**(entry.get("setup") or {}), "link": link}}
    return entry
