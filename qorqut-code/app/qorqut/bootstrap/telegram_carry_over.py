from __future__ import annotations

from collections import Counter, namedtuple
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from uuid import UUID

from qorqut.bootstrap.carry_over_steps import (entries_of, guarded, held, listed, private_directories, private_folder,
                                               program, read_bytes, remove, retire, say, selection_writer, succeeds)
from qorqut_operations.contracts import canonical_hash
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write
from qorqut_system.errors import LayerError

TELEGRAM_FACTORY = 'qorqut_telegram.extension:create'
CONFIG_ENV = 'QORQUT_TELEGRAM_CONFIG_FILE'
CONFIG, BOT_TOKEN = 'config.json', 'bot.token'
OLD_CONFIG = 'config/telegram.json'
# A start leaves Telegram out until this command has converted its old tables, so nobody can set it up before.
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

# What follows mirrors the validation and binding fingerprint of the extension's own config.py; keep them identical.
CHAT_NAMES = ('ordubashy', 'signoffs', 'urgent')
CHAT_TYPES = ('private', 'group', 'supergroup', 'channel')
CHAT_KEYS = {'chat_id', 'type', 'agent_id', 'message_thread_id'}
REQUIRED_KEYS = {'version', 'bot_token_file', 'owner_telegram_user_id', 'expected_bot_id', 'expected_installation_id',
                 'expected_owner_principal_id', 'dashboard_origin', 'chats', 'activation_at'}
PRODUCER_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
SHA256 = re.compile(r'[0-9a-f]{64}')
TOKEN = re.compile(r'([0-9]{5,15}):[A-Za-z0-9_-]{30,80}')
Config = namedtuple('Config', 'bot_id owner installation owner_principal token_file chats')


def _require(condition):
    if not condition:
        raise ValueError('not a Telegram configuration the extension accepts')


def _pairs(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs))  # no duplicate key
    return value


