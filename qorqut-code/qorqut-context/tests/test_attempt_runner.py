"""A runner may choose its client and model at each filing attempt (``for_attempt``); the attempt records what it chose.

A host that follows the owner's choice of client hands the pipeline such a runner: the pipeline keeps its own limits, asks for the
attempt's runner before anything of the attempt is written, and holds the turn to the chosen model. A choice that cannot run
fails the attempt in its own words and leaves no run behind, so a later retry starts clean.
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
import os
import unittest

from qorqut_context import Context, Pipeline
from qorqut_context.claude_runner import ClaudeRunner, served_model
from qorqut_context.pipeline import PropagationError
from qorqut_context.runner import AppServerRunner, RunResult, RunnerConfig, RunnerError, client_environment

META = {"kind": "note", "title": "A note", "origin": "test"}


class Chosen:
    """Files nothing; reports ``reported`` (default: its own model) as the served model."""

    def __init__(self, config, reported=None):
        self.config, self.reported, self.stages = config, reported, []

    def run(self, *, stage, instructions, payload, directory, tools=None, **kwargs):
        self.stages.append(stage)
        model = self.reported or self.config.model
        if stage == "bootstrap":
            return RunResult("completed", json.dumps({"node_ids": []}), "thread", "turn", model)
        for name, args in (("stage_handoff_note", {"text": ""}),
                           ("finish_propagation", {"status": "complete", "summary": "Filed.", "reassessed": []})):
            result = tools.dispatch(name, args)
            if not result["ok"]:
                raise AssertionError(result)
        return RunResult("completed", "", "thread", "turn", model)


class Following:
    """The pipeline's runner: its ``config`` holds the limits; each attempt asks ``choose()``."""
    config = RunnerConfig()

    def __init__(self, choose):
        self.choose, self.attempts = choose, 0

    def for_attempt(self):
        self.attempts += 1
        return self.choose()

    def run(self, **arguments):
        raise AssertionError("the pipeline asks for_attempt instead")


