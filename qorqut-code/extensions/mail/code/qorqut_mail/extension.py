"""The ``mail`` extension: ``qorqut_mail.extension:create``.

``mail`` is the email engine every Qorqbot installation has, as a built-in extension under the extension contract
(``docs/EXTENSION-CONTRACT.md``). It runs whenever it is installed and loaded (its manifest says ``runs: always``): it has no
set-up, declares no tool and is on for no agent. Its two services are the ones the service always had, under the same names
(so the stored arrival cursors and the stored new-mail events keep their keys), and the host package ``qorqut.mail_engine``
stays where it is, because the Google extension imports its client:

* ``mail_engine`` runs the engine (``python -m engine_email``) as a child on a loopback port, hands it the mail accounts of the
  extensions that list them (``Extension.mail_accounts``) and starts it again when it ends;
* ``mail_arrivals`` asks the engine, and any other source of the selection, for new mail and writes one inbox note for the
  configured Ordubashy at most every ten minutes.

Besides the two services the extension gives Qorqbot the inbox source of that note, ``mail_arrivals``, so the events already
stored stay readable. The engine's files are in this extension's private folder, ``private/extensions/mail/``.

The factory and ``install`` read nothing, start nothing and contact nobody. The two services are built when Qorqbot asks for
them, and Qorqbot starts them only while this extension is loaded and ready.
"""

from __future__ import annotations

from qorqut.extensions import Extension, ServiceDeclaration
from qorqut_operations.contracts import DomainError

ID = "mail"
ENGINE, ARRIVALS = "mail_engine", "mail_arrivals"


class Mail(Extension):
    id = ID

    def __init__(self):
        self.runtime = None
        # The two services of the host package, built by ``services()`` on first use; a test puts stand-ins here first.
        self._engine = self._arrivals = None

    def sources(self):
        """The inbox source of the new-mail note: only the configured Ordubashy sees its events."""
        from qorqut.mail_engine.arrivals import source_handler
        return (source_handler(),)

    def install(self, runtime):
        self.runtime = runtime

    def services(self):
        """The engine's supervisor and the note writer, in the places the service's order always gave them: both start after
        the broadcast dispatcher and before the sandbox, the writer stops first, and both stop before the activity service."""
        if self.runtime is None:
            return ()
        if self._engine is None:
            from qorqut.mail_engine.supervisor import MailEngine
            self._engine = MailEngine(self.runtime.paths, self.runtime.selection)
        if self._arrivals is None:
            from qorqut.mail_engine.arrivals import Arrivals
            from qorqut.mail_engine.client import Engine
            self._arrivals = Arrivals(self.runtime, engine=Engine(self.runtime.paths))
        return (ServiceDeclaration(ENGINE, self._engine, start_before="sandbox", stop_before="activity",
                                   running=lambda service: service.running(), timeout=15),
                ServiceDeclaration(ARRIVALS, self._arrivals, start_before="sandbox", stop_before=ENGINE,
                                   running=lambda service: service.running()))


def create(config=None):
    """The declaration. The extension takes no configuration: a configuration entry is refused rather than ignored."""
    if config:
        raise DomainError("invalid_installation", "The email engine extension takes no configuration")
    return Mail()
