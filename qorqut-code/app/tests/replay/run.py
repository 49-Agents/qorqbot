"""Run every replay scenario, one at a time, and print each one's status and the metrics table.

    python3 qorqut-code/app/tests/replay/run.py [--metrics PATH] [word ...]

The command re-executes itself in the shared test virtualenv (``qorqut-code/tools/test_env.py``) when the current
interpreter cannot import the app's dependencies, then runs the scenarios one at a time, each against its own freshly
seeded installation, and writes the metrics JSON next to a printed markdown table. One scenario at a time, on purpose.

A checkout that cannot host a seeded installation (no Git, no export templates) is a skip: the command says so and
exits 0. A scenario that fails under its own expectation exits 1.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile

REPOSITORY = Path(__file__).resolve().parents[4]
REPLAY = Path(__file__).resolve().parent
TESTS = REPLAY.parent


def _reexec():
    """Run this file again in the shared test virtualenv when the app's dependencies are not importable here."""
    try:
        import mcp  # noqa: F401  the transport the harness drives
        import qorqut_operations  # noqa: F401  first-party code: a host python may have mcp but not the sources
        return
    except ImportError:
        pass
    tools = REPOSITORY / "qorqut-code" / "tools"
    sys.path.insert(0, str(tools))
    try:
        from test_env import default_venv, source_paths, venv_python
    except ImportError:
        return
    python = venv_python(default_venv())
    if not python.is_file():
        return
    paths = os.pathsep.join(str(part) for part in source_paths(REPOSITORY))
    environment = dict(os.environ, PYTHONPATH=paths)
    os.execve(str(python), [str(python), str(Path(__file__).resolve()), *sys.argv[1:]], environment)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the offline replay scenarios and print their metrics.")
    parser.add_argument("scenario", nargs="*", help="only the scenarios whose key contains one of these words")
    parser.add_argument("--jobs", type=int, default=1, help="ignored: the harness runs one scenario at a time")
    parser.add_argument("--metrics", type=Path, default=Path(tempfile.gettempdir()) / "qorqut-replay-metrics.json",
                        help="where the metrics JSON is written")
    options = parser.parse_args(argv)
    _reexec()
    sys.path.insert(0, str(TESTS))
    from replay import checks, driver, metrics, scenarios as catalogue

    try:
        installation = driver.start()
    except driver.DriverUnavailable as missing:
        print(f"skip: this checkout cannot host a seeded installation: {missing}")
        return 0
    chosen = catalogue.scenarios(installation.created)
    installation.close()
    if options.scenario:
        chosen = [scenario for scenario in chosen if any(word in scenario.key for word in options.scenario)]
    rows = []
    failed = 0
    for scenario in chosen:
        # Each scenario gets its own seeded installation: its fake state is what it declares, not what earlier
        # scenarios left behind, so any scenario can be run alone or twice.
        try:
            installation = driver.start()
        except driver.DriverUnavailable as missing:
            print(f"{scenario.key}: skip: this checkout cannot host a seeded installation: {missing}")
            continue
        try:
            trace = driver.run(scenario, installation)
        finally:
            installation.close()
        outcome = checks.outcome_for(scenario, trace)
        row = metrics.measure(scenario, trace, outcome)
        rows.append(row)
        failed += 1 if outcome.failed else 0
        print(f"{scenario.key}: {row['status']}")
        for failure in outcome.failures:
            print(f"  {failure}")
        if outcome.pending:
            print(f"  neither pass nor fail; the run is recorded")
    if rows:
        options.metrics.write_text(metrics.as_json(rows), encoding="utf-8")
        print()
        print(metrics.as_markdown(rows))
        print(f"metrics: {options.metrics}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
