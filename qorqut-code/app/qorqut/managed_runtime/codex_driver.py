from __future__ import annotations

import collections
import copy
import json
import os
import re
import threading
import tomllib

from . import account_errors
from .claude_driver import (
    SESSION_ID, ClaudeSessionError, Session, _bounded, _bounded_input, _ProcessTransport, check_settings, connector_activity,
    id_safe, said_activity, scrub_diagnostic,
)
from .protocol import EFFORTS

_LISTEN = ("app-server", "--listen", "stdio://")
_INITIALIZE = {"clientInfo": {"name": "qorqbot-managed", "title": "Qorqbot", "version": "0"},
               "capabilities": {"experimentalApi": True}}
_ACTIVITIES = {
    "reasoning": "Thinking", "agentMessage": "Writing a reply", "fileChange": "Editing files",
    "webSearch": "Searching the web", "contextCompaction": "Compacting the conversation", "plan": "Planning",
    "commandExecution": "Running a command", "dynamicToolCall": "Using a tool", "collabAgentToolCall": "Running a subagent",
    "imageView": "Looking at an image", "imageGeneration": "Generating an image"}


class CodexSessionError(RuntimeError):
    pass


def _toml_value(value):
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, (list, tuple)):
        return f"[{', '.join(map(_toml_value, value))}]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_value(str(key))} = {_toml_value(item)}" for key, item in value.items()) + "}"
    raise ValueError("a value that TOML cannot hold")


class _CodexTransport(_ProcessTransport):
    @staticmethod
    def _ends_turn(head, tail):
        return re.match(rb'\s*\{\s*"method"\s*:\s*"turn/completed"', head) is not None


def _prepared(folder, name, load) -> dict:
    try:
        with open(os.path.join(folder, ".codex", name), "rb") as stream:
            found = load(stream)
    except (OSError, ValueError):
        found = None
    return found if isinstance(found, dict) else {}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _error_text(error):
    return error.get("message") if isinstance(error, dict) else error


def _error_name(error, missing=None):
    info = error.get("codexErrorInfo")
    return info if isinstance(info, str) else next(iter(_dict(info)), missing)


def hook_trust_arguments(executable, base_arguments, hook_arguments, folder, env, timeout=25.0):
    """``(-c hooks.state=... arguments, problem)``. Codex runs a hook only when its state holds the hook's current hash, so a
    short-lived server with the same hooks is asked for the hashes."""
    done, replies = threading.Event(), []

    def on_message(message):
        if message.get("id") == 2:
            replies.append(message)
            done.set()

    probe = _CodexTransport([executable, *base_arguments, *hook_arguments, *_LISTEN], folder, env, on_message,
                            lambda kind, detail: None, lambda code: done.set())
    try:
        probe.start()
        for record in ({"id": 1, "method": "initialize", "params": _INITIALIZE}, {"method": "initialized"},
                       {"id": 2, "method": "hooks/list", "params": {"cwds": [folder]}}):
            probe.write(record)
        done.wait(timeout)
    except (OSError, ClaudeSessionError) as error:
        return [], f"could not run the hook probe ({type(error).__name__})"
    finally:
        probe.close(0.5, 1.0)
        probe.join_all(1.0)
    try:
        hooks = list(replies[0]["result"]["data"][0]["hooks"])
    except (LookupError, TypeError):
        return [], "the hook probe returned no hook list"
    trusted = {hook["key"]: {"trusted_hash": hook["currentHash"]} for hook in map(_dict, hooks)
               if hook.get("source") == "sessionFlags" and isinstance(hook.get("key"), str)
               and isinstance(hook.get("currentHash"), str)}
    if not trusted:
        return [], "the hook probe found no session hooks"
    return ["-c", "hooks.state=" + _toml_value(trusted)], None


