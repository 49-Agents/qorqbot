from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import UUID

from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.private_files import read_private_file
from qorqut_operations.contracts import DomainError, canonical_hash
from .store import iso

# Not read here: it names the file that an installation from before the private extension folder is carried over from.
CONFIG_ENV = "QORQUT_TELEGRAM_CONFIG_FILE"
VERSION = 1
CHAT_NAMES = ("ordubashy", "signoffs", "urgent")
AGENT_CHATS = {"ordubashy": ORDUBASHY_ROLE}  # chat name -> the exact Global role its agent must hold
CHAT_TYPES = ("private", "group", "supergroup", "channel")
CHANNEL_CHATS = ("urgent",)
TOKEN = re.compile(r"^([0-9]{5,15}):[A-Za-z0-9_-]{30,80}$")


class Secret:
    __slots__ = ("_value",)

    def __init__(self, value):
        self._value = value

    def reveal(self):
        return self._value

    def __repr__(self):
        return "<redacted>"

    def __format__(self, spec):
        return repr(self)

    def __reduce__(self):
        raise TypeError("A secret is never serialized")


@dataclass(frozen=True)
class ChatBinding:
    name: str
    chat_id: int
    chat_type: str
    agent_id: str | None = None
    message_thread_id: int | None = None  # a forum topic, or None for the whole chat

    @property
    def destination(self):
        return self.chat_id, self.message_thread_id


@dataclass(frozen=True)
class ProducerBinding:
    producer_id: str
    secret_sha256: str
    peer_uid: int | None = None
    enabled: bool = True


@dataclass(frozen=True)
class GatewayConfig:
    enabled: bool = False
    socket_path: Path | None = None
    producers: tuple[ProducerBinding, ...] = ()


@dataclass(frozen=True)
class TelegramConfig:
    enabled: bool = False
    source: Path | None = field(default=None, compare=False)
    bot_token_file: Path | None = None
    owner_telegram_user_id: int | None = None
    bot_id: int | None = None
    installation_id: str | None = None
    owner_principal_id: str | None = None
    dashboard_origin: str | None = None
    activation_at: str | None = None
    chats: tuple[ChatBinding, ...] = ()
    gateway: GatewayConfig = GatewayConfig()

    def chat(self, name):
        found = next((chat for chat in self.chats if chat.name == name), None)
        if found is None:
            raise DomainError("operation_unavailable", "Telegram chat is not configured")
        return found

    def destination(self, chat_id, message_thread_id=None, name=None):
        """One private chat may carry all three names, so a stored row passes its own ``name``."""
        return next((chat for chat in self.chats if chat.destination == (chat_id, message_thread_id) and name in (None, chat.name)), None)

    def chats_in(self, chat_id):
        return tuple(chat for chat in self.chats if chat.chat_id == chat_id)

    @property
    def shared_chat(self):
        """The owner's own private chat when it carries all three names, else None."""
        return self.owner_telegram_user_id if _all_on_owner_chat(self.chats, self.owner_telegram_user_id) else None

    def is_shared(self, chat):
        return self.shared_chat == chat.chat_id

    def group_ids(self):
        return tuple(dict.fromkeys(chat.chat_id for chat in self.chats))

    def agent_chat(self, agent_id):
        return next((chat for chat in self.chats if agent_id is not None and chat.agent_id == agent_id), None)

    def producer(self, producer_id):
        return next((item for item in self.gateway.producers if item.enabled and item.producer_id == producer_id), None)

    def binding_fingerprint(self):
        # Stored in live rows. The topic is appended only when set, which keeps the digests from before topics existed.
        chats = [[chat.name, chat.chat_id, chat.chat_type, chat.agent_id,
                  *([] if chat.message_thread_id is None else [chat.message_thread_id])] for chat in self.chats]
        return canonical_hash({"bot_id": self.bot_id, "owner": self.owner_telegram_user_id, "chats": chats,
                               "installation": self.installation_id, "owner_principal": self.owner_principal_id})

    def redacted(self):
        return {
            "enabled": self.enabled, "version": VERSION, "activation_at": self.activation_at,
            "configured_chats": [chat.name for chat in self.chats],
            "forum_topics": sum(chat.message_thread_id is not None for chat in self.chats),
            "program_gateway": {"enabled": self.gateway.enabled, "producers": len(self.gateway.producers)},
            "binding_fingerprint": self.binding_fingerprint() if self.chats else None}


def _bad(message, **details):
    return DomainError("invalid_configuration", message, details=details or None)


def _all_on_owner_chat(chats, owner):
    return (owner is not None and sorted(chat.name for chat in chats) == sorted(CHAT_NAMES)
            and all(chat.chat_type == "private" and chat.destination == (owner, None) for chat in chats))


