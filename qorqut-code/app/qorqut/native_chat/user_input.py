"""``request_user_input``: a read whose result in the agent's transcript is the one source Chat projects. A reference is identity only:
labels, states and addresses are resolved from current records whenever the owner's Chat is read."""

from __future__ import annotations

from dataclasses import replace
import re
from urllib.parse import urlsplit

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.items import UNAVAILABLE, authorize_item_read
from qorqut_operations.records import public_ids
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.storage.repositories import decode_row

from qorqut.errors import domain_error_from_agentic
from qorqut.management.identity import configured_ordubashy

from . import references as refs, store

NAME = "request_user_input"
MAX_TAB_LABEL = 200
MAX_SAID = 1000
# For the agent alone; Chat keeps only ``user_input`` of the result.
NEXT = ("The owner now sees this message and its cards in Chat. If nothing else is left to do, end your turn now without a "
        "closing reply. Write one only to say something this message does not; never repeat it or say where the card is.")
DECIDED = ("A card with shown false is already decided or closed, so the owner was not asked about it: go on with what it says, and "
           "correct your message if it still asks for that decision. ")
ASKS = {refs.TYPE_SIGNOFF, refs.TYPE_BROWSER, refs.TYPE_DELTA, refs.TYPE_TAB}  # what the owner can act on
DESCRIPTION = instruction_text("user-input-ordubashy-or-the-current-overseer-show-the")
SCHEMA = schema({
    "message": {"type": "string", "minLength": 1, "maxLength": refs.MAX_MESSAGE_CHARS},
    "references": {"type": "array", "maxItems": refs.MAX_REFERENCES, "items": schema({
        "type": {"enum": list(refs.TYPES)},
        "id": {"type": "string", "minLength": 1, "maxLength": 200},
        "project_id": {"type": ["string", "null"], "format": "uuid"}}, ("type", "id"))},
}, ("message",))


def _said(decision, form, spell) -> str:
    """The owner's answers; ``form`` is the Signoff's, ``spell(answer)`` its words."""
    questions, lines = {question["id"]: question for question in form.get("questions", ())}, []
    for answer in decision.get("answers") or [decision]:
        choices = questions.get(answer.get("question_id"), form).get("choices", ())
        labels = {choice["id"]: choice["label"] for choice in choices}
        chosen = ", ".join(labels.get(choice, choice) for choice in answer.get("selected_choices") or ())
        lines.append(": ".join(filter(None, (chosen, spell(answer)))))
    text = " | ".join(filter(None, lines))
    return text if len(text) <= MAX_SAID else text[:MAX_SAID] + "… (signoffs_get has it whole)"


def stored_key(uow, key):
    """The key of an archived reference with each public id replaced by the internal id it names: a result shows an agent
    public ids. An id that names nothing stays as it is and reads as unavailable. A browser or a tab is no record."""
    kind, identity, project = key
    if kind in (refs.TYPE_BROWSER, refs.TYPE_TAB):
        return key

    def stored(value):
        found = public_ids.resolve(uow.connection, value) if public_ids.is_public(value) else None
        return value if found is None or found[0] == "receipt" else found[1]
    return kind, stored(identity), stored(project)