class AttemptRunner(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.context = Context.initialize(root / "context", root / "runtime")

    def submit(self, runner, path="foundation/notes/n.md"):
        pipeline = Pipeline(self.context, runner=runner, config=runner.config)
        return pipeline, lambda: pipeline.submit("add", path, content=b"A short note.\n", metadata=META, submitted_by="owner")

    def test_the_attempt_runs_on_the_chosen_client_and_records_its_model(self):
        sonnet = Chosen(RunnerConfig(executable="/opt/claude", model="claude-sonnet-5-5", effort="max"))
        following = Following(lambda: sonnet)
        _, submit = self.submit(following)
        receipt = submit()
        self.assertEqual("published", receipt["status"])
        self.assertEqual(1, following.attempts)
        self.assertIn("propagation", sonnet.stages)
        directory = Path(receipt["diagnostics"])
        attempt = json.loads((directory / "attempt.json").read_bytes())
        self.assertEqual({"model": "claude-sonnet-5-5", "effort": "max", "service_tier": "default"}, attempt["model"])
        self.assertEqual("/opt/claude", attempt["configuration"]["executable"])
        call = json.loads((directory / "calls" / "propagation.json").read_bytes())
        self.assertEqual("claude-sonnet-5-5", call["configured"]["model"])

    def test_a_choice_that_cannot_run_fails_in_its_own_words_and_a_retry_on_another_client_publishes(self):
        def unavailable():
            raise RunnerError("Context filing uses Codex, which is not signed in for Qorqbot.")
        state = {"choose": unavailable}
        pipeline, submit = self.submit(Following(lambda: state["choose"]()))
        with self.assertRaises(PropagationError) as caught:
            submit()
        self.assertEqual("preparation", caught.exception.phase)
        self.assertIn("Codex, which is not signed in", str(caught.exception))
        event_id = caught.exception.event_id
        self.assertEqual([], list((self.context.runtime / "runs").glob(f"{event_id}/*/attempt.json")))
        state["choose"] = lambda: Chosen(RunnerConfig(executable="/opt/claude", model="claude-sonnet-5-5", effort="max"))
        self.assertEqual("published", pipeline.retry(event_id)["status"])

    def test_a_turn_served_by_another_model_is_refused(self):
        _, submit = self.submit(Following(lambda: Chosen(RunnerConfig(model="gpt-6.1-terra"), reported="gpt-6-luna")))
        with self.assertRaises(PropagationError) as caught:
            submit()
        self.assertIn("did not complete successfully", str(caught.exception))

    def test_a_runner_without_for_attempt_is_used_as_it_is(self):
        plain = Chosen(RunnerConfig())
        _, submit = self.submit(plain)
        self.assertEqual("published", submit()["status"])
        self.assertIn("propagation", plain.stages)

    def test_the_chosen_runner_must_keep_the_runner_contract(self):
        _, submit = self.submit(Following(lambda: object()))
        with self.assertRaises(PropagationError) as caught:
            submit()
        self.assertIn("runner contract", str(caught.exception))


class ClaudeAliases(unittest.TestCase):
    def test_an_alias_the_cli_resolved_as_asked_is_the_requested_model(self):
        self.assertEqual("sonnet", served_model("sonnet", "claude-sonnet-5-5"))
        self.assertEqual("opus[1m]", served_model("opus[1m]", "claude-opus-5-5[1m]"))
        self.assertEqual("claude-sonnet-5-5", served_model("claude-sonnet-5-5", "claude-sonnet-5-5"))
        self.assertEqual("claude-sonnet-5-5", served_model("claude-sonnet-5-5", None))

    def test_anything_else_reports_what_was_observed(self):
        self.assertEqual("claude-opus-5-5", served_model("sonnet", "claude-opus-5-5"))
        self.assertEqual("claude-opus-5-5", served_model("opus[1m]", "claude-opus-5-5"))
        self.assertEqual("claude-haiku-5-5", served_model("claude-sonnet-5-5", "claude-haiku-5-5"))


class LaunchOverrides(unittest.TestCase):
    def test_the_environment_is_the_process_one_with_the_overrides_and_without_the_dropped_names(self):
        with mock.patch.dict(os.environ, {"HOME": "/service/home", "CODEX_THREAD_ID": "t", "ACLA_X": "1", "KEEP": "k",
                                          "CLAUDE_CONFIG_DIR": "/service/claude"}, clear=True):
            result = client_environment({"HOME": "/Users/owner", "CLAUDE_CONFIG_DIR": None, "EXTRA": "e"},
                                        dropped=("CODEX_THREAD_ID",))
        self.assertEqual({"HOME": "/Users/owner", "KEEP": "k", "EXTRA": "e"}, result)

    def test_overrides_are_validated(self):
        for environment, arguments in (({"A": 1}, ()), ({"": "x"}, ()), ({"A=B": "x"}, ()), ({}, ("ok", 3))):
            with self.assertRaises(RunnerError):
                AppServerRunner(RunnerConfig(), environment=environment, arguments=arguments)

    def test_the_arguments_go_right_after_the_executable(self):
        commands = []

        def refuse(command, **kwargs):
            commands.append((command, kwargs["env"]))
            raise OSError("not started in this check")

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with mock.patch("subprocess.Popen", side_effect=refuse):
            for runner in (AppServerRunner(RunnerConfig(executable="/opt/codex"), environment={"HOME": "/owner"},
                                           arguments=["-c", "check_for_update_on_startup=false"]),
                           ClaudeRunner(RunnerConfig(executable="/opt/claude", model="claude-sonnet-5-5"),
                                        environment={"DISABLE_UPDATES": "1"}, arguments=["--first"])):
                with self.assertRaises(OSError):
                    runner.run(stage="bootstrap", instructions="", payload={}, directory=Path(temp.name) / str(len(commands)))
        (codex, codex_env), (claude, claude_env) = commands
        self.assertEqual(["/opt/codex", "-c", "check_for_update_on_startup=false", "app-server"], codex[:4])
        self.assertEqual("/owner", codex_env["HOME"])
        self.assertEqual(["/opt/claude", "--first", "-p", "--model", "claude-sonnet-5-5"], claude[:5])
        self.assertEqual("1", claude_env["DISABLE_UPDATES"])
        self.assertEqual("1", claude_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"])

    def test_a_claude_executable_may_carry_the_windows_suffix(self):
        ClaudeRunner(RunnerConfig(executable="/opt/tools/claude.exe"))
        with self.assertRaises(RunnerError):
            ClaudeRunner(RunnerConfig(executable="/opt/claude-code"))


if __name__ == "__main__":
    unittest.main()
