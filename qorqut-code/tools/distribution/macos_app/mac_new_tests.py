#!/usr/bin/env python3
"""Run the tests of the managed-agent work on a Mac, one module at a time, so one failing module never hides the others.

    python3 mac_new_tests.py --python <runtime python> --repository <checkout> --output <folder> [--no-isolate]

Each Python module runs in its own process with ``-I -B -m unittest discover -s <tests> -p <module>.py -v`` and its own log
(``<output>/tests/<module>.log``); the dashboard files run with ``node --test``. ``summary.json`` and ``summary.md`` in the output
folder list, per module: tests run, failures, errors, skips with their reasons. The exit status is 1 when a module failed,
could not be run, or ran nothing (every test skipped). A skip with an explicit reason is reported and does not fail the run.

The managed host tests start real host processes that load ``test_managed_host:FakeSession``; the host takes its import path from
the PYTHONPATH of this process (``-I`` makes the test process itself ignore it), so the tests folder is put there.
"""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

APP_MODULES = tuple('test_' + name for name in (
    'agent_cli_install', 'agent_cli_sign_in', 'agent_cli_launch', 'owner_settings', 'agent_clients_route',
    'managed_claude_driver', 'managed_host', 'managed_host_process', 'managed_protocol', 'managed_manager',
    'managed_adapter', 'managed_session_binding', 'managed_chat_send', 'managed_http', 'managed_end_to_end',
    'managed_end_to_end_close'))
DISTRIBUTION_MODULES = ('test_native_launch_agent_clis',)
DASHBOARD_FILES = ('agent-clients.test.js', 'chat-managed.test.js')
_TIMEOUT = 900  # seconds for one module


def _signal_group(process, number, ignored=ProcessLookupError):
    """False when the group could not be signalled."""
    try:
        os.killpg(process.pid, number)
    except ignored:
        return False
    return True


