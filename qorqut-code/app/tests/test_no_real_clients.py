"""The guard against real Claude and Codex clients (``no_real_clients``), and the line that loads it in every test file.

The guard test runs a child process in a hostile environment, with a decoy client in every place the service looks, and
lets it build and start the service. Without the guard the same child starts a decoy; with it, none is started. Only the
decoys can be reached: they come first wherever a client is looked up.
"""
import ast
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
import instance_template

TESTS = Path(__file__).resolve().parent
REPOSITORY = TESTS.parents[2]

CHILD = """
import json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
mode, system, repository, commit, result = sys.argv[1:]
import qorqut.connectors
qorqut.connectors.SYSTEM_PATH = (system,)  # the decoys stand in for the computer's system folders
if mode == "guarded":
    import no_real_clients
import instance_template
from qorqut import account, agent_cli_install, agent_cli_launch, connectors
from qorqut.bootstrap import preparation
from qorqut.service.runtime import build_runtime

with tempfile.TemporaryDirectory() as folder:
    export = Path(folder) / "export"
    paths, _ = instance_template.seeded_instance(Path(folder) / "instance", export, repository=Path(repository),
                                                commit=commit)
    runtime = build_runtime(export, paths=paths)
    runtime.start()
    try:
        for provider in ("claude", "codex"):
            agent_cli_launch.locate(provider)
            agent_cli_install.resolve(provider, connectors._probe_environment())
            # A search path without the client: the service adds the system folders and HOME/.local/bin.
            bare = connectors._probe_environment({"PATH": "", "HOME": os.environ["HOME"]})
            found = shutil.which(provider, path=bare["PATH"])
            if found:
                subprocess.run([found, "--version"], capture_output=True)
        preparation.installed_versions()
        Path(result).write_text(json.dumps({"account": account.api_base(), "default": account.DEFAULT_API,
                                            "environment": dict(os.environ)}))
    finally:
        runtime.stop()
"""


def decoys(folder, place, record):
    """A decoy for each client in ``folder``: it reports a valid version and records each start."""
    folder.mkdir(parents=True, exist_ok=True)
    programs = {}
    for name in ("claude", "codex"):
        program = folder / name
        program.write_text(f'#!/bin/sh\necho "{place} {name} $*" >> {shlex.quote(str(record))}\n'
                           '[ "$1" = --version ] && echo "999.0.0" && exit 0\nexit 1\n')
        program.chmod(0o700)
        programs[name] = str(program)
    return programs


def bundle_tools(native):
    """What the service takes from ``QORQUT_NATIVE_ROOT`` to start: the system's git and a browser that only fails."""
    git = shutil.which("git")
    helpers = subprocess.run([git, "--exec-path"], capture_output=True, text=True, check=True).stdout.strip()
    (native / "lib").mkdir()
    (native / "share" / "git-core" / "templates").mkdir(parents=True)
    (native / "bin" / "git").symlink_to(git)
    (native / "lib" / "git-core").symlink_to(helpers)
    (native / "bin" / "chrome").write_text("#!/bin/sh\nexit 1\n")
    (native / "bin" / "chrome").chmod(0o700)


