#!/usr/bin/env python3
"""Measure what one agent tool call costs inside the service, without a network or a running instance.

    bench-toolcalls.py --source EXPORT --instance DIR [--code CHECKOUT] [--n 150] [--threads 8] [--discover 30]

EXPORT is a source export (``export-unified.py``); DIR is a throwaway instance, seeded on first use and reused
afterwards so two code versions are measured against the same data. ``--code`` puts another checkout's packages
first on the import path, which is how a working tree is compared with the exported baseline:

    bench-toolcalls.py --source /tmp/base --instance /tmp/bench            # baseline
    bench-toolcalls.py --source /tmp/base --instance /tmp/bench --code .   # this checkout

Each call runs the two phases the MCP transport times for every tool call: resolving the caller's invocation
context ("configuration") and invoking the operation ("execution"). Wall and thread-CPU time are reported per
phase. ``--threads`` runs the same calls from several threads at once, as the service's worker threads do;
``--discover`` times building one agent's tool inventory (``tools/list``) instead.
"""
import argparse
import json
import logging
import os
import statistics
import sys
import threading
import time
from pathlib import Path

PACKAGES = ("qorqut-code/app", "qorqut-code/qorqut-operations", "qorqut-code/qorqut-context", "qorqut-agentic/src",
            "qorqut-system/src", "dependencies/document-history/src")
OWNER_TOKEN = "bench-owner-token-0123456789abcdef0123456789"
OPERATIONS = (("tasks_list", {}), ("agents_activity_list", {}), ("focus_get", {"scope": "global"}),
              ("inbox_list", {"consumer_id": "bench-consumer"}),
              ("tasks_get", {"task_id": "00000000-0000-4000-8000-000000000000"}))


def components(source):
    return {"app": source / "qorqut-code/app", "operations_engine": source / "qorqut-code/qorqut-operations",
            "context_engine": source / "qorqut-code/qorqut-context", "dashboard": source / "qorqut-code/dashboard",
            "roles": source / "qorqut-agentic/src/qorqut_agentic/resources/defaults"}


def seed(source, instance):
    from qorqut.agentic.installation import initialize_installation, prepare_installation
    from qorqut.agentic.provisioning import apply as provision_private_roots
    from qorqut.bootstrap import initialize
    from qorqut.extensions import installed_selection
    from qorqut.instance_paths import InstancePaths
    from qorqut.private_files import require_private_directory, write_private_file
    configuration = {"extensions": []}
    selection = installed_selection(configuration)
    prepared = prepare_installation(source, selection.ids)
    paths = InstancePaths(instance, components(source))
    os.umask(0o077)
    os.mkdir(instance, 0o700)
    config = require_private_directory(instance / "config", create=True)
    write_private_file(config, "extensions.json", json.dumps(configuration).encode())
    write_private_file(config, "owner-token", OWNER_TOKEN.encode())
    initialize_installation(paths, prepared)
    created = initialize.seed_instance(paths, source, selection, "Bench Owner")
    provision_private_roots(paths)
    initialize.provision_history_repository(paths.operations)
    initialize._make_private(instance)
    (config / "bench.json").write_text(json.dumps(created, indent=1))


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def _finish():
    """The assembled service owns background threads, so the process is ended rather than returned from."""
    sys.stdout.flush()
    os._exit(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for option in ("--source", "--instance"):
        parser.add_argument(option, required=True, type=Path)
    parser.add_argument("--code", type=Path)
    parser.add_argument("--n", type=int, default=150)
    parser.add_argument("--threads", type=int, default=0)
    parser.add_argument("--discover", type=int, default=0)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    source, instance = args.source.resolve(), args.instance.resolve()
    for root in (source, args.code.resolve() if args.code else None):
        if root is not None:  # the --code checkout is put in front of the export
            sys.path[:0] = [str(root / package) for package in PACKAGES]
    logging.basicConfig(level=logging.ERROR)
    if not instance.exists():
        seed(source, instance)

    from qorqut.extensions import installed_selection
    from qorqut.instance_paths import InstancePaths
    from qorqut.service.main import assemble
    from qorqut.transport.auth import AuthenticatedPrincipal
    from qorqut.transport.mcp import MCPTransport, RegisteredAgentCaller
    from qorqut_operations.contracts import InvocationOptions, Principal
    created = json.loads((instance / "config" / "bench.json").read_text())
    app = assemble(source, paths=InstancePaths(instance, components(source)), origins=["http://127.0.0.1:1"],
                   endpoint="http://127.0.0.1:1/mcp", bootstrap_token=OWNER_TOKEN, nightly_maintenance=None,
                   capture_transcripts=False, extensions=installed_selection({"extensions": []}))
    runtime = app.state.runtime
    caller = RegisteredAgentCaller(runtime, None)
    actor = AuthenticatedPrincipal(Principal(created["agents"]["ordubashy"], "agent"))

    def clock():
        return time.perf_counter(), time.thread_time()

    def since(start, end):
        return (end[0] - start[0]) * 1e3, (end[1] - start[1]) * 1e3

    if args.discover:
        transport = MCPTransport(runtime, None, None, caller=caller)
        transport._discover_tools(actor)
        samples = []
        for _ in range(args.discover):
            start = clock()
            tools = transport._discover_tools(actor)
            samples.append(since(start, clock()))
        wall, cpu = (statistics.median(column) for column in zip(*samples))
        print(f"tools/list: {len(tools)} tools, wall p50 {wall:.1f} ms, cpu p50 {cpu:.1f} ms")
        _finish()

    def call(operation, arguments, into):
        invocation = InvocationOptions()
        start = clock()
        context = caller.invocation_context(actor, canonical_name=operation, options=invocation)
        configured = clock()
        result = runtime.application.invoke(context, operation, arguments, invocation)
        done = clock()
        into.append((operation, *since(start, configured), *since(configured, done), result.status))

    records = []

    def run(count):
        for index in range(count):
            call(*OPERATIONS[index % len(OPERATIONS)], records)

    for operation, arguments in OPERATIONS:  # warm the caches a long-running service already has
        for _ in range(2):
            call(operation, arguments, [])
    started = time.perf_counter()
    if args.threads:
        workers = [threading.Thread(target=run, args=(args.n // args.threads,)) for _ in range(args.threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
    else:
        run(args.n)
    elapsed = time.perf_counter() - started
    print(f"{len(records)} calls in {elapsed:.2f} s" + (f" on {args.threads} threads" if args.threads else ""))
    print(f"{'operation':22s} {'n':>4s} | configuration wall p50/p90, cpu p50 | execution wall p50/p90, cpu p50 (ms)")
    report = {}
    for name in [*(operation for operation, _ in OPERATIONS), "ALL"]:
        rows = [row for row in records if name in ("ALL", row[0])]
        if not rows:
            continue
        item = report[name] = {"n": len(rows), "non_ok": sum(row[5] != "ok" for row in rows)}
        line = f"{name:22s} {len(rows):4d}"
        for phase, column in (("configuration", 1), ("execution", 3)):
            wall = [row[column] for row in rows]
            figures = {f"{phase}_wall_p50": statistics.median(wall), f"{phase}_wall_p90": percentile(wall, 0.9),
                       f"{phase}_cpu_p50": statistics.median(row[column + 1] for row in rows)}
            item.update(figures)
            line += " | " + " ".join(f"{value:8.2f}" for value in figures.values())
        print(line)
    if args.json:
        args.json.write_text(json.dumps(report, indent=1))
    _finish()


if __name__ == "__main__":
    main()
