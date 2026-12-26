"""Command line entry point for the shared Qorqut release worker."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .errors import ReleaseError, refuse
from .manifest import load_manifest, plan_manifest
from .worker import SCOPES, ReleaseWorker

_RECORDS = Path(".qorqut-releases")


def _parser():
    parser = argparse.ArgumentParser(prog="release-worker", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="resolve exact commits and freeze a plan")
    plan.add_argument("--manifest", type=Path, required=True)
    plan.add_argument("--records-root", type=Path, default=_RECORDS)
    plan.add_argument("--installation-config", type=Path, help="effect-bearing installation configuration to freeze")

    def add(name, **options):
        command = commands.add_parser(name, **options)
        command.add_argument("--plan", type=Path, help="frozen plan.json")
        command.add_argument("--manifest", type=Path, help="release manifest for plan/inspect")
        command.add_argument("--records-root", type=Path, default=_RECORDS)
        command.add_argument("--installation-config", type=Path)
        return command

    add("inspect", help="discover source/runtime state")
    for name in ("check", "build", "stage", "deploy", "adopt", "status", "resume", "recover", "cleanup", "merge"):
        command = add(name)
        if name in SCOPES:
            command.add_argument(f"--confirm-{name}", dest="confirm", action="store_true")
    authorize = add("authorize", help="record supplied owner authorization evidence")
    authorize.add_argument("--scope", choices=SCOPES, required=True)
    authorize.add_argument("--evidence", type=Path, required=True)
    return parser


def _installation(path):
    config = json.loads(path.read_text()) if path else None
    refuse(path and not isinstance(config, dict), "installation configuration must be an object")
    return config or None


def _run(args):
    records_root = args.records_root
    if args.command == "plan":
        manifest = load_manifest(args.manifest)
        if args.installation_config:
            manifest["installation"] = _installation(args.installation_config) or {}
        worker = ReleaseWorker(plan_manifest(manifest), records_root=records_root)
        state = worker.initialize()["state"]
        return {"plan": worker.store.plan(), "record": str(worker.store.record_path), "state": state}
    if args.command == "inspect" and args.manifest:
        return ReleaseWorker.from_manifest_path(args.manifest, records_root=records_root).inspect()
    refuse(not args.plan, "--plan is required for this command")
    config = _installation(args.installation_config)
    folder = args.plan.parent
    if records_root == _RECORDS and (args.plan.name == "plan.json" or folder.name == folder.parent.name):
        records_root = folder.parent
    worker = ReleaseWorker.from_plan_path(args.plan, records_root=records_root, installation_config=config)
    if args.command == "authorize":
        return worker.authorize(args.scope, args.evidence)
    return getattr(worker, args.command)(**({"confirm": args.confirm} if "confirm" in args else {}))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        print(json.dumps(_run(args), indent=2, sort_keys=True))
        return 0
    except (ReleaseError, OSError, ValueError) as exc:
        print(f"release-worker: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
