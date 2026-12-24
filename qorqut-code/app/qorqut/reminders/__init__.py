"""Shared host reminders: the payload/authority/delivery service (``service``), its storage (``schema``), the engine-side claim of
a due slot (``firing``), the Routines-calendar time helpers (``timing``) and the daily browser-cleanup enrollment
(``defaults``). WHEN a reminder fires is a ``message`` schedule in the schedules engine. Delivery to the inbox or Telegram is
the adapter in ``delivery``."""