def _is_uuid(value):
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def _uuid(value, name):
    if not _is_uuid(value):
        raise _bad(f"{name} must be a canonical lowercase UUID")
    return value


def _positive(value, name):
    if type(value) is not int or value <= 0:
        raise _bad(f"{name} must be an exact positive integer")
    return value


def _file(value, name):
    if value is None:
        return None
    if type(value) is not str or not os.path.isabs(value):
        raise _bad(f"{name} must be an absolute path")
    return Path(value)


def timestamp_utc(value, name="activation_at"):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if type(value) is str else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise _bad(f"{name} must be an RFC 3339 timestamp with a UTC offset")
    if parsed.tzinfo is None:
        raise _bad(f"{name} must carry a UTC offset")
    return iso(parsed)


def _origin(value, name):
    if type(value) is not str:
        raise _bad(f"{name} must be an HTTP(S) origin")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.path not in ("", "/") or parts.query
            or parts.fragment or (parts.username, parts.password) != (None, None)):
        raise _bad(f"{name} must be a credential-free HTTP(S) origin without a path")
    try:
        port = f":{parts.port}" if parts.port else ""
    except ValueError as exc:
        raise _bad(f"{name} has an invalid port") from exc
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}{port}"


# In the order of the TelegramConfig fields from bot_token_file to activation_at.
FIELDS = {"bot_token_file": _file, "owner_telegram_user_id": _positive, "expected_bot_id": _positive,
          "expected_installation_id": _uuid, "expected_owner_principal_id": _uuid, "dashboard_origin": _origin,
          "activation_at": timestamp_utc}


def _chat(name, value):
    if not isinstance(value, dict) or not {"chat_id", "type"} <= set(value) <= {"chat_id", "type", "agent_id", "message_thread_id"}:
        raise _bad("A chat binding needs exactly chat_id, type, (for agent chats) agent_id and (for a forum topic) message_thread_id", chat=name)
    chat_id, chat_type, agent_id = value["chat_id"], value["type"], value.get("agent_id")
    if type(chat_id) is not int or chat_id == 0:
        raise _bad("chat_id must be an exact non-zero integer")
    if chat_type not in CHAT_TYPES:
        raise _bad("A chat type must be private, group, supergroup or (for urgent) channel", chat=name)
    if chat_type == "channel" and name not in CHANNEL_CHATS:
        raise _bad("Only the urgent chat may be a channel", chat=name)
    if name in AGENT_CHATS and not _is_uuid(agent_id):
        raise _bad("An agent chat requires a canonical lowercase agent UUID", chat=name)
    if name not in AGENT_CHATS and agent_id is not None:
        raise _bad("Only the Ordubashy chat binds an agent", chat=name)
    if (chat_type == "private") != (chat_id > 0):
        raise _bad("Chat ID sign does not match the chat type", chat=name)
    thread_id = value.get("message_thread_id")
    if "message_thread_id" in value:
        if type(thread_id) is not int or thread_id <= 1:
            raise _bad("message_thread_id must be an exact integer forum topic ID greater than 1 (General is unsupported)", chat=name)
        if chat_type != "supergroup":
            raise _bad("Only a supergroup may name a forum topic", chat=name)
    return ChatBinding(name, chat_id, chat_type, agent_id, thread_id)


def _chats(raw, owner, complete):
    if not isinstance(raw, dict) or set(raw) - set(CHAT_NAMES) or (complete and len(raw) != len(CHAT_NAMES)):
        raise _bad("chats must name exactly Ordubashy, Signoffs and Urgent Notifications; only Ordubashy has an agent chat")
    chats = tuple(_chat(name, raw[name]) for name in CHAT_NAMES if name in raw)
    for chat_id in {chat.chat_id: None for chat in chats}:
        topics = [chat.message_thread_id for chat in chats if chat.chat_id == chat_id]
        if len(topics) == 1 or _all_on_owner_chat(chats, owner):
            continue
        if None in topics:
            raise _bad("Bindings share a chat only as distinct forum topics, or as the owner's own private chat that carries "
                       "all three names; a whole-chat binding cannot share its chat with another")
        if len(set(topics)) != len(topics):
            raise _bad("Every forum topic destination must be distinct")
    for chat in chats:
        if chat.chat_type == "private" and owner not in (None, chat.chat_id):
            raise _bad("A private chat must be the owner's own chat", chat=chat.name)
    return chats


