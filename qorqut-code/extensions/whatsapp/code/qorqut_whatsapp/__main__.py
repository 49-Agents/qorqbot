import argparse
import hashlib
import os
import subprocess
from pathlib import Path
from uuid import UUID

from qorqut.private_files import fsync_directory, require_private_directory, write_private_file
from qorqut_operations.contracts import DomainError

from . import binding
from .receiver import helper_command, helper_home

PRIVACY_OPTION = b"privacy-file"  # the option's name is in the bytes of every helper that knows it


def install_reader(instance, agent_id):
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
    digest = hashlib.sha256(payload).hexdigest()
    installed = _place_helper(instance, payload, digest)
    binding.make_private(instance)
    value = {"version": 1, "agent_id": agent_id, "binary": str(installed), "sha256": digest,
             "socket": str(binding.socket_path(instance))}
    binding.validate_binding(value, instance)
    write_private_file(target.parent, target.name, binding.json_file(value))
    return value


def _place_helper(instance, payload, digest):
    """The copy gets its name only when it is whole, so an interrupted one is made again; other versions' copies stay."""
    installed = instance / "runtime" / "connectors" / binding.NAME / digest[:40] / binding.NAME
    require_private_directory(installed.parent, create=True)
    if binding.regular_path(installed) and binding.usable(installed) and installed.read_bytes() == payload:
        return installed
    partial = installed.with_name("." + binding.NAME + ".partial")
    try:
        # O_BINARY keeps a system that has it from translating line breaks.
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
    """The binding, first pointed at a copy of the bundled helper when it still names an older one.

    An update does not touch the copy made when the phone was linked, and a helper from before the chat privacy rules ends
    at once over --privacy-file. The old copy stays for the way back, and an interruption leaves one whole binding.
    `HelperUnusable` when no helper knows that option, or the copy or the binding cannot be written."""
    stays = binding.STILL_LINKED if binding.linked(instance) else ""
    bundled, current = binding.bundled_helper(), Path(settings["binary"])
    renewable = binding.usable(bundled)
    try:
        payload = (bundled if renewable else current).read_bytes()
    except OSError:
        payload = b""
    if PRIVACY_OPTION not in payload:
        raise binding.HelperUnusable(binding.HELPER_TOO_OLD + stays, "it is too old or missing, and no newer one is bundled")
    if not renewable:
        return settings
    digest = hashlib.sha256(payload).hexdigest()
    if digest == settings["sha256"] and binding.usable(current):
        return settings
    try:
        renewed = {**settings, "binary": str(_place_helper(instance, payload, digest)), "sha256": digest}
        binding.validate_binding(renewed, instance)
        binding.replace_private(instance, binding.root_binding(instance).name, binding.json_file(renewed))
    except (OSError, DomainError) as problem:
        reason = getattr(problem, "strerror", None) or str(problem)
        raise binding.HelperUnusable(binding.HELPER_NOT_PLACED + stays, reason) from problem
    return renewed


def pair_command(instance, settings):
    """(args, cwd, env) of a pairing run, which writes pair.png and exits; no send transport during pairing."""
    data, environment = helper_home(instance)
    require_private_directory(Path(settings["socket"]).parent, create=True)
    args = helper_command(instance, settings["binary"], data, settings["socket"], "--pair", "--pair-only")
    return args, data, environment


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
    command, data, environment = pair_command(instance, settings)
    return subprocess.call(command, cwd=data, env=environment)


if __name__ == "__main__":
    raise SystemExit(main())