class CodexSession(Session):
    """One thread of a ``codex app-server`` of its own. ``_inflight`` holds "queued", "sent", "accepted" (answered by the
    server), "started" (part of a turn) or "blocked" (by a hook)."""

    CLIENT = SHORT_NAME = "Codex"
    THREADS = "codex-driver"
    ID_KIND = "thread"
    ERROR = CodexSessionError
    OWNED_FLAGS = frozenset({
        "app-server", "daemon", "proxy", "generate-ts", "generate-json-schema", "--listen", "--stdio", "--code-mode-host",
        "--ws-auth", "--ws-token-file", "--ws-token-sha256", "--ws-shared-secret-file", "--ws-issuer", "--ws-audience",
        "--ws-max-clock-skew-seconds"})
    transport_class = _CodexTransport
    MAX_PENDING_REQUESTS = 16
    MAX_UNANSWERED_INTERRUPTS = 8
    ORPHAN_GRACE_SECONDS = 3.0
    START_TIMEOUT_SECONDS = 60.0

    def __init__(self, folder, executable, env=None, args=(), resume_session_id=None, on_event=None, *, model=None,
                 effort=None, bypass=None):
        self._options = {"--model": model, "--effort": effort, "bypass": bypass}
        super().__init__(folder, executable, env, args, resume_session_id, on_event)
        self._model, self._effort, bypass = self._options.values()
        check_settings(self._model, self._effort, EFFORTS, "effort is not a valid reasoning effort")
        for name in ("CODEX_THREAD_ID", "CODEX_TURN_ID"):       # of a Codex turn that this process was started from
            self._env.pop(name, None)
        self._config = _prepared(self._folder, "config.toml", tomllib.load)
        self._hooks = _dict(_prepared(self._folder, "hooks.json",
                                      lambda stream: json.loads(stream.read(4 * 1024 * 1024))).get("hooks"))
        full_access = self._config.get("default_permissions") == ":danger-full-access"
        self._bypass = full_access if bypass is None else bool(bypass)

        self._hook_problem = None
        self._thread_id = self._rollout_path = None
        self._ready = False             # the thread exists, messages go out
        self._turn_id = None            # the turn that the server says runs
        self._msg_turn = {}             # message uuid -> the turn it became part of
        self._texts = {}                # message uuid -> its text, until the server took it
        self._requests = {}
        self._interrupt_ids = collections.deque()
        self._interrupt_wanted = False      # as soon as the server names the turn
        self._compact_requested = False
        self._last_text = None
        self._rate_limits = None
        self._last_failure = None       # (name, message) of the last error that was not retried
        self._reported = collections.Counter()

    def _own_options(self, args):
        """What the constructor was given wins over the same option in ``args``."""
        found, passed, rest = {}, [], iter(args)
        for argument in rest:
            flag, inline, value = argument.partition("=")
            if flag in ("--model", "--effort"):
                found[flag] = value if inline else next(rest, None)
                if found[flag] is None:
                    raise ValueError(f"{flag} needs a value")
            elif argument in ("--bypass-permissions", "--scoped-permissions"):
                found["bypass"] = argument == "--bypass-permissions"
            else:
                passed.append(argument)
        self._options.update({name: value for name, value in found.items() if self._options[name] is None})
        return passed

    @property
    def session_id(self):
        """None until the server opened a new thread."""
        return self._thread_id or self._resume

    @property
    def transcript_path(self):
        return self._rollout_path

    @property
    def busy(self):
        with self._lock:
            return bool(self._inflight) or self._turn_id is not None

    @property
    def bypass(self):
        return self._bypass

    def _argv(self, *hooks):
        return [self._executable, *self._args, *hooks, *_LISTEN]

    def _launch_arguments(self):
        """The folder is not trusted, so Codex ignores the prepared hooks there: they are handed over as arguments."""
        hooks = []
        try:
            for event, groups in self._hooks.items():
                if isinstance(groups, list):
                    hooks += ["-c", f"hooks.{event}={_toml_value(groups)}"]
        except ValueError:
            self._hook_problem = "the prepared hooks could not be handed to Codex"
            return []
        if not hooks:
            return []
        trust, self._hook_problem = hook_trust_arguments(self._executable, self._args, hooks, self._folder, self._env)
        return [*hooks, *trust]

    def _opened(self):
        if self._hook_problem:
            self._emit("error", kind="hooks_not_trusted", message="Codex hooks are not active: " + self._hook_problem)
        self._later("start", self.START_TIMEOUT_SECONDS, self._start_timed_out)
        self._request("initialize", _INITIALIZE, self._on_initialized)

    def _request(self, method, params, on_reply):
        self._request_counter = request_id = self._request_counter + 1
        self._requests[request_id] = on_reply
        try:
            self._transport.write({"id": request_id, "method": method, "params": params})
        except ClaudeSessionError:
            del self._requests[request_id]
            raise
        return request_id

    def _chosen(self, effort_name):
        chosen = {"model": self._model, effort_name: self._effort}
        return {name: value for name, value in chosen.items() if value is not None}

    def _on_initialized(self, message):
        if "error" in message:
            self._fail_start("initialize", message["error"])
            return
        self._transport.write({"method": "initialized"})
        config = {name: value for name, value in self._config.items() if name != "tui"}
        params = {"cwd": self._folder, "approvalPolicy": "never", "config": {**config, **self._chosen("model_reasoning_effort")}}
        if self._model is not None:
            params["model"] = self._model
        if self._resume:
            params.update(threadId=self._resume, excludeTurns=True)     # the history would be one very large line
        self._request("thread/resume" if self._resume else "thread/start", params, self._on_thread)

    def _on_thread(self, message):
        if "error" in message:
            self._fail_start("resume" if self._resume else "start", message["error"])
            return
        result = _dict(message.get("result"))
        thread = _dict(result.get("thread"))
        thread_id, path = thread.get("id"), thread.get("path")
        if not isinstance(thread_id, str) or not SESSION_ID.fullmatch(thread_id) \
                or self._resume not in (None, thread_id.lower()):
            self._fail_start("start", {"message": "the thread has no usable id"})
            return
        wanted = self._config.get("default_permissions")
        active = _dict(result.get("activePermissionProfile")).get("id")
        if result.get("approvalPolicy") != "never" or wanted and isinstance(wanted, str) and active != wanted:
            self._fail_start("settings", {"message": "Codex is not running with the prepared permissions"})
            return
        announced, self._ready = self._ready, True
        self._thread_id = thread_id.lower()
        self._rollout_path = path if path and isinstance(path, str) else None
        self._cancel_timer("start")
        if not announced:
            self._emit("session_started", session_id=self._thread_id, transcript_path=self._rollout_path)
        for message_uuid in [item for item, state in self._inflight.items() if state == "queued"]:
            try:
                self._submit(message_uuid)
            except ClaudeSessionError:
                self._forget(message_uuid)
                break

    def _fail_start(self, stage, error):
        """The host takes a process that ends without a confirmed session for a failed start or resume."""
        kind = f"thread_{stage}_failed" if stage in ("start", "resume") else "start_failed"
        what = "resume" if stage == "resume" else "start"
        self._emit("error", kind=kind, message=f"Codex could not {what} the thread: "
                   + scrub_diagnostic(_dict(error).get("message") or "unknown"))
        threading.Thread(target=self._transport.close, args=(0.5, 1.0), name="codex-driver-fail", daemon=True).start()

    def _start_timed_out(self):
        with self._lock:
            if self._ready or self._state != "running":
                return
            self._emit("error", kind="start_timeout", message="Codex did not open the thread in time.")
        self._transport.close(0.5, 1.0)

    def _hand_over(self, message_uuid, text):
        self._texts[message_uuid] = text
        if self._ready:
            self._submit(message_uuid)

    def _submit(self, message_uuid, steer=True):
        params = {"threadId": self._thread_id, "clientUserMessageId": message_uuid,
                  "input": [{"type": "text", "text": self._texts.get(message_uuid, ""), "text_elements": []}]}
        steer = steer and self._turn_id is not None
        params.update({"expectedTurnId": self._turn_id} if steer else self._chosen("effort"))
        self._inflight[message_uuid] = "sent"
        self._request("turn/steer" if steer else "turn/start", params,
                      lambda message: self._on_submitted(message, message_uuid, steer))

    def _on_submitted(self, message, message_uuid, steered):
        if message_uuid not in self._inflight:
            return
        error = message.get("error")
        if error is None:
            result = _dict(message.get("result"))
            turn_id = _dict(result.get("turn")).get("id") or result.get("turnId")
            if self._inflight[message_uuid] == "sent":
                self._inflight[message_uuid] = "accepted"
            self._texts.pop(message_uuid, None)
            if turn_id and isinstance(turn_id, str) and not steered and self._turn_id is None:
                self._turn_id = turn_id
            self._send_wanted_interrupt()
            return
        text = str(_error_text(error))
        if steered and ("no active turn" in text or "expected active turn id" in text):
            try:        # its turn ended meanwhile
                self._submit(message_uuid, steer=False)
                return
            except ClaudeSessionError:
                pass
        self._forget(message_uuid)
        self._emit("turn_finished", status="error", reason="send_failed", message_uuids=[message_uuid],
                   blocked_message_uuids=[], error=scrub_diagnostic(text), session_id=self.session_id)

    def _forget(self, message_uuid):
        super()._forget(message_uuid)
        self._texts.pop(message_uuid, None)
        self._msg_turn.pop(message_uuid, None)
        if self._turn_id is None and not {"sent", "accepted"} & set(self._inflight.values()):
            # the message an early interrupt was meant for is gone: it must not stop the turn of the next one
            self._interrupt_wanted = self._interrupt_requested = False

    def _turn_runs(self):
        return self._turn_id is not None

    def interrupt(self):
        with self._lock:
            coming = {"sent", "accepted"} & set(self._inflight.values())
            if self._state != "running" or self._turn_id is None and not coming:
                return False
            if self._turn_id is None:
                self._interrupt_wanted = True
                return True
            return self._send_interrupt()

    def _send_wanted_interrupt(self):
        if self._interrupt_wanted and self._turn_id is not None:
            self._interrupt_wanted = False
            self._send_interrupt()

    def _send_interrupt(self):
        try:
            self._interrupt_ids.append(self._request("turn/interrupt", {"threadId": self._thread_id, "turnId": self._turn_id},
                                                     self._on_interrupted))
        except ClaudeSessionError:
            return False
        if len(self._interrupt_ids) > self.MAX_UNANSWERED_INTERRUPTS:       # one for a turn that has ended is never answered
            self._requests.pop(self._interrupt_ids.popleft(), None)
        return True

    def _on_interrupted(self, message):
        self._refused(message, "interrupt", "interrupt")

    def _refused(self, message, kind, what):
        error = message.get("error")
        if error is not None:
            self._emit("error", kind=kind + "_failed",
                       message=f"Codex did not accept the {what}: " + _bounded(_error_text(error), 200))
        return error is not None

    def compact(self):
        def on_reply(message):
            if self._refused(message, "compact", "compact command"):
                self._compact_requested = False

        with self._lock:
            if self._state != "running" or not self._ready or self.busy:
                return False
            self._request("thread/compact/start", {"threadId": self._thread_id}, on_reply)
            self._compact_requested = True
            return True

    def update_settings(self, model=None, effort=None):
        check_settings(model, effort, EFFORTS, "effort is not a valid reasoning effort")
        if model is None and effort is None:
            raise ValueError("nothing to change")
        with self._lock:
            if self._state != "running" or not self._ready:
                return False
            changes = {name: value for name, value in (("model", model), ("effort", effort)) if value is not None}
            self._request("thread/settings/update", {"threadId": self._thread_id, **changes},
                          lambda message: self._refused(message, "settings", "settings command"))
            self._model, self._effort = model or self._model, effort or self._effort
            return True

    def _ended(self):
        self._turn_id = None

    def _lost_result(self):
        self._finish_turn(self._turn_id, {"status": "failed"}, "turn result too large to read")

    def _report(self, kind, message, limit=3):
        self._reported[kind] += 1
        if self._reported[kind] <= limit:
            self._emit("error", kind=kind, message=_bounded(message, 400))

    def _on_message(self, message):
        method, message_id = message.get("method"), message.get("id")
        with self._lock:
            if method is None:
                self._on_reply(message_id, message)
            elif "id" in message:
                self._on_server_request(message_id, str(method), _dict(message.get("params")))
            else:
                self._on_notification(method, _dict(message.get("params")))

    def _on_reply(self, request_id, message):
        on_reply = self._requests.pop(request_id, None) if isinstance(request_id, (int, str)) else None
        if request_id in self._interrupt_ids:
            self._interrupt_ids.remove(request_id)
        if on_reply:
            try:
                on_reply(message)
            except Exception:
                self._on_problem("handler_failed", "response")

    def _mine(self, params):
        thread = params.get("threadId")
        return thread is None or self._thread_id in (None, str(thread).lower())

    def _on_notification(self, method, params):
        if not self._mine(params):
            return
        match method:
            case "turn/started":
                turn_id = _dict(params.get("turn")).get("id")
                if isinstance(turn_id, str):
                    self._turn_id = turn_id
                    self._send_wanted_interrupt()
            case "item/started" | "item/completed":
                self._on_item(_dict(params.get("item")), params.get("turnId"), method == "item/completed")
            case "turn/completed":
                turn = _dict(params.get("turn"))
                self._finish_turn(turn.get("id"), turn)
            case "error":
                self._on_error(_dict(params.get("error")), bool(params.get("willRetry")))
            case "hook/completed":
                self._on_hook(_dict(params.get("run")))
            case "thread/tokenUsage/updated":
                self._on_usage(_dict(params.get("tokenUsage")))
            case "account/rateLimits/updated":
                limits = params.get("rateLimits")
                self._rate_limits = limits if isinstance(limits, dict) else self._rate_limits
            case "serverRequest/resolved":
                for request_id, pending in list(self._pending_requests.items()):
                    if pending["rpc_id"] == params.get("requestId"):
                        del self._pending_requests[request_id]
                        self._emit("request_cancelled", request_id=request_id, reason="resolved_by_codex")
            case "mcpServer/startupStatus/updated" if params.get("status") == "failed":
                self._report("mcp_server_failed", f"The MCP server {id_safe(params.get('name') or '') or '?'} did not start.")
            case "thread/status/changed" if _dict(params.get("status")).get("type") == "systemError":
                self._report("thread_error", "Codex reports a system error for this thread.")

    def _on_item(self, item, turn_id, completed):
        kind = item.get("type")
        if kind == "contextCompaction" and completed:
            requested, self._compact_requested = self._compact_requested, False
            self._emit("compacted", requested=requested)
        elif kind == "agentMessage" and completed:
            text = item.get("text")
            if isinstance(text, str):
                self._last_text = text[:self.RESULT_TEXT_LIMIT]
                if text.strip():
                    self._activity(said_activity(text), said=True)
        elif completed:
            pass
        elif kind == "userMessage":
            message_uuid = str(item.get("clientId")).lower()
            if self._inflight.get(message_uuid, "started") != "started":
                self._inflight[message_uuid] = "started"
                self._msg_turn[message_uuid] = turn_id if isinstance(turn_id, str) else self._turn_id
                self._emit("turn_started", message_uuid=message_uuid)
        elif kind == "mcpToolCall":
            self._activity(connector_activity(item.get("server") or "", item.get("tool") or ""))
        elif isinstance(kind, str) and kind in _ACTIVITIES:
            self._activity(_ACTIVITIES[kind])

    def _on_usage(self, usage):
        """``total`` adds up over the thread; ``last`` is the latest model request, so what the context holds now."""
        def counts(source):
            return {name: source[name] for name in ("totalTokens", "inputTokens", "cachedInputTokens", "outputTokens",
                                                    "reasoningOutputTokens") if isinstance(source.get(name), int)}

        total, last, window = (usage.get(name) for name in ("total", "last", "modelContextWindow"))
        if not isinstance(total, dict):
            return
        self._usage = record = counts(total)
        if isinstance(last, dict):
            record["last"] = counts(last)
        if isinstance(window, int):
            record["contextWindow"] = window
        tokens = record.get("last", {}).get("totalTokens")
        if tokens is not None and self._usage_moved(tokens):
            self._emit("usage", **copy.deepcopy(record))

    def _on_error(self, error, retrying):
        name = _error_name(error, "other")
        if not retrying:
            self._last_failure = name, error.get("message")
        self._reported["codex_error"] += 1
        if self._reported["codex_error"] <= 10:
            self._emit("error", kind="codex_retry" if retrying else "codex_error", error_info=id_safe(name, 60),
                       message=scrub_diagnostic(error.get("message") or "Codex reported an error."))

    def _on_hook(self, run):
        event, status, entries = run.get("eventName"), run.get("status"), run.get("entries")
        reason = " ".join(str(entry.get("text") or "") for entry in (entries if isinstance(entries, list) else ())
                          if isinstance(entry, dict))
        if event == "userPromptSubmit" and status == "blocked":
            target = next((item for item, state in self._inflight.items() if state in ("sent", "accepted")), None)
            if target:
                self._inflight[target] = "blocked"
                self._blocked.append(target)
            self._emit("prompt_blocked", message_uuid=target, reason=_bounded(reason, 500))
        elif status == "failed":
            self._report("hook_failed", f"A {id_safe(event or '?', 30)} hook failed: {_bounded(reason, 200)}", limit=5)

    def _finish_turn(self, turn_id, turn, forced_error=None):
        blocked = [item for item in self._blocked if item in self._inflight]
        started = [item for item, state in self._inflight.items()
                   if state == "started" and self._msg_turn.get(item) in (turn_id, None)]
        covered = list(dict.fromkeys(started + blocked))
        for item in covered:
            self._forget(item)
        said = str(turn.get("status") or "")
        status = said if said in ("completed", "interrupted") and not forced_error else "error"
        event = {"status": status, "message_uuids": covered, "blocked_message_uuids": blocked, "session_id": self.session_id,
                 "turn_id": turn_id if isinstance(turn_id, str) else None, "codex_status": said or None}
        if status == "error":
            error = _dict(turn.get("error"))
            name, message = _error_name(error), error.get("message")
            if not error and self._last_failure:
                name, message = self._last_failure
            event["error"] = forced_error or scrub_diagnostic(message or said or "error")
            if name:
                event["reason"] = id_safe(name, 60)
            if not forced_error:
                self._label(event, account_errors.classify_codex(name, message, self._rate_limits))
        elif self._last_text is not None and not (covered and set(covered) <= set(blocked)):
            event["result_text"] = self._last_text
        if self._usage:
            event["usage"] = copy.deepcopy(self._usage)
        self._cancel_requests("turn_ended")
        self._blocked = []
        self._turn_id = self._last_failure = self._last_activity = self._last_text = None
        self._interrupt_wanted = self._interrupt_requested = False
        self._emit("turn_finished", **event)
        if {"sent", "accepted"} & set(self._inflight.values()):
            self._later("orphans", self.ORPHAN_GRACE_SECONDS, self._drop_orphans)

    def _drop_orphans(self):
        """Messages the server accepted into a turn that ended right then, and that no turn took up since."""
        with self._lock:
            orphans = [item for item, state in self._inflight.items() if state == "accepted"]
            if not orphans or self._turn_id is not None or self._state not in ("running", "closing"):
                return
            for item in orphans:
                self._forget(item)
            self._emit("turn_finished", status="completed", message_uuids=[], blocked_message_uuids=[],
                       dropped_message_uuids=orphans, session_id=self.session_id)

    def _on_server_request(self, rpc_id, method, params):
        """Approvals are answered here and never forwarded; only questions reach the user."""
        usable = not isinstance(rpc_id, (dict, list))
        if not usable or not self._mine(params):
            self._respond(rpc_id if usable else None, error={"code": -32601, "message": "not handled"})
            return
        accepted = {"decision": "accept" if self._bypass else "decline"}
        denied = {"denied": {"rejection": "The request was declined by the managed session."}}
        match method:
            case "item/commandExecution/requestApproval" | "item/fileChange/requestApproval":
                self._respond(rpc_id, result=accepted)
            case "applyPatchApproval" | "execCommandApproval":
                self._respond(rpc_id, result={"decision": "approved" if self._bypass else denied})
            case "item/permissions/requestApproval":
                granted = _dict(params.get("permissions")) if self._bypass else {}
                self._respond(rpc_id, result={"permissions": granted, "scope": "turn"})
            case "mcpServer/elicitation/request":
                self._respond(rpc_id, result={"action": "decline", "content": None, "_meta": None})
            case "item/tool/requestUserInput":
                self._on_question(rpc_id, params)
            case _:
                self._respond(rpc_id, error={"code": -32601, "message": "unsupported request"})
                self._report("unsupported_request", "Codex sent a request this driver does not support: " + id_safe(method, 60))

    def _respond(self, rpc_id, **outcome):
        try:
            self._transport.write({"id": rpc_id, **outcome})
        except ClaudeSessionError:
            pass

    def _on_question(self, rpc_id, params):
        asked, questions = params.get("questions"), []
        for item in asked[:20] if isinstance(asked, list) else ():
            if isinstance(item, dict) and isinstance(item.get("question"), str):
                options = [{"label": _bounded(option.get("label") or "", 200),
                            "description": _bounded(option.get("description") or "", 400)}
                           for option in (item.get("options") or [])[:50] if isinstance(option, dict)]
                questions.append((str(item.get("id") or ""), {
                    "question": _bounded(item["question"], 2000), "header": _bounded(item.get("header") or "", 60),
                    "options": options, "multiSelect": False, "isOther": bool(item.get("isOther")),
                    "isSecret": bool(item.get("isSecret"))}))
        if not questions or len(self._pending_requests) >= self.MAX_PENDING_REQUESTS:
            self._respond(rpc_id, result={"answers": {}})
            return
        request_id = "q-" + id_safe(rpc_id, 40)
        self._pending_requests[request_id] = {"rpc_id": rpc_id, "questions": questions}
        shown, truncated = _bounded_input({"questions": [question for _, question in questions]})
        self._emit("question", request_id=request_id, questions=shown.get("questions"), input=shown, input_truncated=truncated,
                   tool_use_id=_bounded(params.get("itemId") or "", 200) or None)

    def _answer_record(self, request_id, decision, pending):
        """``answers`` is keyed by the text, the id or the header of each question."""
        word = decision.strip().lower() if isinstance(decision, str) else decision
        given = decision.get("answers") if isinstance(decision, dict) else None
        declined = word is False or word in ("deny", "no", "decline")
        if not declined and (not given or not isinstance(given, dict)):
            raise ValueError("an answer to each question is required")
        answers = {}
        for question_id, question in pending["questions"]:
            chosen = []
            if not declined:
                names = question["question"], question_id, question["header"]
                value = next((given[name] for name in names if name and name in given), None)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("every question needs an answer")
                parts = [part.strip() for part in value.split(", ")]
                several = len(parts) > 1 and {*parts} <= {option["label"] for option in question["options"]}
                chosen = [part[:4000] for part in (parts if several else [value])]
            if question_id:
                answers[question_id] = {"answers": chosen}
        return {"id": pending["rpc_id"], "result": {"answers": answers}}