def _producer(item):
    if not isinstance(item, dict) or not {"producer_id", "secret_sha256"} <= set(item) <= set(ProducerBinding.__dataclass_fields__):
        raise _bad("A producer binding needs producer_id and secret_sha256 (and an optional peer_uid and enabled)")
    producer = ProducerBinding(**item)
    if type(producer.producer_id) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", producer.producer_id):
        raise _bad("producer_id must be a stable lowercase identifier")
    if type(producer.secret_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", producer.secret_sha256):
        raise _bad("secret_sha256 must be a lowercase SHA-256 hex digest")
    if producer.peer_uid is not None and (type(producer.peer_uid) is not int or producer.peer_uid < 0):
        raise _bad("peer_uid must be a non-negative integer")
    if type(producer.enabled) is not bool:
        raise _bad("A producer's enabled flag must be a boolean")
    return producer


def _gateway(value):
    if not isinstance(value, dict) or set(value) - set(GatewayConfig.__dataclass_fields__):
        raise _bad("program_gateway must be an object with enabled, socket_path and producers")
    enabled, socket_path = value.get("enabled", False), value.get("socket_path")
    if type(enabled) is not bool:
        raise _bad("program_gateway.enabled must be a boolean")
    # The limit is that of a Unix socket address.
    if socket_path is not None and (type(socket_path) is not str or not os.path.isabs(socket_path) or len(socket_path.encode()) > 100):
        raise _bad("program_gateway.socket_path must be a short absolute path")
    producers = tuple(map(_producer, value.get("producers", [])))
    if any(len({getattr(item, key) for item in producers}) != len(producers) for key in ("producer_id", "secret_sha256")):
        raise _bad("Producer IDs and credentials must be unique")
    if enabled and (socket_path is None or not producers):
        raise _bad("An enabled program gateway needs a socket_path and at least one producer")
    return GatewayConfig(enabled, socket_path and Path(socket_path), producers)


def parse_config(data, *, source=None, require_complete=False):
    if not isinstance(data, dict) or set(data) - {*FIELDS, "version", "enabled", "chats", "program_gateway"}:
        raise _bad("Telegram configuration has unknown or malformed top-level fields")
    if type(data.get("version")) is not int or data["version"] != VERSION:
        raise _bad("Telegram configuration version must be 1")
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise _bad("enabled must be a boolean")
    complete = enabled or require_complete
    required = [*FIELDS]
    required.insert(-1, "chats")
    missing = [key for key in required if key not in data]
    if complete and missing:
        raise _bad("Telegram configuration is incomplete", missing=missing)
    values = [check(data[key], key) if key in data else None for key, check in FIELDS.items()]
    chats = _chats(data["chats"], values[1], complete) if "chats" in data else ()
    gateway = _gateway(data["program_gateway"]) if "program_gateway" in data else GatewayConfig()
    return TelegramConfig(enabled, Path(source) if source else None, *values, chats, gateway)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise _bad("Telegram configuration contains a duplicate key")
    return dict(pairs)


def _non_finite(value):
    raise _bad("Telegram configuration contains a non-finite number")


def load_config(path=None, *, require_complete=False):
    if not path:
        return TelegramConfig()
    raw = read_private_file(path, max_bytes=65536)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_non_finite)
    except ValueError as exc:
        raise _bad("Telegram configuration is not valid JSON") from exc
    return parse_config(data, source=str(path), require_complete=require_complete)


def read_token(config):
    if config.bot_token_file is None or config.bot_id is None:
        raise _bad("The bot token file is not configured")
    text = read_private_file(config.bot_token_file, max_bytes=512).decode("utf-8", "replace").strip()
    match = TOKEN.fullmatch(text)
    if match is None or int(match[1]) != config.bot_id:
        raise _bad("The bot token file does not hold a token for the expected bot")
    return Secret(text)


def redacted_example():
    def topic(thread_id, **agent):
        return {"chat_id": -1001000000001, "type": "supergroup", "message_thread_id": thread_id, **agent}
    return {
        "version": VERSION, "enabled": False,
        "bot_token_file": "/home/USER/.config/qorqut/telegram/bot-token",
        "owner_telegram_user_id": 111111111, "expected_bot_id": 222222222,
        "expected_installation_id": "00000000-0000-4000-8000-0000000000a1",
        "expected_owner_principal_id": "00000000-0000-4000-8000-0000000000a2",
        "dashboard_origin": "http://qorqut:1071", "activation_at": "2026-01-01T00:00:00Z",
        "chats": {"ordubashy": topic(1001, agent_id="00000000-0000-4000-8000-000000000001"),
                  "signoffs": topic(1002), "urgent": topic(1003)},
        "program_gateway": {
            "enabled": False, "socket_path": "/home/USER/.local/state/qorqut/telegram/gateway/notify.sock",
            "producers": [{"producer_id": "example-monitor", "secret_sha256": "0" * 64}]}}
