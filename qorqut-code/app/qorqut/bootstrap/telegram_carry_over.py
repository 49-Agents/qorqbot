"""Carry an installation made before Telegram came under the extension contract over to it.

    python -I -B -m qorqut.bootstrap.telegram_carry_over --instance-root INSTANCE [--config FILE]

The packaged launcher and the service's own start run this with the installation's own Python, only when the selection still
names the old Telegram entry. It prints only fixed lines when something could not be carried or was left in place, and it
always exits 0: the start goes on whatever happened here.

Telegram came under the extension contract after it first shipped, so an installation made before that names its factory in
config/extensions.json and keeps its set-up in a private configuration file outside the extension's folder. The file
carried is the one the old extension read: ``--config`` when it is given, else ``config/telegram.json`` (the last versions of
the old factory read only that file, whatever the environment named), else the file ``QORQUT_TELEGRAM_CONFIG_FILE`` names
(an installation older than that). Other copies, such as ``~/.config/qorqut/telegram/config.json``, may differ and are never
guessed. Nothing selects Telegram any more: the built-in folder is found at start. ``carry_over`` copies the token and the
configuration into ``private/extensions/telegram/``:

    <the named old configuration>          -> config.json   (only its bot_token_file is rewritten, to bot.token)
    <the bot token file it names>          -> bot.token     (the same bytes)

Both are written as private files (folder 0700, files 0600), read back, and the new configuration's fingerprint is checked
against the old one, so the carried set-up is the same bot, installation, owners, chats and agents. The old selection entry
leaves the selection last, and only it: every other entry stays, and no old file is deleted or changed: the old token file,
the old configuration copies and the environment line stay in place and become inert. The entry leaves too when there was
nothing to carry or it could not be carried, because the service cannot start while it is there: one line says so, and
Telegram can be set up again as new once its tables are converted (``qorqut.migration.telegram_tables``). The gateway's
``socket_path`` is kept byte-identical, so the root Outlook watchdog keeps posting to that exact socket. The bridge's state
folder (``extensions/telegram/``: the spool, the outbound media and the poller lock) is not moved, and while the bridge's
poller still holds its lock nothing is written and the next start tries again. The update step accepts the old factory for
the same reason: an installation that has it must update, not be refused."""

from __future__ import annotations

import argparse
from collections import namedtuple
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from uuid import UUID

from qorqut_operations.contracts import canonical_hash
from qorqut_system import locks, private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

# The app defines none of these: they are copied from the extension (``extensions/telegram/code/qorqut_telegram/config.py``)
# and the launcher (``tools/distribution/native_launch.py``). The extension's own package is not importable here: the runtime
# carries Telegram's code as a folder, not as a wheel. The validation, the token check and the fingerprint are copied from that
# ``config.py`` as well; ``test_telegram_carry_over`` pins the fingerprint to the extension's own.
TELEGRAM_FACTORY = 'qorqut_telegram.extension:create'
TELEGRAM_ID = 'telegram'
CONFIG_ENV = 'QORQUT_TELEGRAM_CONFIG_FILE'
VERSION = 1
CHAT_NAMES = ('ordubashy', 'signoffs', 'urgent')
# The extension maps ``ordubashy`` to the Global role its bound agent must hold, which the bridge checks at its start; only the
# name is needed to accept a chat here.
AGENT_CHATS = frozenset({'ordubashy'})
CHAT_TYPES = ('private', 'group', 'supergroup', 'channel')
# A channel carries no owner messages, so only the outbound-only chats may be one.
CHANNEL_CHATS = ('urgent',)
PRODUCER_ID = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
SHA256 = re.compile(r'^[0-9a-f]{64}$')
TOKEN = re.compile(r'^([0-9]{5,15}):[A-Za-z0-9_-]{30,80}$')
TOP_KEYS = {"version", "enabled", "bot_token_file", "owner_telegram_user_id", "expected_bot_id", "expected_installation_id",
            "expected_owner_principal_id", "dashboard_origin", "chats", "activation_at", "program_gateway"}
