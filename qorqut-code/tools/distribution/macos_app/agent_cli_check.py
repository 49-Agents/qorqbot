#!/usr/bin/env python3
"""A real download of Claude Code and Codex on this machine, and what the machine does with them. No account is used.

    <runtime python> -I agent_cli_check.py --output FOLDER [--root FOLDER_ROOT] [--providers claude codex]

Run with the runtime's own Python (the one the packaged app ships; it has ``qorqut`` installed) so the code under test is the
code the app runs. ``--root`` is the throwaway Qorqbot folder (``QORQUT_FOLDER_ROOT``) the copies are installed into; the managed
host check (``managed_host_check.py``) reuses it, so the second download is not repeated.

For each provider: ``agent_cli_install.start_download`` and its status transitions with timing; the installed files and the
``<provider>-current`` link; ``--version`` of the real binary by both paths; ``managed_launch()``; what the system says about the
binary (``codesign``, ``xattr``, ``spctl``, and a copy that carries the quarantine attribute a browser download would have); the
environment a session is given (our folders on PATH, the markers); and the
process name of a running copy started through the link, as the app's own check (``process_info.name``) reads it. Then the
signed-out status calls (``agent_cli_sign_in.claude_status`` / ``codex_status``), with every command they ran, how long each took
and what it returned. Nothing signs in, nothing calls a model, nothing reads a secret: the Keychain read prints its value only
when the item exists, and its output is never recorded, only its length.

``agent-cli-check.json`` and ``agent-cli-check.txt`` go to the output folder (written as the run goes, so a crash keeps what was
seen). Exit status 1 when a check marked required failed; the system's verdicts about signing and quarantine are recorded, not judged.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

PROVIDERS = ["claude", "codex"]
LONG_RUNNING = {"claude": ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
                "codex": ["-c", "check_for_update_on_startup=false", "app-server"]}


class Report:
    def __init__(self, output: Path):
        self.output, self.data, self.failed = output, {"checks": [], "sections": {}}, False
        output.mkdir(parents=True, exist_ok=True)
        self.text = open(output / "agent-cli-check.txt", "w", buffering=1)
        self.started = time.monotonic()

    def say(self, line=""):
        stamp = f"[{time.monotonic() - self.started:7.1f}s] "
        print(stamp + line, flush=True)
        self.text.write(stamp + line + "\n")

    def section(self, name, value):
        self.data["sections"][name] = value
        self.flush()

    def check(self, name, ok, detail="", required=True):
        self.data["checks"].append({"name": name, "ok": bool(ok), "required": required, "detail": detail})
        self.say(("PASS " if ok else ("FAIL " if required else "NOTE ")) + name + (": " + str(detail) if detail else ""))
        if required and not ok:
            self.failed = True
        self.flush()

    def flush(self):
        (self.output / "agent-cli-check.json").write_text(json.dumps(self.data, indent=2, default=str) + "\n")


def _error(error):
    return f"{type(error).__name__}: {error}"


def _or_error(call):
    try:
        return call()
    except Exception as error:
        return _error(error)


def _run(command, timeout=60, env=None, keep_output=True):
    """Never raises; output is cut to 4000 characters, or only its length is kept."""
    started = time.monotonic()
    entry = {"command": [str(part) for part in command]}
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=env)
        entry.update(returncode=done.returncode)
        if keep_output:
            entry.update(stdout=(done.stdout or "")[-4000:], stderr=(done.stderr or "")[-4000:])
        else:
            entry.update(stdout_length=len(done.stdout or ""), stderr_length=len(done.stderr or ""))
    except subprocess.TimeoutExpired as error:
        partial = (error.stdout or "")[-1000:]
        entry.update(timed_out=True, returncode=None,
                     stdout=partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial)
    except OSError as error:
        entry.update(error=_error(error), returncode=None)
    entry["seconds"] = round(time.monotonic() - started, 2)
    return entry


def _output(entry, key="stdout"):
    return (entry.get(key) or "").strip()


def _tree(path):
    """(file count, bytes, the first 60 entries) of an installed folder."""
    entries, count, total = [], 0, 0
    for base, folders, files in os.walk(path):
        folders.sort()
        for name in sorted(files):
            full = Path(base) / name
            try:
                info = full.lstat()
            except OSError:
                continue
            count += 1
            total += info.st_size
            if len(entries) < 60:
                entries.append({"path": str(full.relative_to(path)), "bytes": info.st_size,
                                "mode": oct(info.st_mode & 0o7777),
                                "link": os.readlink(full) if full.is_symlink() else None})
    return count, total, entries


def _environment(install, provider):
    return {**os.environ, **install.launch_environment(provider)}


def _download(report, install, provider, limit):
    started = time.monotonic()
    transitions, last = [], None

    def note(status):
        nonlocal last
        progress = status.get("progress")
        key = (status["phase"], None if progress is None else progress // 10)
        if key != last:
            last = key
            transitions.append({"t": round(time.monotonic() - started, 1),
                                **{k: status.get(k) for k in ("phase", "progress", "message")}})

    note(install.status(provider, describe=False))
    first = final = install.start_download(provider)
    note(first)
    while time.monotonic() - started < limit:
        final = install.status(provider, describe=False)
        note(final)
        if final["phase"] in ("ready", "error", "unsupported"):
            break
        time.sleep(0.5)
    seconds = round(time.monotonic() - started, 1)
    report.say(f"{provider}: {final['phase']} after {seconds}s "
               + "; ".join(f"{t['t']}s {t['phase']} {t['progress']}" for t in transitions))
    report.check(f"{provider}: the download reaches ready", final["phase"] == "ready",
                 f"{final['phase']} {final.get('message') or ''} ({seconds}s)")
    return {"first_status": first, "final_status": final, "transitions": transitions, "seconds": seconds}


def _installed_files(report, install, provider, root):
    directory = install.install_directory(provider, root)
    count, total, entries = _tree(directory)
    link = install.current_directory(provider, root)
    linked = os.path.islink(link)
    info = {"install_directory": str(directory), "file_count": count, "bytes": total, "entries": entries,
            "managed_path": str(install.managed_path(provider, root)),
            "stable_path": str(install.stable_path(provider, root)),
            "current_is_link": linked, "current_target": os.readlink(link) if linked else None,
            "current_reaches_program": install._current_is(provider, root)}
    report.say(f"{provider}: {count} files, {total // 2**20} MB in {directory}; "
               f"link {link.name} -> {info['current_target']}")
    report.check(f"{provider}: the -current link names the installed folder and reaches the program",
                 linked and info["current_target"] == directory.name and info["current_reaches_program"],
                 info["current_target"])
    return info


def _versions(report, install, provider, root):
    expected = install.VERSION_OUTPUT[provider].format(version=install.VERSIONS[provider])
    env = _environment(install, provider)
    found = {}
    for label, path in (("managed", install.managed_path(provider, root)),
                        ("stable", install.stable_path(provider, root))):
        entry = found[label] = _run([str(path), *install.launch_arguments(provider), "--version"], timeout=90, env=env)
        report.say(f"{provider} --version via {label} path: rc={entry.get('returncode')} {entry.get('seconds')}s "
                   f"{_output(entry)!r}")
        report.check(f"{provider}: --version through the {label} path prints {expected!r}",
                     entry.get("returncode") == 0 and expected in (entry.get("stdout") or ""),
                     f"rc={entry.get('returncode')} out={_output(entry)!r} err={_output(entry, 'stderr')[:200]!r}")
    return found


def _launch_results(report, install, launch, provider, root):
    found = install.managed_launch(provider)
    stable = str(install.stable_path(provider, root))
    report.say(f"{provider}: managed_launch() = {json.dumps(found)}")
    report.check(f"{provider}: managed_launch() selects our copy by its stable path",
                 bool(found) and found["source"] == "managed" and found["path"] == stable
                 and found["bin_dir"] == os.path.dirname(stable), json.dumps(found))
    return {"managed_launch": found, "resolve": install.resolve(provider), "launch_managed": launch.managed(provider)}


def _system_verdicts(report, install, provider, root):
    """What the system says about the binary: recorded, never judged."""
    program = str(install.managed_path(provider, root))
    directory = install.install_directory(provider, root)
    mac = sys.platform == "darwin"
    result = {"darwin": mac}
    commands = {"file": ["/usr/bin/file", program]}
    if mac:
        commands |= {
            "lipo_archs": ["/usr/bin/lipo", "-archs", program],
            "codesign_display": ["/usr/bin/codesign", "-dv", "--verbose=4", program],
            "codesign_requirement": ["/usr/bin/codesign", "-dr", "-", program],
            "codesign_verify_strict": ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", program],
            "xattr_list_program": ["/usr/bin/xattr", "-l", program],
            "spctl_assess_execute": ["/usr/sbin/spctl", "--assess", "--type", "execute", "-vv", program],
        }
    for label, command in commands.items():
        entry = result[label] = _run(command)
        report.say(f"{provider} {label}: rc={entry.get('returncode')} "
                   f"{(entry.get('stdout') or entry.get('stderr') or '').strip()[:300]!r}")
    if mac:
        recursive = _run(["/usr/bin/xattr", "-lr", str(directory)], timeout=120)
        lines = [line for line in (recursive.get("stdout") or "").splitlines() if line.strip()]
        result["xattr_whole_folder"] = {"returncode": recursive.get("returncode"), "lines": len(lines),
                                        "first": lines[:20]}
        report.say(f"{provider} xattr -lr of the whole folder: {len(lines)} attribute lines {lines[:3]}")
        quarantined = any("com.apple.quarantine" in line for line in lines)
        result["downloaded_files_are_quarantined"] = quarantined
        report.check(f"{provider}: files written by Qorqbot's own download carry no quarantine mark",
                     not quarantined, "a quarantine attribute was found" if quarantined else "none", required=False)
    return result


def _quarantined_copy(report, install, provider, root, work):
    """Run a copy carrying the quarantine attribute a browser download would have."""
    if sys.platform != "darwin":
        return {"skipped": "not macOS"}
    copy = work / f"{provider}-quarantined"
    shutil.copytree(install.install_directory(provider, root), copy, symlinks=True)
    program = str(copy / install._ENTRY[provider])
    value = "0083;%x;Safari;%s" % (int(time.time()), str(uuid.uuid4()).upper())
    marked = _run(["/usr/bin/xattr", "-w", "com.apple.quarantine", value, program])
    listed = _run(["/usr/bin/xattr", "-l", program])
    assessed = _run(["/usr/sbin/spctl", "--assess", "--type", "execute", "-vv", program])
    ran = _run([program, *install.launch_arguments(provider), "--version"], env=_environment(install, provider))
    out = {"attribute_written": marked, "attribute_listed": listed, "spctl_assess_execute": assessed,
           "run_version": ran}
    report.say(f"{provider} quarantined copy: spctl rc={assessed.get('returncode')} "
               f"{(assessed.get('stderr') or assessed.get('stdout') or '').strip()[:200]!r}; "
               f"--version rc={ran.get('returncode')} timed_out={ran.get('timed_out', False)} "
               f"{_output(ran)!r} {ran.get('seconds')}s")
    report.check(f"{provider}: a copy carrying the browser's quarantine mark still runs --version without a prompt",
                 ran.get("returncode") == 0 and not ran.get("timed_out"),
                 f"rc={ran.get('returncode')} timed_out={ran.get('timed_out', False)}", required=False)
    shutil.rmtree(copy, ignore_errors=True)
    return out


def _session_environment(report, install, launch, root):
    markers = {"QORQBOT_MANAGED_CLAUDE": str(install.stable_path("claude", root)),
               "QORQBOT_MANAGED_CODEX": str(install.stable_path("codex", root))}
    sample = launch.session_environment({"PATH": "/usr/bin:/bin"}, dict(os.environ))
    given = {"PATH": sample.get("PATH"), **{k: sample.get(k) for k in markers}}
    report.check("session_environment puts the stable paths in the markers",
                 all(sample.get(k) == v for k, v in markers.items()), json.dumps(given))
    return {"session_environment": given}


def _process_names(report, install, root, work):
    """The name the app's own process check reads for a running copy started through each path."""
    from qorqut import process_info
    try:
        from qorqut.bootstrap import native_binding
        accepted = {"claude": sorted(native_binding.HEADLESS["claude-code"]),
                    "codex": sorted(native_binding.HEADLESS["codex"])}
    except Exception as error:
        accepted = {"error": _error(error)}
    result = {"accepted_names": accepted}
    home = work / "name-home"
    home.mkdir(exist_ok=True)

    def psutil_name(pid):
        import psutil
        return psutil.Process(pid).name()

    for provider in PROVIDERS:
        for label, path in (("stable", install.stable_path(provider, root)),
                            ("managed", install.managed_path(provider, root))):
            env = {**_environment(install, provider), "HOME": str(home)}
            process = subprocess.Popen([str(path), *LONG_RUNNING[provider]], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, cwd=str(home),
                                       start_new_session=True)
            seen, entry = [], {"pid": process.pid}
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        entry["exited_early"] = process.returncode
                        break
                    name = _or_error(lambda: process_info.name(process.pid))
                    if not seen or seen[-1] != name:
                        seen.append(name)
                    if name == provider and time.monotonic() > deadline - 13:  # let the program settle for 2 seconds
                        break
                    time.sleep(0.2)
                for key, call in (
                        ("exe", lambda: str(process_info.exe(process.pid))),
                        ("cmdline", lambda: process_info.cmdline(process.pid)),
                        ("ps_comm", lambda: _run(["/bin/ps", "-o", "comm=", "-p", str(process.pid)])
                         .get("stdout", "").strip()),
                        ("psutil_name", lambda: psutil_name(process.pid))):
                    entry[key] = _or_error(call)
            finally:
                try:
                    os.killpg(process.pid, 9)  # the copy leads its own session
                except OSError:
                    pass
                try:
                    process.wait(10)
                except Exception:
                    pass
            entry["names_seen"] = seen
            entry["accepted_by_binding"] = bool(seen) and seen[-1] in accepted.get(provider, ())
            result[f"{provider} via {label}"] = entry
            report.say(f"process name, {provider} via {label} path: names over time {seen}; exe={entry.get('exe')} "
                       f"psutil={entry.get('psutil_name')} ps={entry.get('ps_comm')!r}")
            report.check(f"{provider} started through the {label} path reports process name {provider!r}",
                         bool(seen) and seen[-1] == provider and "exited_early" not in entry,
                         f"names {seen} {entry.get('exited_early', '')}")
    return result