class UserInput:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application

    def register(self):
        kinds = {**KINDS, "signoff": reference_kind(self.app.signoffs)}
        self.runtime.registry.register(OperationDescriptor(
            NAME, SCHEMA, description=DESCRIPTION, read=self.read, effect_kind="read", supports_signoff=False,
            # A record that is in no project the caller reaches keeps no project_id and reads as Global.
            complete_references=References(Ref(("references", "*"), absent="keep"), kinds=kinds),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", exposure=frozenset({"mcp"}),
            resolve_namespace=lambda ctx, args: "global"))
        self.runtime.user_input = self
        return self

    # ----- the tool

    def caller(self, ctx, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        if ctx.principal_kind != "agent":
            raise DomainError("forbidden", "request_user_input is limited to the configured Ordubashy agent")
        if ctx.principal_id == configured_ordubashy(uow):
            return ctx
        from qorqut.overseer.authority import current_overseer
        ctx, _ = current_overseer(self.runtime, ctx, uow, capability="manage_agentic_layer")
        session = store.live_session(uow.connection, ctx.principal_id)
        if session is None or not (session["provider"] and session["conversation_id"]):
            raise DomainError("forbidden", "The current Overseer conversation is unavailable")
        return ctx

    def read(self, ctx, args, options, uow):
        ctx = self.caller(ctx, uow)
        try:
            shown = refs.normalize(args["message"], args.get("references"))
        except refs.InputError as error:
            raise DomainError("validation_error", str(error)) from None
        listed, tabs, cards = {}, [], []
        for position, reference in enumerate(shown["references"], 1):
            kind, identity = reference["type"], reference["id"]
            try:
                facts = self.resolve(ctx, reference, uow, tabs=listed)
                if kind == refs.TYPE_SIGNOFF:
                    cards.append(self.card(identity, uow))
            except DomainError as error:
                if error.code not in UNAVAILABLE:
                    raise
                raise DomainError("not_found", f"Reference {position} ({kind}) is not available; read it first and "
                                  "use its exact id") from None
            if kind == refs.TYPE_TAB:
                tabs.append({"id": identity, "title": facts["title"], "url": facts["url"]})
        closed = {card["id"] for card in cards if not card["shown"]}
        if closed:
            shown["references"] = [reference for reference in shown["references"]
                                   if not (reference["type"] == refs.TYPE_SIGNOFF and reference["id"] in closed)]
            if ASKS.isdisjoint(reference["type"] for reference in shown["references"]):
                raise DomainError("invalid_transition", "Nothing is left to ask, so nothing was shown to the owner: every Signoff named "
                                  "here is already decided or closed, as details.cards says. Go on with that.",
                                  details={"cards": cards})
        extra = {name: found for name, found in (("tabs", tabs), ("cards", cards)) if found}
        return {"user_input": shown, **extra, "next": DECIDED + NEXT if closed else NEXT}

    def card(self, identity, uow):
        """How a Signoff the caller has just read stands now."""
        row = uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (identity,)).fetchone()
        signoff = self.app.signoffs._dto(decode_row(row), uow, detail=False)
        card, decision = {"id": identity, "title": signoff["title"], "shown": signoff["actionable"]}, signoff["decision"]
        if signoff["superseded_by_id"]:
            card.update(state="replaced", replaced_by=signoff["superseded_by_id"])
        elif not decision:
            card["state"] = signoff["state"]
        else:
            card.update(state=signoff["decision_state"], decided_at=decision.get("at"), execution_state=signoff["execution_state"])
            said = _said(decision, signoff["input"] or {}, lambda answer: self.app.signoffs.decision_text(answer, uow))
            if said:
                card["owner_said"] = said
        return card

    # ----- resolution; a record the caller may not read is one of the ``UNAVAILABLE`` errors

    def resolve(self, ctx, reference, uow, *, tabs=None):
        """The facts a card shows. ``tabs``: see ``tab``."""
        kind, identity, project = refs.key(reference)
        if kind == refs.TYPE_TAB:
            return self.tab(ctx, identity, uow, tabs)
        if kind == refs.TYPE_BROWSER:
            return self.runtime.browser_access.targets.resolve(identity, project)
        if kind == refs.TYPE_DELTA:
            return self._delta(ctx, identity)
        found = self.runtime.focus.resolve(ctx, {"type": kind, "id": identity, "project_id": project}, uow)
        return {name: found[name] for name in ("label", "project_slug", *(("state",) if kind == refs.TYPE_TASK else ()))}

    def _delta(self, ctx, identity):
        """Readable only with every source of its proposals."""
        from qorqut_agentic.errors import AgenticError
        from qorqut.overseer.access import EvidenceAccess, OwnerEvidenceAccess
        access = (OwnerEvidenceAccess if ctx.principal_kind == "human" else EvidenceAccess)(self.runtime, ctx)
        try:
            overseer = self.runtime.agentic_layer.overseer
            revision = overseer.deltas.get(identity)["revision"]
            for proposal in revision["proposal_ids"]:
                for source in overseer.proposals.get(proposal)["sources"]:
                    access.authorize_source(source["ref"])
        except AgenticError as error:
            raise domain_error_from_agentic(error) from error
        return {"label": revision["summary"], "project_slug": None}

    def agent(self, ctx, identity, uow):
        authorize_item_read(self.app, ctx, "agents_get", uow)
        row = uow.connection.execute("SELECT * FROM agent_profiles WHERE agent_id=?", (identity,)).fetchone()
        self.runtime.agents._access(ctx, row)
        found = store.agent_identity(uow.connection, identity)
        if found is None:
            raise DomainError("not_found", "Agent profile does not exist")
        return found

    def tab(self, ctx, identity, uow, listed=None):
        """``title`` and ``url`` are the page's own, untrusted text. ``listed`` keeps each agent's open tabs for one call, so that its
        browser is asked once."""
        agent_id, tab_id = refs.tab_parts(identity)
        agent, listed = self.agent(ctx, agent_id, uow), {} if listed is None else listed
        if agent_id not in listed:
            listed[agent_id] = self._open_tabs(agent_id)
        page = (listed[agent_id] or {}).get(tab_id)
        if page is None:
            raise DomainError("not_found", "Tab is not open")
        return {"agent": agent, "title": page["title"], "url": page["url"]}

    def _open_tabs(self, agent_id):
        """By tab id; None for a browser that cannot be listed, whatever the reason."""
        from qorqut.browser import live
        try:
            return {tab["id"]: tab for tab in live.tabs(live.port(self.runtime, agent_id))}
        except Exception:
            return None

    @staticmethod
    def tab_label(title, url):
        """The title on one line, else the address's host: nothing else of the address is shown."""
        label = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", title or "").split())
        try:
            label = label or urlsplit(url or "").hostname
        except ValueError:
            pass
        return (label or "Tab")[:MAX_TAB_LABEL]

    def owner_references(self, principal_id, found, uow):
        """By ``(type, id, project_id)`` as archived, with the owner's own reach, named by their internal ids. What is missing or
        not readable is left out."""
        ctx = self.app.policy.context_for(principal_id, project_id=None, review_project_id=None, uow=uow)
        views, listed = {}, {}
        for key in dict.fromkeys(found):
            if key[0] in refs.RETIRED_TYPES:
                continue
            kind, identity, project = stored_key(uow, key)
            try:
                facts = self.resolve(ctx, {"type": kind, "id": identity, "project_id": project}, uow, tabs=listed)
            except DomainError as error:
                if error.code in UNAVAILABLE or error.code == "invalid_configuration":
                    continue
                raise
            view = views[key] = {"type": kind, "id": identity, "project_id": project, "available": True}
            if kind == refs.TYPE_TAB:
                agent_id, tab_id = refs.tab_parts(identity)
                view.update(project_id=None, label=self.tab_label(facts["title"], facts["url"]), agent_id=agent_id, tab_id=tab_id,
                            agent_label=facts["agent"]["display_name"])
            else:
                shown = {refs.TYPE_BROWSER: ("viewer_url",), refs.TYPE_TASK: ("project_slug", "state")}.get(kind, ("project_slug",))
                view.update({name: facts[name] for name in ("label", *shown)})
                if kind == refs.TYPE_BROWSER:
                    view.update({size: facts[size] for size in ("width", "height") if size in facts})
        return views