CHAT_KEYS = {"chat_id", "type", "agent_id", "message_thread_id"}
GATEWAY_KEYS = {"enabled", "socket_path", "producers"}
PRODUCER_KEYS = {"producer_id", "secret_sha256", "peer_uid", "enabled"}
# Telegram's private folder, and the bridge's state folder beside the other extension folders: the second is never written.
PRIVATE, STATE = 'private/extensions', 'extensions'
CONFIG, BOT_TOKEN = 'config.json', 'bot.token'
# The file the old factory (``qorqut_telegram.extension:create``) gave its bridge.
OLD_CONFIG = 'config/telegram.json'
LOCK = 'poller-{}.lock'
# The store of an installation that selected Telegram keeps Telegram's tables in their old form, and a start leaves Telegram
# out until this command has converted them, so nobody can set it up before (``bootstrap.extension_tables``).
_CONVERT_FIRST = ("To use Telegram, first convert its tables: stop Qorqbot, run python -m qorqut.migration.telegram_tables "
                  "inspect and then the same with apply (the guide TELEGRAM-OWNER-BRIDGE.md has the full command). Then start "
                  "Qorqbot and ask Ordubashy to set Telegram up.")
TELEGRAM_CARRY_UNNAMED = ("Telegram was selected but its old configuration file was not named; nothing was carried and Telegram "
                          "is off. " + _CONVERT_FIRST)
TELEGRAM_CARRY_CONFLICT = "a different Telegram set-up is already there; nothing was carried"
TELEGRAM_CARRY_RUNNING = ("Telegram's bridge is still running, so its old set-up was left in place; it is carried over at "
                          "the next start.")
TELEGRAM_CARRY_LOST = ("Telegram's old set-up (its bot, owner and chats) could not be read or saved, so it was not carried over "
                       "and Telegram is off. The old files are unchanged. " + _CONVERT_FIRST)
TELEGRAM_CARRY_FAILED = ("Telegram's old set-up could not be fully carried over; what was left in place is tried again at "
                         "the next start.")

Config = namedtuple('Config', 'bot_id owner installation owner_principal token_file chats')


class _Invalid(ValueError):
    """A configuration the extension would refuse."""


def _private_directories(folder):
    """Make ``folder`` and its parents below ``private/``, each a 0700 directory owned by this user; True when they are
    private. The same rules as the app's private files: a symlink, another owner or any group or world access is refused,
    never quietly fixed, and a failure to make or read one is no failure of the start."""
    try:
        for directory in (folder.parents[1], folder.parent, folder):
            private_files.require_private_directory(directory, create=True)
    except (OSError, LayerError):
        return False
    return True


def _read(path, max_bytes):
    """The bytes of a private regular file (0600, this user, no symlink), or None when it is none of those."""
    try:
        return private_files.read_private_file(path, max_bytes=max_bytes, directory_check=False)
    except (OSError, LayerError):
        return None


def _remove(path):
    """Remove one of the files this run wrote; a file that is not there is already gone."""
    try:
        if os.path.lexists(path):
            private_files.remove_entry(path.parent, path.name)
            private_files.sync_folder(path.parent)
    except (OSError, LayerError):
        pass