def run(command, log, *, cwd, env, timeout):
    """(exit code or None after a timeout, seconds, timed_out); all output goes to log."""
    started, code, timed_out = time.monotonic(), None, False
    with open(log, 'wb') as sink:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=sink,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            for number in (signal.SIGTERM, signal.SIGKILL):
                if not _signal_group(process, number):
                    break
                try:
                    process.wait(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    pass
    # Whatever the test process left in its group.
    _signal_group(process, signal.SIGKILL, (ProcessLookupError, PermissionError))
    return code, round(time.monotonic() - started, 1), timed_out


def unittest_summary(text):
    ran = re.search(r'(?m)^Ran (\d+) tests? in ([0-9.]+)s', text)
    result = re.search(r'(?m)^(OK|FAILED)(?: \(([^)]*)\))?\s*$', text)
    outcome, listed = result.groups('') if result else ('NO RESULT', '')
    counts = dict(part.strip().split('=') for part in listed.split(',') if '=' in part)
    # The second form is for a test with a docstring: its name stands on the line above the docstring's.
    skips = {match['name'].strip(): match['reason']
             for name in (r'^(?P<name>.+?)', r'^(?P<name>test\S* \(.+\))\n.*')
             for match in re.finditer('(?m)' + name + r" \.\.\. skipped '(?P<reason>.*)'\s*$", text)}
    return {'tests': int(ran[1]) if ran else 0, 'seconds': float(ran[2]) if ran else None, 'outcome': outcome,
            **{key: int(counts.get(key, 0)) for key in ('failures', 'errors', 'skipped')},
            'problems': sorted({f'{kind}: {name}' for kind, name in re.findall(r'(?m)^(FAIL|ERROR): (.+)$', text)}),
            'skips': skips}


def _python_module(module, tests, options, env, output):
    log = output / 'tests' / f'{module}.log'
    command = [options.python, *([] if options.no_isolate else ['-I']), '-B', '-m', 'unittest', 'discover',
               '-s', str(tests), '-p', module + '.py', '-v']
    code, seconds, timed_out = run(command, log, cwd=options.repository, env=env, timeout=_TIMEOUT)
    summary = unittest_summary(log.read_text(errors='replace'))
    ran, skipped = summary['tests'], summary['skipped']
    reason = (f'did not finish in {_TIMEOUT} seconds' if timed_out
              else 'no tests ran (the module could not be imported?)' if ran == 0
              else 'every test was skipped' if ran == skipped else None)
    failed = reason or code != 0 or summary['outcome'] != 'OK'
    summary |= {'module': module, 'exit_code': code, 'wall_seconds': seconds, 'timed_out': timed_out,
                'log': str(log.relative_to(output)), 'status': 'fail' if failed else 'pass'}
    if reason:
        summary['reason'] = reason
    return summary


def _dashboard(node, dashboard, output):
    log = output / 'tests' / 'dashboard-node-tests.log'
    command = [node, '--test', *(str(dashboard / 'tests' / name) for name in DASHBOARD_FILES)]
    code, seconds, timed_out = run(command, log, cwd=dashboard, env=dict(os.environ), timeout=_TIMEOUT)
    text = log.read_text(errors='replace')
    totals = {}
    for key in ('tests', 'pass', 'fail', 'skipped'):
        found = re.search(rf'(?m)^(?:#|ℹ) {key} (\d+)', text)
        totals[key] = int(found[1]) if found else None
    tests, failures, skipped = (totals[key] or 0 for key in ('tests', 'fail', 'skipped'))
    bad = timed_out or code != 0 or not tests or failures or totals['pass'] != tests - skipped
    return {'module': 'dashboard: ' + ', '.join(DASHBOARD_FILES), 'exit_code': code, 'wall_seconds': seconds,
            'timed_out': timed_out, 'tests': tests, 'failures': failures, 'errors': 0, 'skipped': skipped,
            'outcome': 'FAILED' if bad else 'OK', 'problems': sorted(set(re.findall(r'(?m)^not ok \d+ - (.+)$', text))),
            'skips': {}, 'log': str(log.relative_to(output)), 'status': 'fail' if bad else 'pass'}


def markdown(summaries, machine):
    lines = ['# Tests of the managed-agent work on ' + machine, '',
             '| module | status | tests | failed | errors | skipped | seconds |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: |']
    columns = ('module', 'status', 'tests', 'failures', 'errors', 'skipped')
    lines += ['| ' + ' | '.join([*(str(item[key]) for key in columns), str(item.get('wall_seconds'))]) + ' |'
              for item in summaries]
    for item in summaries:
        if item['status'] != 'pass' or item['skips']:
            lines += ['', f"## {item['module']}",
                      *(['Reason: ' + item['reason']] if item.get('reason') else []),
                      *(f'- {problem}' for problem in item['problems']),
                      *(f'- skipped {name}: {reason}' for name, reason in sorted(item['skips'].items()))]
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', required=True, help="the Python that runs the tests (the runtime's own)")
    parser.add_argument('--repository', required=True, type=Path,
                        help='the checkout (its qorqut-code folder holds app/tests)')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--node', default='node')
    parser.add_argument('--no-isolate', action='store_true',
                        help='run without -I (a Python that finds qorqut through PYTHONPATH)')
    parser.add_argument('--only', nargs='*', help='run only these modules (a dry run)')
    options = parser.parse_args()
    options.repository = options.repository.resolve()
    output = options.output.resolve()
    (output / 'tests').mkdir(parents=True, exist_ok=True)
    code = options.repository / 'qorqut-code'
    app_tests = code / 'app/tests'
    env = dict(os.environ)
    path = [app_tests]
    if options.no_isolate:  # a development checkout: the packages are found through their source folders
        path += [code / 'app', code / 'qorqut-operations', code / 'qorqut-context',
                 options.repository / 'qorqut-agentic/src', options.repository / 'qorqut-system/src']
    if env.get('PYTHONPATH'):
        path.append(env['PYTHONPATH'])
    # The managed host processes that tests start import a test module by this path.
    env['PYTHONPATH'] = os.pathsep.join(map(str, path))

    summaries = []

    def report(label, summary, extra=''):
        summaries.append(summary)
        print(f"{label}: {summary['status']} ({summary['tests']} tests{extra})", flush=True)

    def wanted(names):
        return [name for name in names if not options.only or name in options.only]

    for module in wanted(APP_MODULES):
        print('::group::' + module, flush=True)
        summary = _python_module(module, app_tests, options, env, output)
        report(module, summary, f", {summary['seconds']}s")
        print('::endgroup::', flush=True)
    for module in wanted(DISTRIBUTION_MODULES):
        report(module, _python_module(module, code / 'tools/distribution/tests', options, env, output))
    if wanted(['dashboard']):
        report('dashboard', _dashboard(options.node, code / 'dashboard', output))
    (output / 'summary.json').write_text(json.dumps(summaries, indent=2) + '\n')
    text = markdown(summaries, f'{sys.platform} {os.uname().machine}')
    (output / 'summary.md').write_text(text)
    print(text)
    failed = [item['module'] for item in summaries if item['status'] != 'pass']
    if failed:
        print('FAILED MODULES: ' + ', '.join(failed), flush=True)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
