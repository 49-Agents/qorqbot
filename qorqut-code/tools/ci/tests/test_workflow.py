"""The required jobs run every suite of the product, and the dashboard job cannot pass without its browser."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

REPOSITORY = Path(__file__).resolve().parents[4]
WORKFLOW = REPOSITORY / ".github/workflows/checks.yml"
spec = importlib.util.spec_from_file_location("changes", Path(__file__).resolve().parents[1] / "changes.py")
changes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changes)
CONDITION = "if: steps.install.outcome == 'success' && (success() || failure())"
# The suite steps of the two required jobs, in the order they run.
SUITE_COMMANDS = {
    "system": "python -I -B -m unittest discover -s qorqut-system/tests",
    "app": "python qorqut-code/tools/run_tests.py --suite app --jobs 4 --installed --python python",
    "tools": "python -I -B -m unittest discover -s qorqut-code/tools/tests",
    "distribution": "python qorqut-code/tools/run_tests.py --suite distribution --jobs 4 --installed --python python",
    "email": "python qorqut-code/tools/run_tests.py --suite email --jobs 4 --installed --python python",
    "context": "python qorqut-code/tools/run_tests.py --suite context --jobs 4 --installed --python python",
    "telegram": "python qorqut-code/tools/run_tests.py --suite telegram --jobs 4 --installed --python python",
}
MAC_PATH = "PYTHONPATH: ${{ github.workspace }}/qorqut-code/app/tests"


def job(name):
    """The lines of one job, without their indentation."""
    body = WORKFLOW.read_text(encoding="utf-8").split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [\w-]+:\n", body, maxsplit=1)[0]


class SuiteSteps(unittest.TestCase):
    def test_required_jobs_report_each_suite_by_itself(self):
        for name in ("backend", "backend-mac"):
            steps = [[line.strip() for line in step.splitlines()] for step in job(name).split("\n      - ")[1:]]
            install = [step for step in steps if step[0] == "name: Install current source and test dependencies"]
            self.assertEqual(len(install), 1)
            self.assertIn("id: install", install[0])
            self.assertIn("./services/email-engine", " ".join(install[0]))
            self.assertNotIn("continue-on-error", job(name))
            self.assertEqual(re.findall(r"(?m)^    if: (.*)$", job(name)),
                             ["needs.changes.outputs.backend == 'true'"])
            names = [step[0] for step in steps]
            wanted = [f"name: Run {suite} suite tests" for suite in SUITE_COMMANDS]
            first = names.index(install[0][0]) + 1
            self.assertEqual(names[first:first + len(wanted)], wanted)
            for suite, command in SUITE_COMMANDS.items():
                with self.subTest(job=name, suite=suite):
                    found = steps[names.index(f"name: Run {suite} suite tests")]
                    self.assertEqual([line for line in found if line.startswith("if:")], [CONDITION])
                    self.assertEqual([line for line in found if line.startswith("run:")], [f"run: {command}"])
                    self.assertNotIn("continue-on-error", " ".join(found))
                    if suite in ("system", "app", "tools", "distribution"):
                        self.assertEqual(MAC_PATH in found, name == "backend-mac")

    def test_the_branch_check_waits_for_both_jobs(self):
        needs = re.search(r"needs: \[(.*)\]", job("checks-passed"))[1].split(", ")
        self.assertLessEqual({"changes", "backend", "backend-mac", "dashboard", "distribution"}, set(needs))
        self.assertNotIn("backend-windows", needs)
        self.assertIn("\n    if: always()\n", job("checks-passed"))

    def test_the_changes_job_runs_these_tests(self):
        self.assertIn("\n        run: python3 -B -m unittest discover -s qorqut-code/tools/ci/tests\n",
                      job("changes"))


def dashboard_steps():
    """The steps of the dashboard job, each with its lines as written."""
    return ["        " + step for step in job("dashboard").split("\n      - ")[1:]]


def dashboard_step(name):
    found = [step for step in dashboard_steps() if step.lstrip().startswith(f"name: {name}\n")]
    if len(found) != 1:
        raise AssertionError(f"expected one step named {name!r}, found {len(found)}")
    return found[0]


def script(step):
    """The command text of a step's ``run: |`` block."""
    return textwrap.dedent(step.split("\n        run: |\n", 1)[1]).rstrip() + "\n"