# -- copied validation, token check and fingerprint (``qorqut_telegram/config.py``) --------------------------------------
def _pairs(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise _Invalid('Telegram configuration contains a duplicate key')
        seen[key] = value
    return seen


def _constant(value):
    raise _Invalid('Telegram configuration contains a non-finite number')


def _exact_int(value, name, *, positive=True):
    if type(value) is not int or (positive and value <= 0) or (not positive and value == 0):
        raise _Invalid(name)
    return value


def _timestamp(value, name='activation_at'):
    if type(value) is not str:
        raise _Invalid(name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _Invalid(name) from exc
    if parsed.tzinfo is None:
        raise _Invalid(name)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _uuid_value(value, name):
    """A canonical lowercase UUID string: the installation and owner pins are exact identifiers, never inferred."""
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError
    except ValueError as exc:
        raise _Invalid(name) from exc
    return value


def _origin(value):
    if type(value) is not str:
        raise _Invalid('dashboard_origin')
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise _Invalid('dashboard_origin')
    try:
        port = parts.port
    except ValueError as exc:
        raise _Invalid('dashboard_origin') from exc
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _chat(name, value):
    """One validated chat binding as ``(name, chat_id, type, agent_id, message_thread_id)``."""
    if not isinstance(value, dict) or set(value) - CHAT_KEYS or not {"chat_id", "type"} <= set(value):
        raise _Invalid('chat ' + name)
    chat_id = _exact_int(value["chat_id"], "chat_id", positive=False)
    chat_type = value["type"]
    if chat_type not in CHAT_TYPES:
        raise _Invalid('chat ' + name)
    if chat_type == "channel" and name not in CHANNEL_CHATS:
        raise _Invalid('chat ' + name)
    agent_id = value.get("agent_id")
    if name in AGENT_CHATS:
        if type(agent_id) is not str or str(UUID(agent_id)) != agent_id:
            raise _Invalid('chat ' + name)
    elif agent_id is not None:
        raise _Invalid('chat ' + name)
    if chat_type == "private" and chat_id < 0 or chat_type != "private" and chat_id > 0:
        raise _Invalid('chat ' + name)
    thread_id = None
    if "message_thread_id" in value:
        thread_id = value["message_thread_id"]
        # A topic is an exact integer greater than 1 (General, ID 1, is unsupported) in a supergroup: never a string or a bool.
        if type(thread_id) is not int or thread_id <= 1:
            raise _Invalid('chat ' + name)
        if chat_type != "supergroup":
            raise _Invalid('chat ' + name)
    return name, chat_id, chat_type, agent_id, thread_id


def _distinct_destinations(chats):
    """One provider chat may back several bindings only as distinct forum topics; never a whole-chat binding alongside topics."""
    by_chat = {}
    for chat in chats:
        by_chat.setdefault(chat[1], []).append(chat)
    for bindings in by_chat.values():
        if len(bindings) == 1:
            continue
        if any(chat[4] is None for chat in bindings) or len({chat[4] for chat in bindings}) != len(bindings):
            raise _Invalid('chat destinations share a chat')


def _gateway(value):
    if not isinstance(value, dict) or set(value) - GATEWAY_KEYS:
        raise _Invalid('program_gateway')
    if type(value.get("enabled", False)) is not bool:
        raise _Invalid('program_gateway')
    socket_path = value.get("socket_path")
    if socket_path is not None and (type(socket_path) is not str or not os.path.isabs(socket_path)
                                    or len(socket_path.encode()) > 100):
        raise _Invalid('program_gateway')
    producers = []
    for item in value.get("producers", []):
        if not isinstance(item, dict) or set(item) - PRODUCER_KEYS or not {"producer_id", "secret_sha256"} <= set(item):
            raise _Invalid('program_gateway')
        if type(item["producer_id"]) is not str or not PRODUCER_ID.fullmatch(item["producer_id"]):
            raise _Invalid('program_gateway')
        if type(item["secret_sha256"]) is not str or not SHA256.fullmatch(item["secret_sha256"]):
            raise _Invalid('program_gateway')
        peer_uid = item.get("peer_uid")
        if peer_uid is not None and (type(peer_uid) is not int or peer_uid < 0):
            raise _Invalid('program_gateway')
        if type(item.get("enabled", True)) is not bool:
            raise _Invalid('program_gateway')
        producers.append((item["producer_id"], item["secret_sha256"]))
    if (len({producer for producer, _ in producers}) != len(producers)
            or len({secret for _, secret in producers}) != len(producers)):
        raise _Invalid('program_gateway')
    if value.get("enabled", False) and (socket_path is None or not producers):
        raise _Invalid('program_gateway')


def _parse(data):
    """``parse_config(data, require_complete=True)`` as the record this module needs; raises ``_Invalid`` for anything the
    extension would refuse."""
    if not isinstance(data, dict) or set(data) - TOP_KEYS:
        raise _Invalid('Telegram configuration has unknown or malformed top-level fields')
    if data.get("version") != VERSION or type(data.get("version")) is not int:
        raise _Invalid('Telegram configuration version must be 1')
    if type(data.get("enabled", False)) is not bool:
        raise _Invalid('enabled must be a boolean')
    required = ("bot_token_file", "owner_telegram_user_id", "expected_bot_id", "expected_installation_id",
                "expected_owner_principal_id", "dashboard_origin", "chats", "activation_at")
    missing = [key for key in required if key not in data]
    if missing:
        raise _Invalid('Telegram configuration is incomplete')
    token_file = data["bot_token_file"]
    if type(token_file) is not str or not os.path.isabs(token_file):
        raise _Invalid('bot_token_file must be an absolute path')
    owner = _exact_int(data["owner_telegram_user_id"], "owner_telegram_user_id")
    bot_id = _exact_int(data["expected_bot_id"], "expected_bot_id")
    installation = _uuid_value(data["expected_installation_id"], "expected_installation_id")
    owner_principal = _uuid_value(data["expected_owner_principal_id"], "expected_owner_principal_id")
    _origin(data["dashboard_origin"])
    _timestamp(data["activation_at"])
    raw = data["chats"]
    if not isinstance(raw, dict) or set(raw) != set(CHAT_NAMES):
        raise _Invalid('chats must name exactly Ordubashy, Signoffs and Urgent Notifications')
    chats = tuple(_chat(name, raw[name]) for name in CHAT_NAMES)
    _distinct_destinations(chats)
    if len({chat[3] for chat in chats if chat[3]}) != len([chat for chat in chats if chat[3]]):
        raise _Invalid('Every agent binding must be unique')
    for chat in chats:
        if chat[2] == "private" and chat[1] != owner:
            raise _Invalid('A private chat must be the owner\'s own chat')
    if "program_gateway" in data:
        _gateway(data["program_gateway"])
    return Config(bot_id, owner, installation, owner_principal, Path(token_file), chats)


def _validated(data):
    """The record of a decoded configuration, or None when Telegram would refuse it."""
    try:
        return _parse(data)
    except (ValueError, TypeError, KeyError):
        return None


def _decoded(raw):
    """The decoded JSON object of a configuration file, or None when it is not one (a duplicate key and a non-finite number
    are refused, as the extension refuses them)."""
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _fingerprint(config):
    """``TelegramConfig.binding_fingerprint`` of the record: what must not change under a queued effect. The copied function
    is pinned to the extension's own by ``test_telegram_carry_over``."""
    return canonical_hash({"bot_id": config.bot_id, "owner": config.owner, "installation": config.installation,
                           "owner_principal": config.owner_principal,
                           "chats": [[name, chat_id, chat_type, agent_id]
                                     + ([thread] if thread is not None else [])
                                     for name, chat_id, chat_type, agent_id, thread in config.chats]})


def _token(config):
    """The old token file's bytes when it holds a token for the expected bot (``read_token``'s check, redacted here)."""
    data = _read(config.token_file, 512)
    if data is None:
        return None
    match = TOKEN.fullmatch(data.decode('utf-8', 'replace').strip())
    return data if match is not None and int(match.group(1)) == config.bot_id else None


def _held(path):
    """Whether the bridge's poller still holds its lock: the file is taken as the bridge takes it, and never created. No
    lock file means no poller runs."""
    if not os.path.lexists(path):
        return False
    try:
        with locks.lock(path.parent, path.name, exclusive=True, wait=False, create=False):
            return False
    except BlockingIOError:
        return True
    except (OSError, LayerError):
        return False


def _poller_lock(instance, config):
    """The bridge's own lock file for this installation and bot, in its state folder (``qorqut_telegram/bridge.py``)."""
    key = hashlib.sha256(f"{config.installation}:{config.bot_id}".encode()).hexdigest()[:16]
    return instance / STATE / TELEGRAM_ID / LOCK.format(key)


def _source(instance, config=None):
    """The old configuration file this run reads, the one the old extension read: ``--config`` first, then
    ``config/telegram.json`` (the old factory passed that path to its bridge, which then never looked at the environment),
    then the environment variable; never a guess."""
    if config:
        return Path(config)
    if os.path.lexists(instance / OLD_CONFIG):
        return instance / OLD_CONFIG
    selected = os.environ.get(CONFIG_ENV)
    return Path(selected) if selected else None


def carry_over(instance, config=None):
    """Carry one installation made before Telegram came under the extension contract over to it; True when it had anything
    to carry.

    The token and the configuration are written into Telegram's private folder and read back, and the new configuration's
    fingerprint must equal the old one. A file that was written but did not check out is removed. A configuration already there
    wins and is left alone. Whatever came of it, the old selection entry then leaves, because the service cannot start with it;
    only while the old bridge still runs does it stay, for the next start. Nothing here raises, and failures and differences
    are said in fixed lines without a token, a chat identifier or a path. Nothing contacts Telegram: the status is what the
    extension's set-up reports at the next start."""
    try:
        return _carry_over(instance, config)
    except Exception:
        print(TELEGRAM_CARRY_FAILED, file=sys.stderr)
        return False


def _carry_over(instance, config=None):
    instance = Path(instance)
    selection = instance / 'config/extensions.json'
    source = _source(instance, config)
    try:
        if not selection.is_file():
            return False
        selected = json.loads(selection.read_text())
        entries = selected.get('extensions') if isinstance(selected, dict) else None
        if not isinstance(entries, list):
            raise ValueError('the selection is not readable')
    except (OSError, ValueError):
        return False
    old = [item for item in entries if isinstance(item, dict) and item.get('factory') == TELEGRAM_FACTORY]
    if not old:
        return False
    try:
        said = TELEGRAM_CARRY_UNNAMED if source is None else _carry_setup(instance, source)
    except Exception:
        said = TELEGRAM_CARRY_LOST
    if said is not None:
        print(said, file=sys.stderr)
    if said == TELEGRAM_CARRY_RUNNING:
        return True
    # the old selection entry goes last, and only it
    try:
        mode = private_files.mode_of(os.lstat(selection))
        selected['extensions'] = [item for item in entries
                                  if not (isinstance(item, dict) and item.get('factory') == TELEGRAM_FACTORY)]
        # The bytes the launcher's ``save_json`` writes: two-space indent and a closing newline.
        atomic_write(selection, (json.dumps(selected, indent=2) + '\n').encode(), mode=mode)
        private_files.sync_folder(selection.parent)
    except Exception:
        print(TELEGRAM_CARRY_FAILED, file=sys.stderr)
    return True


def _carry_setup(instance, source):
    """Copy the set-up that the old configuration ``source`` holds; the line that says why it was not carried, or None."""
    folder = instance / PRIVATE / TELEGRAM_ID
    new_config, new_token = folder / CONFIG, folder / BOT_TOKEN
    # a. the old configuration and the token file it names, as the extension reads them
    decoded = _decoded(_read(source, 65536))
    record = _validated(decoded) if decoded is not None else None
    token = _token(record) if record is not None else None
    if token is None:
        return TELEGRAM_CARRY_LOST
    # b. a configuration already there wins
    if os.path.lexists(new_config):
        kept = _validated(_decoded(_read(new_config, 65536)))
        if kept is None or _fingerprint(kept) != _fingerprint(record):
            return TELEGRAM_CARRY_CONFLICT
    else:
        # c. nothing is written while the bridge's poller still holds its lock
        if _held(_poller_lock(instance, record)):
            return TELEGRAM_CARRY_RUNNING
        # d. the token first, then the configuration that names it, both read back
        wrote = set()
        try:
            if not _private_directories(folder):
                raise OSError('the private folder is not private')
            moved = dict(decoded)
            moved['bot_token_file'] = str(new_token)
            text = (json.dumps(moved, indent=2) + '\n').encode()
            atomic_write(new_token, token, mode=0o600)
            wrote.add(new_token)
            atomic_write(new_config, text, mode=0o600)
            wrote.add(new_config)
            private_files.sync_folder(folder)
            carried = _validated(_decoded(_read(new_config, 65536)))
            checked = (_read(new_token, 512) == token and _read(new_config, 65536) == text
                       and carried is not None and _fingerprint(carried) == _fingerprint(record))
        except Exception:
            checked = False
        # e. a mismatch removes the files this run wrote, so nothing looks like a carried set-up
        if not checked:
            for path in (new_config, new_token):
                if path in wrote:
                    _remove(path)
            return TELEGRAM_CARRY_LOST
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Carry an installation made before Telegram came under the extension "
                                                 "contract over to it (starts nothing; always exits 0).")
    parser.add_argument('--instance-root', required=True, type=Path)
    parser.add_argument('--config', type=Path,
                        help="the old configuration file; without it config/telegram.json, else the file QORQUT_TELEGRAM_CONFIG_FILE names")
    args = parser.parse_args(argv)
    try:
        carry_over(args.instance_root, config=args.config)
    except Exception:                             # the start goes on whatever happened here; no trace near a token
        print(TELEGRAM_CARRY_FAILED, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())