@unittest.skipUnless(os.name == "posix", "the decoy clients are shell scripts")
class Guard(unittest.TestCase):
    def run_child(self, mode, commit):
        from qorqut import agent_cli_install

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        record = root / "started.txt"
        home, system = root / "home", root / "system"
        decoys(root / "on-path", "PATH", record)
        decoys(home / ".local" / "bin", "HOME/.local/bin", record)
        decoys(system, "system folders", record)
        explicit = decoys(root / "explicit", "QORQUT_<CLIENT>_EXECUTABLE", record)
        decoys(root / "native" / "bin", "QORQUT_NATIVE_ROOT", record)
        bundle_tools(root / "native")
        decoys(root / "user", "QORQUT_NATIVE_USER_ENV", record)
        marked = decoys(root / "marked", "QORQBOT_MANAGED_<CLIENT>", record)
        installation = root / "installation"
        for name in ("claude", "codex"):
            managed = Path(agent_cli_install.managed_path(name, installation))
            decoys(managed.parent, "QORQUT_FOLDER_ROOT", record)
        (root / "tmp").mkdir()
        environment = {
            "PATH": os.pathsep.join([str(root / "on-path"), "/usr/bin", "/bin"]),
            "HOME": str(home), "TMPDIR": str(root / "tmp"), "LANG": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join(item for item in sys.path if item), "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_CACHE_HOME": str(instance_template.cache_root().parent),
            "CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex"), "CLAUDECODE": "1",
            "ANTHROPIC_API_KEY": str(root / "key"), "OPENAI_API_KEY": str(root / "key"),
            "QORQUT_CLAUDE_EXECUTABLE": explicit["claude"], "QORQUT_CODEX_EXECUTABLE": explicit["codex"],
            "QORQBOT_MANAGED_CLAUDE": marked["claude"], "QORQBOT_MANAGED_CODEX": marked["codex"],
            "QORQUT_FOLDER_ROOT": str(installation), "QORQUT_NATIVE_ROOT": str(root / "native"),
            "QORQUT_NATIVE_USER_ENV": json.dumps({"PATH": str(root / "user"), "HOME": str(home)}),
            # No request leaves this computer, with or without the guard.
            "QORQBOT_ACCOUNT": "off", "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
        }
        result = root / "result.json"
        done = subprocess.run(
            [sys.executable, "-B", "-c", CHILD, mode, str(system), str(REPOSITORY), commit, str(result)],
            cwd=root, env=environment, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-4000:])
        started = record.read_text().splitlines() if record.exists() else []
        return started, json.loads(result.read_text()), str(root)

    def test_no_decoy_is_started_and_the_account_service_is_not_reachable(self):
        try:
            commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], capture_output=True,
                                    text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("needs a Git checkout of the repository")

        with self.subTest("control: without the guard a decoy is started"):
            started, seen, _ = self.run_child("control", commit)
            self.assertTrue(started)
            self.assertEqual(seen["account"], seen["default"])

        started, seen, root = self.run_child("guarded", commit)
        self.assertEqual(started, [])
        self.assertEqual(seen["account"], "http://127.0.0.1:9")
        environment = seen["environment"]
        for name in ("CLAUDECODE", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "QORQUT_CLAUDE_EXECUTABLE",
                     "QORQUT_CODEX_EXECUTABLE", "QORQUT_FOLDER_ROOT", "QORQUT_NATIVE_ROOT", "QORQUT_NATIVE_USER_ENV",
                     "QORQBOT_MANAGED_CLAUDE", "QORQBOT_MANAGED_CODEX"):
            self.assertNotIn(name, environment)
        for name in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            self.assertFalse(environment[name].startswith(root + os.sep + "home"), name)
            self.assertIn("no-real-clients-", environment[name], name)


# ------------------------------------------------------------------------ the import line

BUILDERS = {"build_runtime", "compose_runtime", "assemble"}
GUARD = "no_real_clients"


def _imported(node):
    if isinstance(node, ast.ImportFrom):
        return [(node.module or "").split(".")[0]]
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    return []


def _is_product(name):
    return name.startswith("qorqut")


def _builds(text, tree):
    """The module's own code names a builder of the service, or starts it as a process."""
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            used |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif isinstance(node, ast.Name):
            used.add(node.id)
    named = any(isinstance(node, ast.Constant) and node.value in ("qorqut.service", "qorqut.service.main")
                for node in ast.walk(tree))
    return bool(used & BUILDERS) or (named and ("Popen" in text or "subprocess" in text))


def unguarded(folder):
    """The files of a test folder that can build the service and do not load the guard in time.

    A module that builds it in its own code imports the guard before every product import. A test file that builds it
    through a helper reaches such a line through its imports."""
    texts = {path.stem: path.read_text(encoding="utf-8") for path in Path(folder).glob("*.py") if path.stem != GUARD}
    trees = {name: ast.parse(text) for name, text in texts.items()}
    imports = {name: {module for node in ast.walk(tree) for module in _imported(node)} for name, tree in trees.items()}

    def closure(name):
        seen, todo = set(), [name]
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo += [module for module in imports[current] if module in texts]
        return seen

    def related(name):
        return _is_product(name) or (name in texts and any(map(_is_product, set().union(
            *(imports[module] for module in closure(name))))))

    def guard_first(tree):
        for statement in tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for node in ast.walk(statement):
                for module in _imported(node):
                    if module == GUARD:
                        return True
                    if related(module):
                        return False
        return False

    builders = {name for name in texts if _builds(texts[name], trees[name])}
    late = {name for name in builders if not guard_first(trees[name])}
    for name in texts:
        if name.startswith("test_") and closure(name) & builders and not any(GUARD in imports[m] for m in closure(name)):
            late.add(name)
    return sorted(late)


class ImportLine(unittest.TestCase):
    def test_every_test_file_that_can_build_the_service_loads_the_guard(self):
        self.assertEqual(unguarded(TESTS), [], "import no_real_clients before the first product import")

    def test_a_file_without_the_line_is_reported(self):
        build = "from qorqut.service.runtime import build_runtime\n"
        files = {
            "test_planted.py": build,
            "test_late.py": build + "import no_real_clients\n",
            "test_guarded.py": "import no_real_clients\n" + build,
            "helper.py": build,
            "test_through_helper.py": "import helper\n",
            "test_process.py": "import subprocess\nsubprocess.Popen(['python', '-m', 'qorqut.service'])\n",
            "test_plain.py": "import qorqut.account\n",
        }
        with tempfile.TemporaryDirectory() as folder:
            for name, source in files.items():
                (Path(folder) / name).write_text(source)
            self.assertEqual(unguarded(folder),
                             ["helper", "test_late", "test_planted", "test_process", "test_through_helper"])


if __name__ == "__main__":
    unittest.main()
