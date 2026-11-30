"""Run one engine service process; Trusted clients call its authenticated API."""

import ipaddress
import os

import uvicorn

from . import instance_lock
from .fastmail import Fastmail
from .http import create_app
from .models import Settings
from .service import EmailService
from .store import Store


def main():
    host = os.environ.get("EMAIL_HOST", "127.0.0.1")
    ip = ipaddress.ip_address(host)
    if not ip.is_loopback and ip not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Bind the engine only to loopback or Tailscale")
    settings = Settings.from_env()
    store = Store(settings.database)
    lock = instance_lock.acquire(str(settings.database) + ".lock")
    try:
        # Fastmail is optional: without its credential the engine runs idle (and serves any Gmail account Qorqbot hands over).
        service = EmailService(settings, store, Fastmail(settings)) if settings.fastmail_configured else None
        app = create_app(service) if service is not None else create_app(None, settings=settings, store=store)
        uvicorn.run(app, host=host, port=int(os.environ.get("EMAIL_PORT", "8835")),
            access_log=False, proxy_headers=False)
    finally:
        instance_lock.release(lock)


if __name__ == "__main__":
    main()