def _decoded(raw):
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=lambda _: _require(False))
    except (UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _uuid(value):
    return type(value) is str and str(UUID(value)) == value


def _chat(name, value, owner):
    _require(isinstance(value, dict) and {'chat_id', 'type'} <= set(value) <= CHAT_KEYS)
    chat_id, kind, agent = value['chat_id'], value['type'], value.get('agent_id')
    _require(type(chat_id) is int and chat_id != 0 and kind in CHAT_TYPES and (kind != 'channel' or name == 'urgent'))
    _require(_uuid(agent) if name == 'ordubashy' else agent is None)
    _require(chat_id == owner if kind == 'private' else chat_id < 0)
    thread = value.get('message_thread_id')
    if 'message_thread_id' in value:  # a topic: General (1) is not supported
        _require(type(thread) is int and thread > 1 and kind == 'supergroup')
    return name, chat_id, kind, agent, thread


def _gateway(value):
    _require(isinstance(value, dict) and set(value) <= {'enabled', 'socket_path', 'producers'})
    enabled, path = value.get('enabled', False), value.get('socket_path')
    _require(type(enabled) is bool and (path is None or type(path) is str and os.path.isabs(path)
                                        and len(path.encode()) <= 100))
    producers = value.get('producers', [])
    for item in producers:
        _require(isinstance(item, dict)
                 and {'producer_id', 'secret_sha256'} <= set(item) <= {'producer_id', 'secret_sha256', 'peer_uid',
                                                                       'enabled'})
        name, secret, peer = item['producer_id'], item['secret_sha256'], item.get('peer_uid')
        _require(type(name) is str and PRODUCER_ID.fullmatch(name) and type(secret) is str and SHA256.fullmatch(secret))
        _require((peer is None or type(peer) is int and peer >= 0) and type(item.get('enabled', True)) is bool)
    _require(all(len({item[key] for item in producers}) == len(producers) for key in ('producer_id', 'secret_sha256')))
    _require(not enabled or path is not None and producers)


def _parse(data):
    _require(isinstance(data, dict) and REQUIRED_KEYS <= set(data) <= REQUIRED_KEYS | {'enabled', 'program_gateway'})
    _require(type(data['version']) is int and data['version'] == 1 and type(data.get('enabled', False)) is bool)
    token_file, owner, bot_id = data['bot_token_file'], data['owner_telegram_user_id'], data['expected_bot_id']
    _require(type(token_file) is str and os.path.isabs(token_file))
    _require(all(type(number) is int and number > 0 for number in (owner, bot_id)))
    installation, principal = data['expected_installation_id'], data['expected_owner_principal_id']
    _require(_uuid(installation) and _uuid(principal))
    origin, activation = data['dashboard_origin'], data['activation_at']
    _require(type(origin) is str and type(activation) is str)
    url = urlsplit(origin)
    _require(url.scheme in ('http', 'https') and url.hostname and url.username is None and url.password is None
             and url.path in ('', '/') and not url.query and not url.fragment)
    url.port  # raises ValueError for a bad port
    moment = datetime.fromisoformat(activation.replace('Z', '+00:00'))
    _require(moment.tzinfo is not None)
    moment.astimezone(timezone.utc)  # raises OverflowError at the calendar's ends, which the extension does not catch
    named = data['chats']
    _require(isinstance(named, dict) and set(named) == set(CHAT_NAMES))
    chats = tuple(_chat(name, named[name], owner) for name in CHAT_NAMES)
    # bindings that share a chat_id need their own topic each
    shared = Counter(chat[1] for chat in chats)
    _require(all(chat[4] is not None for chat in chats if shared[chat[1]] > 1)
             and len({(chat[1], chat[4]) for chat in chats}) == len(chats))
    if 'program_gateway' in data:
        _gateway(data['program_gateway'])
    return Config(bot_id, owner, installation, principal, Path(token_file), chats)


def _validated(data):
    try:
        return _parse(data)
    except (ValueError, TypeError, KeyError):
        return None


def _fingerprint(config):
    return canonical_hash({'bot_id': config.bot_id, 'owner': config.owner, 'installation': config.installation,
                           'owner_principal': config.owner_principal,
                           'chats': [[*chat[:4], *filter(None, chat[4:])] for chat in config.chats]})


def _read(path, max_bytes=65536):
    return read_bytes(path, max_bytes, directory_check=False)


def _token(config):
    data = _read(config.token_file, 512)
    match = data is not None and TOKEN.fullmatch(data.decode('utf-8', 'replace').strip())
    return data if match and int(match[1]) == config.bot_id else None


def _source(instance, config):
    if config:
        return Path(config)
    if os.path.lexists(instance / OLD_CONFIG):
        return instance / OLD_CONFIG
    named = os.environ.get(CONFIG_ENV)
    return Path(named) if named else None


def _copy(record, decoded, token, folder):
    new_config, new_token = folder / CONFIG, folder / BOT_TOKEN
    wrote = []
    try:
        if not private_directories(folder):
            return False
        text = (json.dumps({**decoded, 'bot_token_file': str(new_token)}, indent=2) + '\n').encode()
        for path, data in ((new_token, token), (new_config, text)):
            atomic_write(path, data, mode=0o600)
            wrote.insert(0, path)
        private_files.sync_folder(folder)
        carried = _validated(_decoded(_read(new_config)))
        if (_read(new_token, 512) == token and _read(new_config) == text and carried is not None
                and _fingerprint(carried) == _fingerprint(record)):
            return True
    except Exception:
        pass
    for path in wrote:
        try:
            if os.path.lexists(path):
                remove(path)
        except (OSError, LayerError):
            pass
    return False


def _carry(instance, source, folder):
    """The line to print when the set-up is not in ``folder`` afterwards, else None."""
    decoded = _decoded(_read(source))
    record = _validated(decoded)
    token = record and _token(record)
    if token is None:
        return TELEGRAM_CARRY_LOST
    if os.path.lexists(folder / CONFIG):  # it wins
        kept = _validated(_decoded(_read(folder / CONFIG)))
        same = kept is not None and _fingerprint(kept) == _fingerprint(record)
        return None if same else TELEGRAM_CARRY_CONFLICT
    # the running bridge holds this lock
    state = instance / 'extensions/telegram'
    lock = f'poller-{hashlib.sha256(f"{record.installation}:{record.bot_id}".encode()).hexdigest()[:16]}.lock'
    if os.path.lexists(state / lock) and held(state, lock):
        return TELEGRAM_CARRY_RUNNING
    return None if _copy(record, decoded, token, folder) else TELEGRAM_CARRY_LOST


def _carry_over(instance, config=None):
    instance = Path(instance)
    source = _source(instance, config)
    found = listed(instance)
    if not entries_of(found, TELEGRAM_FACTORY):
        return False
    try:
        line = TELEGRAM_CARRY_UNNAMED if source is None else _carry(instance, source, private_folder(instance, 'telegram'))
    except Exception:
        line = TELEGRAM_CARRY_LOST
    if line:
        say(line)
    # The service cannot start while the old entry is there, so it goes whatever came of the set-up. Only a bridge that still
    # runs keeps it, for the next start.
    if line != TELEGRAM_CARRY_RUNNING and not succeeds(retire, selection_writer(atomic_write), found, TELEGRAM_FACTORY):
        say(TELEGRAM_CARRY_FAILED)
    return True


def carry_over(instance, config=None):
    return guarded(_carry_over, TELEGRAM_CARRY_FAILED, instance, config)


def main(argv=None) -> int:
    config = ('--config', {'type': Path, 'help': "the old configuration file; without it config/telegram.json, else the "
                                                 "file QORQUT_TELEGRAM_CONFIG_FILE names"})
    return program(argv, 'Telegram', TELEGRAM_CARRY_FAILED,
                   lambda args: carry_over(args.instance_root, config=args.config), config)


if __name__ == '__main__':
    sys.exit(main())
