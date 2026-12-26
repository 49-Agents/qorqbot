from qorqut_operations.contracts import DomainError
from . import store
from .api import TelegramApiError
from .normalize import normalize_update

# Telegram keeps updates for about a day; a longer gap may have lost some.
OUTAGE_SECONDS = 20 * 3600


def poll_once(bridge):
    """Returns the seconds to wait before the next pass."""
    try:
        return _poll(bridge)
    except DomainError as exc:
        if exc.code not in store.FAIL_CLOSED:
            raise
        bridge.fail_closed(exc)
        return 5.0


def _poll(bridge):
    try:
        bot_id = bridge.current_config().bot_id
    except DomainError as exc:
        if exc.code in store.FAIL_CLOSED:
            raise
        return 1.0
    api = bridge.api
    try:
        bridge.inbound.process_pending()
        with bridge.read() as uow:
            state = store.get_state(uow)
        raw = api.get_updates(state["poll_offset"], bridge.poll_timeout)
    except TelegramApiError as exc:
        return _failure(bridge, exc)
    except DomainError as exc:
        if exc.code in store.HELD:
            return 5.0
        raise
    bridge.recover_component("poller")
    bridge.token_answer(refused=False)
    items = filter(None, map(normalize_update, raw if isinstance(raw, list) else ()))
    items = bridge.inbound.prepare(sorted(items, key=lambda item: item["update_id"]))
    items = bridge.inbound_media.fetch(items)
    if items is None:
        # Stopping: nothing is stored, so the offset stays and Telegram sends the batch again.
        return 1.0
    now, last = bridge.now(), state["last_poll_at"]
    with bridge.write("poll.store") as uow:
        store.store_batch(uow, bot_id, items, now=now, polled_at=now)
        if last and store.plus(last, OUTAGE_SECONDS) < now:
            store.touch_state(uow, outage_json={"from": last, "to": now, "possible_message_loss": True})
    bridge.inbound.process_pending()
    return 0.0


def _failure(bridge, exc):
    if exc.kind == "rate_limited":
        bridge.degrade("poller", "api_rate_limited")
        return max(1.0, exc.retry_after or 1.0)
    if exc.kind != "refused":
        bridge.degrade("poller", "api_" + exc.kind)
        return 2.0 + bridge.rng.random() * 3.0
    code = "poller_conflict" if exc.error_code == 409 else f"refused_{exc.error_code}"
    bridge.degrade("poller", code)
    if exc.error_code == 401:
        bridge.token_answer(refused=True)
    try:
        with bridge.write("poll.error") as uow:
            store.touch_state(uow, last_error_json={"code": code, "at": bridge.now()})
    except DomainError:
        pass
    return 30.0
