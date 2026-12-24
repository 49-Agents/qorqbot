"""The email engine built into every installation, and the note that tells Ordubashy about new mail.

``supervisor.MailEngine`` (service ``mail_engine``) runs ``python -m engine_email`` as a child on a loopback port and hands it
the mail accounts of the selected extensions; ``client.Engine`` is how the rest of Qorqbot talks to it; ``arrivals.Arrivals``
(service ``mail_arrivals``) turns the engine's new-mail records into one inbox event for the configured Ordubashy.

Both services belong to the built-in extension ``mail`` (``qorqut-code/extensions/mail``), which declares them and so has them
start with the service and stop with it. Nothing is imported here: this package is the host code that extension wraps, and the
Google extension imports its client.
"""
