from __future__ import annotations

from qorqut.extensions import SetupStatus
from qorqut_operations.contracts import DomainError
from qorqut_whatsapp.setup import RuntimeHost as WhatsAppHost

from . import ID, SEND, sender, store

NO_ORDUBASHY = "iMessage is turned on for the owner's Ordubashy, and there is none yet."


class RuntimeHost(WhatsAppHost):
    operation, prefix, label = SEND, ID, "iMessage"


class Setup:
    def __init__(self, operations, host, *, check=sender.check):
        self.operations, self.host, self.check = operations, host, check

    def status(self) -> SetupStatus:
        try:
            if self.operations.settings() is None:
                return SetupStatus("not_set_up")
            self.operations.messages().check()
        except DomainError as problem:
            return SetupStatus("needs_attention", problem.message)
        return SetupStatus("ready")

    def start(self, request) -> SetupStatus:
        try:
            agent_id = self.host.coordinator()
            if not agent_id:
                raise DomainError("operation_unavailable", NO_ORDUBASHY)
            self.operations.messages().check()
            self.check()
            self.host.register_worker()
            self.host.grant(agent_id)  # a deny the owner set stays
            store.save(self.operations.root, agent_id)
        except DomainError as problem:
            return SetupStatus("needs_attention", problem.message)
        return SetupStatus("ready")

    def accept(self, values) -> SetupStatus:
        return self.status()

    def image(self):
        return None

    def cancel(self) -> SetupStatus:
        return self.disconnect()

    def disconnect(self) -> SetupStatus:
        store.forget(self.operations.root)
        return SetupStatus("not_set_up")