INSTALL = "Install Playwright and its Chromium"
CHROME = "Provide Chrome as a command"
RUN = "Run dashboard tests with the browser required"


class DashboardJob(unittest.TestCase):
    def test_the_tests_run_through_the_runner_with_the_browser_required(self):
        lines = [line.strip() for line in dashboard_step(RUN).splitlines()]
        self.assertIn("run: python qorqut-code/tools/run_tests.py --suite dashboard --require-browser --jobs 2", lines)
        self.assertNotIn("node --test", job("dashboard"))

    def test_the_tools_are_installed_before_the_tests_at_fixed_versions(self):
        text = job("dashboard")
        for wanted in ("actions/setup-python@", "python-version: '3.12'", "actions/setup-node@", "node-version: '24'"):
            self.assertIn(wanted, text)
        places = [text.index(f"- name: {name}\n") for name in (INSTALL, CHROME, RUN)]
        self.assertEqual(places, sorted(places))
        self.assertIn('tool="$GITHUB_WORKSPACE/qorqut-code/tools/ci/playwright"', dashboard_step(INSTALL))
        self.assertIn('npm ci --prefix "$tool"', dashboard_step(INSTALL))
        self.assertIn("install --with-deps chromium", dashboard_step(INSTALL))
        self.assertIn("CHROME_VERSION: 153.0.8010.12", dashboard_step(CHROME))

    def test_the_playwright_packages_are_locked_with_their_hashes(self):
        folder = REPOSITORY / "qorqut-code/tools/ci/playwright"
        package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["dependencies"], {"playwright": "1.63.0"})
        locked = json.loads((folder / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        self.assertEqual(locked[""]["dependencies"], {"playwright": "1.63.0"})
        self.assertEqual(set(locked), {"", "node_modules/playwright", "node_modules/playwright-core"})
        for name in ("playwright", "playwright-core"):
            entry = locked[f"node_modules/{name}"]
            self.assertEqual(entry["version"], "1.63.0")
            self.assertEqual(entry["resolved"], f"https://registry.npmjs.org/{name}/-/{name}-1.63.0.tgz")
            self.assertTrue(entry["integrity"].startswith("sha512-"))

    def test_no_step_of_the_job_can_be_skipped_or_fail_unseen(self):
        text = job("dashboard")
        self.assertNotIn("continue-on-error", text)
        for step in dashboard_steps():
            self.assertNotRegex(step, r"(?m)^ {8}if:")
            self.assertNotIn("||", step)
        for name in (INSTALL, CHROME):
            self.assertTrue(script(dashboard_step(name)).startswith("set -euo pipefail\n"), name)

    def test_the_job_is_selected_for_its_inputs(self):
        text = job("dashboard")
        self.assertIn("    needs: changes\n", text)
        self.assertIn("    if: needs.changes.outputs.dashboard == 'true'\n", text)
        self.assertIn("      dashboard: ${{ steps.select.outputs.dashboard }}\n", job("changes"))
        for path in (".github/workflows/checks.yml",
                     "qorqut-code/dashboard/tests/chat-focus.test.js",
                     "qorqut-code/dashboard/js/store.js",
                     "qorqut-code/tools/run_tests.py",
                     "qorqut-code/tools/test_env.py",
                     "qorqut-code/tools/remote_tests.py",
                     "qorqut-code/tools/ci/playwright/package.json",
                     "qorqut-code/tools/ci/playwright/package-lock.json",
                     "qorqut-code/app/qorqut/browser/cookie_banners.js",
                     "qorqut-code/app/qorqut/transport/http.py",
                     "qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/assets/whatsapp.js"):
            with self.subTest(path=path):
                self.assertTrue((REPOSITORY / path).is_file())
                self.assertTrue(changes.select([path])["dashboard"])
        for path in ("qorqut-code/tools/run_tests.py", "qorqut-code/tools/test_env.py",
                     "qorqut-code/tools/remote_tests.py"):
            with self.subTest(path=path):
                self.assertTrue(changes.select([path])["backend"])
        self.assertEqual(changes.select(["qorqut-code/tools/ci/changes.py"]), dict.fromkeys(changes.CHECKS, True))


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "needs a POSIX bash")
class DashboardInstallScripts(unittest.TestCase):
    """Runs the two install steps' own command text, with stand-ins for npm, node, Playwright and Chrome. Nothing is
    downloaded: this shows that a failing command fails the step, not that the real installation works."""

    def run_steps(self, npm=0, playwright=0, node=0, version="153.0.8010.12"):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tools, temp = root / "tools", root / "temp"
            tools.mkdir()
            temp.mkdir()

            def stand_in(path, body):
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)

            chrome = root / "chrome"
            stand_in(chrome, f"echo 'Google Chrome for Testing {version}'")
            stand_in(root / "playwright", f"exit {playwright}")
            bin_folder = root / "qorqut-code/tools/ci/playwright/node_modules/.bin"
            stand_in(tools / "npm", f"mkdir -p '{bin_folder}' && cp '{root / 'playwright'}' '{bin_folder}'\n"
                                    f"exit {npm}")
            stand_in(tools / "node", f"echo '{chrome}'\nexit {node}")
            written = {name: root / name for name in ("GITHUB_ENV", "GITHUB_PATH")}
            env = {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(temp),
                   "GITHUB_WORKSPACE": str(root), "CHROME_VERSION": "153.0.8010.12",
                   **{name: str(path) for name, path in written.items()}}
            for name in (INSTALL, CHROME):
                # The shell GitHub uses for a step that names none.
                code = subprocess.run(["bash", "-e", "-c", script(dashboard_step(name))], env=env, cwd=folder,
                                      capture_output=True).returncode
                if code:
                    return name, None
            command = temp / "chrome-bin/google-chrome"
            self.assertEqual(command.resolve(), chrome.resolve())
            return None, {name: path.read_text() for name, path in written.items()}

    def test_a_clean_install_leaves_both_tools_for_the_test_step(self):
        failed, written = self.run_steps()
        self.assertIsNone(failed)
        self.assertRegex(written["GITHUB_ENV"], r"(?m)^NODE_PATH=.+/qorqut-code/tools/ci/playwright/node_modules$")
        self.assertRegex(written["GITHUB_ENV"], r"(?m)^CHROME_PATH=.+/chrome$")
        self.assertRegex(written["GITHUB_PATH"], r"/temp/chrome-bin\n$")

    def test_a_failing_command_fails_its_step(self):
        for situation, step in (({"npm": 1}, INSTALL), ({"playwright": 1}, INSTALL), ({"node": 1}, CHROME),
                                ({"version": "1.0.0.0"}, CHROME)):
            with self.subTest(**situation):
                self.assertEqual(self.run_steps(**situation)[0], step)


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "needs a POSIX bash")
class BranchCheckScript(unittest.TestCase):
    def test_a_failed_or_cancelled_job_fails_the_branch_check(self):
        step = job("checks-passed")
        for results, code in (("success success success success success", 0),
                              ("success skipped skipped success skipped", 0),
                              ("success success success failure success", 1),
                              ("success success success cancelled success", 1)):
            with self.subTest(results=results):
                run = subprocess.run(["bash", "-e", "-c", script(step)], capture_output=True,
                                     env={"PATH": os.environ["PATH"], "RESULTS": results})
                self.assertEqual(run.returncode, code)


if __name__ == "__main__":
    unittest.main()