def _signed_out_status(report, sign_in, root):
    """The status calls with no sign-in: which commands they run, how long they take, what they answer."""
    calls = []

    def recording(command, **options):
        started = time.monotonic()
        entry = {"command": [str(part) for part in command], "timeout": options.get("timeout")}
        try:
            done = subprocess.run(command, **options)
            entry.update(returncode=done.returncode)
            if "find-generic-password" in command and "-w" in command:  # a credential: keep only its size
                entry.update(stdout_length=len(done.stdout or ""))
            else:
                entry.update(stdout=(done.stdout or "")[-500:])
            entry.update(stderr=(done.stderr or "")[-300:])
            return done
        except subprocess.TimeoutExpired:
            entry["timed_out"] = True
            raise
        except OSError as error:
            entry["error"] = _error(error)
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - started, 2)
            calls.append(entry)

    environment = {**os.environ, "QORQUT_FOLDER_ROOT": str(root)}
    result = {}
    if sys.platform == "darwin":
        user = os.environ.get("USER") or ""
        result["security_default_keychain"] = _run(["/usr/bin/security", "default-keychain"])
        result["security_list_keychains"] = _run(["/usr/bin/security", "list-keychains"])
        raw = result["raw_keychain_read"] = _run(
            ["/usr/bin/security", "find-generic-password", "-a", user, "-w", "-s", "Claude Code-credentials"],
            timeout=30, keep_output=False)
        report.say(f"raw `security find-generic-password` for the Claude item: rc={raw.get('returncode')} "
                   f"{raw.get('seconds')}s timed_out={raw.get('timed_out', False)} "
                   f"stderr_length={raw.get('stderr_length')}; "
                   f"keychains: {_output(result['security_list_keychains'])!r}")
    for provider, function in (("claude", sign_in.claude_status), ("codex", sign_in.codex_status)):
        for attempt in ("first call", "second call"):
            calls.clear()
            started = time.monotonic()
            answer = error = None
            try:
                answer = function(environ=environment, run=recording)
            except Exception as problem:
                error = "".join(traceback.format_exception_only(type(problem), problem)).strip()
            seconds = round(time.monotonic() - started, 2)
            if isinstance(answer, dict):  # never keep an account's email or plan
                account = answer.get("account") or {}
                answer = {"signed_in": answer.get("signed_in"),
                          "method": account.get("method") if isinstance(account, dict) else None}
            result[f"{provider} {attempt}"] = {"seconds": seconds, "answer": answer, "error": error,
                                               "commands": list(calls)}
            report.say(f"{provider}_status ({attempt}): {answer} in {seconds}s; commands: " + "; ".join(
                f"{' '.join(c['command'][:3])} rc={c.get('returncode')} {c['seconds']}s"
                f"{' TIMEOUT' if c.get('timed_out') else ''}" for c in calls))
            if attempt == "first call":
                report.check(f"{provider}_status reports not signed in, without hanging or erroring",
                             error is None and answer is not None and answer.get("signed_in") is False
                             and seconds < 40, f"answer={answer} seconds={seconds} error={error}")
    return result


