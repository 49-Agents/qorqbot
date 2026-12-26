from __future__ import annotations

import sys

from qorqut.bootstrap.carry_over_steps import guarded, program, read_json, save
from qorqut.bootstrap.key_carry_steps import SETTINGS_FILE, carry_key, kept_key, old_key
from qorqut_system.atomic import atomic_write

TREG_FACTORY = 'qorqut_treg.extension:create'
MAX_TREG_CEILING_USD = 1.00
TREG_CARRY_FAILED = ("treg's old settings could not be fully carried over; what was left in place is tried again at "
                     "the next start.")
TREG_CARRY_CONFLICT = ("treg's old key differs from the key it is set up with; the set-up key is kept and the old key "
                       "file was left in config/treg-key.")
TREG_CARRY_CEILING_CONFLICT = ("treg's old ceiling differs from the ceiling it is set up with; the set-up ceiling is "
                               "kept and the old one was saved in treg's private folder as carried-over.json.")
_old_key, _kept_key = old_key, kept_key


def _write_private(folder, name, data):
    save(atomic_write, folder / name, data)


def _old_settings(entry):
    config = entry.get('config') if isinstance(entry, dict) else None
    value = config.get('lookup_ceiling_usd') if isinstance(config, dict) else None
    if type(value) not in (int, float) or not 0 < value <= MAX_TREG_CEILING_USD:
        return {}
    return {'lookup_ceiling_usd': float(value)}


def _kept_settings(folder, name=SETTINGS_FILE):
    return _old_settings({'config': read_json(folder / name)}) or None


def carry_over(instance):
    return guarded(carry_key, TREG_CARRY_FAILED, sys.modules[__name__], instance, TREG_FACTORY, 'treg',
                   'config/treg-key', _old_settings, TREG_CARRY_FAILED, TREG_CARRY_CONFLICT,
                   TREG_CARRY_CEILING_CONFLICT)


def main(argv=None) -> int:
    return program(argv, 'treg', TREG_CARRY_FAILED, lambda args: carry_over(args.instance_root))


if __name__ == '__main__':
    sys.exit(main())
