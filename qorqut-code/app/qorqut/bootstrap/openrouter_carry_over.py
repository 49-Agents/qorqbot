from __future__ import annotations

import re
import sys

from qorqut.bootstrap.carry_over_steps import guarded, program, read_json, save
from qorqut.bootstrap.key_carry_steps import SETTINGS_FILE, carry_key, kept_key, old_key
from qorqut_system import private_files
from qorqut_system.atomic import atomic_write

OPENROUTER_FACTORY = 'qorqut_openrouter.extension:create'
# An empty provider is a real setting (OpenRouter picks one).
SETTINGS = {
    'transcription_model': re.compile(r'[a-z0-9][a-z0-9._-]{0,60}/[A-Za-z0-9][A-Za-z0-9._:-]{0,120}'),
    'transcription_provider': re.compile(r'(?:[a-z0-9][a-z0-9-]{0,60}(/[a-z0-9][a-z0-9.-]{0,40})?)?'),
}
OPENROUTER_CARRY_FAILED = ("OpenRouter's old settings could not be fully carried over; what was left in place is tried "
                           "again at the next start.")
OPENROUTER_CARRY_CONFLICT = ("OpenRouter's old key differs from the key it is set up with; the set-up key is kept and the "
                             "old key file was left in config/openrouter-key.")
OPENROUTER_CARRY_SETTINGS_CONFLICT = ("OpenRouter's old voice settings differ from the settings it has now; the current "
                                      "settings are kept and the old ones were saved in OpenRouter's private folder as "
                                      "carried-over.json.")
_old_key, _kept_key = old_key, kept_key


def _write_private(folder, name, data):
    save(atomic_write, folder / name, data)


def _old_settings(entry):
    config = entry.get('config') if isinstance(entry, dict) else None
    if not isinstance(config, dict):
        return {}
    return {name: config[name] for name, pattern in SETTINGS.items()
            if isinstance(config.get(name), str) and pattern.fullmatch(config[name])}


def _kept_settings(folder, name=SETTINGS_FILE):
    saved = read_json(folder / name)
    return saved if isinstance(saved, dict) and _old_settings({'config': saved}) == saved else None


def carry_over(instance):
    return guarded(carry_key, OPENROUTER_CARRY_FAILED, sys.modules[__name__], instance, OPENROUTER_FACTORY,
                   'openrouter', 'config/openrouter-key', _old_settings, OPENROUTER_CARRY_FAILED,
                   OPENROUTER_CARRY_CONFLICT, OPENROUTER_CARRY_SETTINGS_CONFLICT)


def main(argv=None) -> int:
    return program(argv, 'OpenRouter', OPENROUTER_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
