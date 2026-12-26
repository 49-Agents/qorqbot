"""``ordubashy_send`` and ``ordubashy_control``: the owner's own Chat with Ordubashy.

Both make the call the dashboard's Chat makes, as the owner. A message is typed exactly as given: only its idempotency
key, which no agent reads, says On-call sent it.
"""

from qorqut_operations.contracts import DomainError
from qorqut.management.identity import private_participants

from .actions import action_log, ids_in, new_key
from .ports import Tool

CONTROLS = ("interrupt", "compact", "clear", "close")


class Ordubashy:
    def __init__(self, parts, gate):
        self.parts, self.gate = parts, gate
        self.log = action_log(parts)

    def participants(self) -> tuple[str, str]:
        with self.parts.database.read() as uow:
            owner, agent = private_participants(uow)
        if owner is None or agent is None:
            raise DomainError("management_unavailable", "Ordubashy is not set up")
        return owner, agent

    def owner_change(self, call):
        # Counted like a change from the dashboard: stopping Chat waits for it.
        return self.parts.native_chat.session_work.during("owner-request", call)

    def view(self, owner, agent) -> tuple[dict, str | None]:
        """Ordubashy's session as the owner's Chat shows it now, and the binding id a message or control names."""
        view = self.parts.native_chat.state(owner, agent, limit=1)["session"]
        return view, (view.get("binding") or {}).get("binding_id")

    def send(self, session, arguments):
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            raise DomainError("validation_error", "text is the message to send")
        owner, agent = self.participants()
        chat = self.parts.native_chat
        key = new_key(session)

        def call():
            return chat.send(owner, agent, text, key, self.view(owner, agent)[1])

        with self.gate.acting(session.id) as live:
            with self.log.act(live, "ordubashy_send", {"agent_id": agent}, key,
                              self.gate.last_owner_message(live.id)) as act:
                sent = self.owner_change(call)["input"]
                act.ids = {"input_id": sent["id"]}
        return {"sent": True, "state": sent["state"]}

    def control(self, session, arguments):
        action, note = arguments.get("action"), arguments.get("note")
        if action not in CONTROLS:
            raise DomainError("validation_error", "action is interrupt, compact, clear or close")
        if note is not None and action != "compact":
            raise DomainError("validation_error", "Only compact takes a note")
        owner, agent = self.participants()
        chat = self.parts.native_chat
        key = new_key(session)

        def call():
            view, binding = self.view(owner, agent)
            if action == "interrupt":
                if binding is None:
                    raise DomainError("not_found", "Ordubashy has no open session to interrupt")
                return chat.interrupt(owner, agent, binding)
            if action == "compact":
                # Like the dashboard: nothing is pinned while a compaction already waits.
                return chat.session_commands.compact(owner, agent, None if view.get("compaction") else binding, note)
            if action == "clear":
                return chat.session_commands.clear(owner, agent, key, binding)
            return chat.close(owner, agent, binding)

        with self.gate.acting(session.id) as live:
            with self.log.act(live, "ordubashy_control", {"agent_id": agent, "action": action}, key,
                              self.gate.last_owner_message(live.id)) as act:
                result = self.owner_change(call)
                act.ids = ids_in(result)
        return {"action": action, **result}


def tools(parts, gate) -> list:
    ordubashy = Ordubashy(parts, gate)
    return [
        Tool("ordubashy_send",
             "Send Ordubashy a chat message as the owner. It arrives exactly as written, so write it as the owner would.",
             {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
             ordubashy.send),
        Tool("ordubashy_control",
             "Control Ordubashy's chat session: interrupt the running turn, compact, clear the conversation, or close the "
             "session.",
             {"type": "object", "required": ["action"], "properties": {
                 "action": {"type": "string", "enum": list(CONTROLS)},
                 "note": {"type": "string", "description": "compact only: what the fresh conversation should keep in mind"}}},
             ordubashy.control)]
