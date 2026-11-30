"""The email engine built into every installation, and the note that tells Ordubashy about new mail.

``supervisor.MailEngine`` (service ``mail_engine``) runs ``python -m engine_email`` as a child on a loopback port and hands it
the mail accounts of the selected extensions; ``client.Engine`` is how the rest of Qorqbot talks to it; ``arrivals.Arrivals``
(service ``mail_arrivals``) turns the engine's new-mail records into one inbox event for the configured Ordubashy.

Nothing is imported here: ``compose`` builds both services for a runtime and is the only entry the service assembly uses.
"""

from __future__ import annotations


def compose(runtime):
    """Attach the two services to ``runtime`` (``runtime.mail_engine``, ``runtime.mail_arrivals``). Neither starts here."""
    from .arrivals import Arrivals
    from .client import Engine
    from .supervisor import MailEngine
    runtime.mail_engine = MailEngine(runtime.paths, runtime.selection)
    runtime.mail_arrivals = Arrivals(runtime, engine=Engine(runtime.paths))
    return runtime
