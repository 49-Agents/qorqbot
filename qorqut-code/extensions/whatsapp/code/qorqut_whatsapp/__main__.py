"""Explicit local reader setup and pairing; never invoked by installation or core startup."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from uuid import UUID

from qorqut.private_files import fsync_directory, require_private_directory, write_private_file
from qorqut_operations.contracts import DomainError
from . import binding, privacy


PRIVACY_OPTION = b"privacy-file"      # the option's name is in the bytes of every helper that knows it


def install_reader(instance, agent_id):
    """Copy the helper (``binding.helper``) and create one new private read-only binding, refusing replacement."""
    instance = Path(instance).absolute()
    if str(UUID(agent_id)) != agent_id or not instance.is_dir() or not binding.regular_path(instance):
        raise ValueError("Use an existing plain instance directory and an exact agent UUID")
    target = binding.root_binding(instance)
    if os.path.lexists(target):
        raise ValueError("A WhatsApp binding already exists; preserve it and use the documented offline update procedure")
    if not binding.socket_fits(binding.send_socket_path(instance)):
        raise ValueError("Use a shorter Qorqbot folder path for Unix socket support")
    source = binding.helper(instance)
    if source is None:
        raise ValueError("This installation has no WhatsApp helper for this computer")
    payload = source.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    installed = _place_helper(instance, payload, sha)
    binding.make_private(instance)
    value = {"version": 1, "agent_id": agent_id, "binary": str(installed), "sha256": sha,
             "socket": str(binding.socket_path(instance))}
    binding.validate_binding(value, instance)
    write_private_file(target.parent, target.name, (json.dumps(value, indent=2) + "\n").encode())
    return value


def _place_helper(instance, payload, sha):
    """The installation's own copy of a helper, under its digest; copies of other versions stay beside it. The copy gets its
    name only when it is whole, so an interrupted one is made again."""
    installed = instance / "runtime" / "connectors" / binding.NAME / sha[:40] / binding.NAME
    require_private_directory(installed.parent, create=True)
    if (binding.regular_path(installed) and installed.is_file() and os.access(installed, os.X_OK)
            and installed.read_bytes() == payload):
        return installed
    partial = installed.with_name("." + binding.NAME + ".partial")
    try:
        # The bytes must be written as they are: a descriptor without the binary flag translates line breaks.
        descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_BINARY", 0), 0o700)
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(partial, installed)
    except OSError:
        partial.unlink(missing_ok=True)
        raise
    fsync_directory(installed.parent)
    return installed


def renew_helper(instance, settings):
    """The binding ``settings``, first given the helper this version brings when it still names an older copy.

    A linked installation runs the copy made when the phone was linked, and an update does not touch it. So the bundled helper
    is copied beside the old one and the binding names the new copy, by one rename; the agent, the sockets, the account and
    the linked phone stay as they are, and nothing contacts WhatsApp. The old copy stays for the way back to the version
    before. An interruption leaves the old binding or the new one, both whole, and the next call does what is left.

    A helper from before the chat privacy rules ends at once over ``--privacy-file``, and none is started without that option:
    ``HelperUnusable`` when neither this package nor, with none bundled, the copy in use knows it, or when the copy or the
    binding cannot be written."""
    stays = binding.STILL_LINKED if binding.linked(instance) else ""
    bundled, current = binding._usable(binding.bundled_helper()), Path(settings["binary"])
    try:
        payload = (binding.bundled_helper() if bundled else current).read_bytes()
    except OSError:
        payload = b""
    if PRIVACY_OPTION not in payload:
        raise binding.HelperUnusable(binding.HELPER_TOO_OLD + stays, "it is too old or missing, and no newer one is bundled")
    if not bundled:
        return settings
    sha = hashlib.sha256(payload).hexdigest()
    if sha == settings["sha256"] and current.is_file() and os.access(current, os.X_OK):
        return settings
    from .setup import _replace_private
    try:
        renewed = {**settings, "binary": str(_place_helper(instance, payload, sha)), "sha256": sha}
        binding.validate_binding(renewed, instance)
        _replace_private(binding.make_private(instance), binding.root_binding(instance).name,
                         (json.dumps(renewed, indent=2) + "\n").encode())
    except (OSError, DomainError) as problem:
        reason = getattr(problem, "strerror", None) or str(problem)
        raise binding.HelperUnusable(binding.HELPER_NOT_PLACED + stays, reason) from problem
    return renewed


def pair_command(instance, settings):
    """``(args, data directory, environment)`` of one pairing run of the helper: it writes a rotating ``pair.png`` into the
    private data directory and exits once the phone is linked (or the codes expire). No --enable-send or managed
    transport is permitted during pairing."""
    from .receiver import helper_environment
    binding.make_private(instance)
    data = require_private_directory(binding.data_path(instance), create=True)
    temporary = require_private_directory(data / "tmp", create=True)
    require_private_directory(Path(settings["socket"]).parent, create=True)
    args = [settings["binary"], "serve", "--data-dir", str(data), "--socket", settings["socket"], "--pair", "--pair-only",
            "--privacy-file", str(privacy.path(instance))]
    return args, data, helper_environment(data, temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Optional WhatsApp reader setup. No account is contacted by install-reader.")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install-reader")
    install.add_argument("--instance", type=Path, required=True)
    install.add_argument("--agent", required=True)
    pair = commands.add_parser("pair", help="Explicitly start QR pairing; stop Qorqbot's receiver first")
    pair.add_argument("--instance", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "install-reader":
        install_reader(args.instance, args.agent)
        print("Read-only helper installed. Pair the account before starting the receiver.")
        return 0
    instance = args.instance.absolute()
    settings = binding.load_binding(instance)
    if settings is None:
        parser.error("Install the reader binding first")
    try:
        settings = renew_helper(instance, settings)
    except binding.HelperUnusable as problem:
        parser.error(problem.message)
    args, data, environment = pair_command(instance, settings)
    return subprocess.call(args, cwd=data, env=environment)


if __name__ == "__main__":
    raise SystemExit(main())