def _section(report, section, failure, step):
    try:
        report.section(section, step())
    except Exception:
        report.check(failure, False, traceback.format_exc()[-600:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--root", type=Path, help="the throwaway Qorqbot folder (created if missing)")
    parser.add_argument("--providers", nargs="+", default=PROVIDERS, choices=PROVIDERS)
    parser.add_argument("--download-timeout", type=int, default=900)
    args = parser.parse_args()
    report = Report(args.output.resolve())
    work = Path(tempfile.mkdtemp(prefix="qa-"))
    root = (args.root or Path(tempfile.mkdtemp(prefix="qr-"))).resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.environ["QORQUT_FOLDER_ROOT"] = str(root)
    for name in ("QORQUT_CLAUDE_EXECUTABLE", "QORQUT_CODEX_EXECUTABLE"):
        os.environ.pop(name, None)
    machine = {"platform": sys.platform, "machine": platform.machine(), "python": sys.version.split()[0],
               "mac_version": platform.mac_ver()[0], "root": str(root), "user": os.environ.get("USER"),
               "claude_on_path": shutil.which("claude"), "codex_on_path": shutil.which("codex")}
    report.section("machine", machine)
    report.say("machine: " + json.dumps(machine))
    try:
        from qorqut import agent_cli_install as install, agent_cli_launch as launch, agent_cli_sign_in as sign_in
    except Exception:
        report.check("the application's modules import", False, traceback.format_exc()[-600:])
        return 1
    report.check("the download target is known for this machine", install.target_name() is not None,
                 str(install.target_name()))
    downloads = {}
    for provider in args.providers:
        try:
            downloads[provider] = _download(report, install, provider, args.download_timeout)
        except Exception:
            report.check(f"{provider}: the download runs", False, traceback.format_exc()[-600:])
        report.section("downloads", downloads)
    for provider in args.providers:
        if not install.installed(provider, root):
            report.say(f"{provider}: not installed, the checks that need the binary are skipped")
            continue
        for label, step in (
                ("files", lambda: _installed_files(report, install, provider, root)),
                ("versions", lambda: _versions(report, install, provider, root)),
                ("launch", lambda: _launch_results(report, install, launch, provider, root)),
                ("system", lambda: _system_verdicts(report, install, provider, root)),
                ("quarantined_copy", lambda: _quarantined_copy(report, install, provider, root, work))):
            _section(report, f"{provider}.{label}", f"{provider}: {label}", step)
    if all(install.installed(provider, root) for provider in PROVIDERS):
        _section(report, "session_environment", "session_environment",
                 lambda: _session_environment(report, install, launch, root))
        _section(report, "process_names", "process_names", lambda: _process_names(report, install, root, work))
    _section(report, "signed_out_status", "signed-out status", lambda: _signed_out_status(report, sign_in, root))
    shutil.rmtree(work, ignore_errors=True)
    report.say("result: " + ("FAILED" if report.failed else "passed"))
    report.flush()
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
