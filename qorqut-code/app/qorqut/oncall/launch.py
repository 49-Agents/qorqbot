"""Start the On-call session's client, locked down: one function per client, so another harness can be added.

The client is an agent that acts for the owner, so it gets no shell, no files and no web of its own: only the tools of
On-call's MCP server. Claude Code is started with no built-in tools, only our server, none of the machine's settings (so no
hooks, no instruction files), no skills and our own system prompt. What the arguments promise is then checked against what
the client reports: before the session counts as started, its ``init`` record is read, and anything in the tool list that is
not ours closes the host. Codex is refused, because its own shell is not switched off.

The first ``init`` comes only with a first message, so the start sends ``PROBE_TEXT``: a command Claude Code answers by
itself, without a model request, and which stays out of the conversation the model reads.

The host, its control socket and the driver are the managed runtime's (``managed_runtime/launcher.py``, ``host.py``,
``claude_driver.py``), used as an Expert session uses them. ``OnCallClaudeSession`` is the driver with what On-call needs
in the host's event log: the tool list of every ``init``, the text of the model's replies and, in a call, that text while it
is being written.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from qorqut import agent_cli_launch
from qorqut.managed_runtime import clients as table
from qorqut.managed_runtime import model_catalog
from qorqut.managed_runtime import state as layout
from qorqut.managed_runtime.claude_driver import ClaudeSession
from qorqut.managed_runtime.client import HostClient, HostUnavailable
from qorqut_operations.contracts import DomainError

SERVER = "qorqbot"
TOOL_PREFIX = f"mcp__{SERVER}__"
ROUTE = "/mcp/oncall"
CLIENT = table.CLAUDE
MODELS = (("sonnet", "Sonnet"), ("haiku", "Haiku"))
DEFAULT_MODEL = "sonnet"
DEFAULT_EFFORT = "low"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DRIVER = "qorqut.oncall.launch:OnCallClaudeSession"
PROBE_TEXT = "/cost"
PROMPT_FILE = "system-prompt.md"
MCP_FILE = "mcp.json"
START_TIMEOUT = 45.0
CLOSE_TIMEOUT = 15.0
POLL_INTERVAL = 0.05
CALL_READY_SECONDS = 0.05           # not the host's 0.4: a client that ends early is seen by the check of its tools
HOST_GRACE_SECONDS = 10.0           # for the host to show up at all; on a busy machine the launcher's 2 are too few
REPLY_CHUNK = 16_000                # an event of the host's log is at most 64 KB; a longer reply travels in pieces
WORDS_SECONDS = 0.04                # what is written within this time travels as one event: the log holds 2,000
LOG = logging.getLogger(__name__)


_names: dict = {}                   # model id -> the name Claude Code gives it
_asking = threading.Lock()
_warned = threading.Event()


def models(on_new) -> list:
    """On-call's models under the names Claude Code gives them, as the pill of an agent's chat writes them. The client is asked
    beside the caller: until it has answered the names are the plain ones, and ``on_new()`` says that better ones are here."""
    if any(key not in _names for key, _ in MODELS) and _asking.acquire(blocking=False):
        threading.Thread(target=_ask_names, args=(on_new,), daemon=True).start()
    return [{"id": key, "name": _names.get(key, name)} for key, name in MODELS]


def _ask_names(on_new) -> None:
    try:
        found = (model_catalog.catalog(CLIENT) or {}).get("models") or []
        names = {model["id"]: model["label"] for model in found}
        if any(_names.get(key) != names[key] for key, _ in MODELS if key in names):
            _names.update(names)
            on_new()
    except Exception as error:              # the plain names stay; said once, not at every read of the state
        if not _warned.is_set():
            _warned.set()
            LOG.warning("On-call could not ask for its models' names: %s", error)
    finally:
        _asking.release()


class OnCallClaudeSession(ClaudeSession):
    """The managed Claude driver, with more events: ``client_tools`` {own, foreign, foreign_count, servers} for every
    ``init``, ``oncall_text`` {record, part, text} for each piece of text the model wrote to the owner and, when the client
    sends partial messages (``--include-partial-messages``), ``oncall_words`` {record, part, text} for what was just written
    of such a piece. A piece has one ``record`` and ``part`` in both.

    The CLI's order for one text block is its ``content_block_start``, the deltas, the ``assistant`` record with the whole
    block, ``content_block_stop``. A block whose record never comes (an interrupted reply) ends as what was written of it."""

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self._message = None                # the id of the model's message being streamed
        self._blocks: list = []             # its text blocks, in order
        self._words_at = float("-inf")      # when words were last sent
        self._words_due = None              # the timer that sends the waiting ones

    def _on_message(self, message):
        if message.get("type") != "stream_event":
            return super()._on_message(message)
        with self._lock:
            self._on_stream(message)

    def _on_system(self, message):
        if message.get("subtype") == "init":
            self._emit("client_tools", **tool_report(message))
        super()._on_system(message)

    def _on_stream(self, message):
        event = message.get("event")
        if message.get("parent_tool_use_id") is not None or not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "message_start":
            self._end_words()
            body = event.get("message") if isinstance(event.get("message"), dict) else {}
            identifier = body.get("id")
            self._message = str(identifier) if identifier and body.get("model") != "<synthetic>" else None
            self._blocks = []
        elif kind == "content_block_start" and self._message:
            block = event.get("content_block")
            if isinstance(block, dict) and block.get("type") == "text":
                self._blocks.append(_Block(event.get("index"), f"{self._message}.{event.get('index')}",
                                           str(block.get("text") or "")))
        elif kind == "content_block_delta":
            delta = event.get("delta")
            block = next((item for item in self._blocks if item.index == event.get("index")), None)
            if block and not block.whole and isinstance(delta, dict) and delta.get("type") == "text_delta":
                block.text += str(delta.get("text") or "")
                self._words_later()
        elif kind == "content_block_stop":
            self._send_words()
        elif kind == "message_stop":
            self._end_words()

    def _words_later(self):
        """Send the waiting words now, or when ``WORDS_SECONDS`` have passed since the last ones."""
        if self._words_due is not None:
            return
        wait = self._words_at + WORDS_SECONDS - time.monotonic()
        if wait <= 0:
            self._send_words()
            return
        self._words_due = threading.Timer(wait, self._words_timer)
        self._words_due.daemon = True
        self._words_due.start()

    def _words_timer(self):
        with self._lock:
            self._words_due = None
            self._send_words()

    def _send_words(self):
        for block in self._blocks:
            if block.whole or not block.text.strip():
                continue
            while block.sent < len(block.text):
                part = block.sent // REPLY_CHUNK
                piece = block.text[block.sent:(part + 1) * REPLY_CHUNK]
                self._emit("oncall_words", record=block.record, part=part, text=piece)
                block.sent += len(piece)
                self._words_at = time.monotonic()

    def _end_words(self):
        """No more is coming of the streamed message: a block without its record ends as written."""
        for block in self._blocks:
            if not block.whole:
                block.whole = True
                if block.text.strip():
                    self._say(block.record, reply_chunks(block.text))

    def _say(self, record, pieces):
        for part, text in enumerate(pieces):
            self._emit("oncall_text", record=record, part=part, text=text)

    def _on_assistant(self, message):
        super()._on_assistant(message)
        pieces = reply_text(message)
        if not pieces:
            return
        body, block = message.get("message"), None
        if self._message is not None and body.get("id") == self._message:
            # The next block with words still open; a blank one has no record. Else one already ended with these words.
            text = "".join(pieces)
            block = (next((item for item in self._blocks if not item.whole and item.text.strip()), None)
                     or next((item for item in self._blocks if item.text == text), None))
        if block is not None:
            block.whole = True
        self._say(block.record if block else str(message.get("uuid") or uuid.uuid4()), pieces)

    def _finish_turn(self, result, forced_error=None):
        self._end_words()
        super()._finish_turn(result, forced_error)

    def _finish_exit(self, code):
        with self._lock:
            if self._exit_code is None:
                self._end_words()
        super()._finish_exit(code)


@dataclass
class _Block:
    """One text block of a streamed message: how much of it was sent as words, and whether it was said whole."""

    index: object
    record: str
    text: str
    sent: int = 0
    whole: bool = False


def tool_report(message) -> dict:
    """What an ``init`` record says the client can call, ours told apart from everything else. A list that cannot be read
    counts as foreign, so the check fails closed."""
    tools, servers = message.get("tools"), message.get("mcp_servers")
    if not isinstance(tools, list) or not all(isinstance(item, str) for item in tools):
        tools = ["(unreadable tool list)"]
    foreign = [name for name in tools if not name.startswith(TOOL_PREFIX)]
    found = [{"name": str(item.get("name"))[:80], "status": str(item.get("status"))[:40]}
             for item in (servers if isinstance(servers, list) else []) if isinstance(item, dict)]
    return {"own": len(tools) - len(foreign), "foreign": [name[:80] for name in foreign[:20]],
            "foreign_count": len(foreign), "servers": found[:20]}


def tool_problem(report) -> DomainError | None:
    """What a tool report says is wrong, or None when it holds our server's tools and nothing else.

    ``tools_not_locked``: a tool or a server that is not On-call's own is offered; no session may go on with that.
    ``tools_unavailable``: nothing foreign, but our server cannot be reached. A start is refused; a running session says so
    and goes on."""
    servers = report.get("servers") if isinstance(report.get("servers"), list) else []
    others = [str(item.get("name")) for item in servers if item.get("name") != SERVER]
    if report.get("foreign_count") != 0 or others:
        names = ", ".join([*(report.get("foreign") or ()), *others]) or "unknown"
        return DomainError("tools_not_locked", "On-call was stopped: Claude Code reported tools besides On-call's own "
                                               f"({names}).")
    if not report.get("own") or len(servers) != 1 or servers[0].get("status") != "connected":
        return DomainError("tools_unavailable", "On-call was not started: Claude Code could not reach On-call's tools.")
    return None


def reply_text(message) -> list:
    """The pieces of text one ``assistant`` record shows the owner. Nothing for a subagent's record, a failed request or a
    line the CLI wrote itself (the answer to a local command, an error sentence)."""
    body = message.get("message")
    if (message.get("parent_tool_use_id") is not None or message.get("local_command_source") or message.get("error")
            or message.get("api_error") or message.get("is_api_error_message") or not isinstance(body, dict)
            or body.get("model") == "<synthetic>" or not isinstance(body.get("content"), list)):
        return []
    return reply_chunks("\n\n".join(
        block["text"] for block in body["content"]
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        and block["text"].strip()))


def reply_chunks(text) -> list:
    return [text[start:start + REPLY_CHUNK] for start in range(0, len(text), REPLY_CHUNK)]


@dataclass
class Started:
    """A running, checked client. ``client`` talks to exactly its host; events after ``cursor`` are the conversation's."""

    client: object
    state_dir: Path
    cursor: int


def start(*, client=CLIENT, **launch) -> Started:
    """Start the session's client with the launch function of ``client``. ``DomainError`` when it cannot run locked down."""
    function = LAUNCHERS.get(client)
    if function is None:
        raise DomainError("client_not_supported", "On-call cannot run on this client. It runs on Claude Code.")
    return function(**launch)


def start_codex(**_launch) -> Started:
    raise DomainError("client_not_supported", "On-call cannot run on Codex, because Codex's own shell is not switched off. "
                                              "It runs on Claude Code.")


def start_claude(*, session, state_dir, work_folder, system_prompt, credential, endpoint, cancelled, launcher=None,
                 timeout=START_TIMEOUT) -> Started:
    """Write the session's two files, start the host and check the tool list. Nothing is left running on any failure.

    ``session`` names the model and effort, ``endpoint`` is the service's address, ``cancelled`` is an Event a Stop sets."""
    deadline = time.monotonic() + timeout
    env = environment()
    executable = find_executable(env)
    if not executable:
        raise DomainError("cli_unavailable", "On-call needs Claude Code, which is not installed. It cannot run on Codex, "
                                             "because Codex's own shell is not switched off.")
    state_dir, work_folder = Path(state_dir), Path(work_folder)
    prompt, servers = work_folder / PROMPT_FILE, work_folder / MCP_FILE
    try:
        layout.private_directory(work_folder)
        layout.private_directory(state_dir)
        layout.write_private(prompt, system_prompt.encode("utf-8"))
        layout.write_json_private(servers, mcp_config(endpoint, credential))
    except (OSError, ValueError):
        raise DomainError("host_start_failed", "On-call's folder could not be written") from None
    extra = agent_cli_launch.for_executable(table.CLAUDE, executable)
    spec = {"agent_id": state_dir.name, "folder": str(work_folder), "executable": executable,
            "args": [*(extra.get("args") or ()), *claude_arguments(session, prompt, servers)],
            "env": {**env, **extra.get("env", {})}, "resume_session_id": None, "idle_seconds": 0, "client": table.CLAUDE,
            "driver": DRIVER, "permission_mode": table.DENY, "model": session.model, "effort": session.effort,
            **({"ready_seconds": CALL_READY_SECONDS} if session.call else {})}
    host = launcher or _launcher()
    try:
        verified = _ready_host(host, state_dir, spec, deadline, cancelled)
        connection = _connection(verified)
        cursor = _checked(connection, deadline, cancelled)
    except BaseException:
        close(state_dir, launcher=host)
        raise
    return Started(connection, state_dir, cursor)


LAUNCHERS = {table.CLAUDE: start_claude, table.CODEX: start_codex}


def claude_arguments(session, prompt, servers) -> list:
    """No built-in tools; only our MCP server, whose tools need no permission; no settings of the user, the project or the
    machine's folders (hooks, instruction files, memory); no skills; our system prompt."""
    return ["--tools", "", "--strict-mcp-config", "--mcp-config", str(servers), "--setting-sources", "",
            "--system-prompt-file", str(prompt), "--disable-slash-commands", "--allowedTools", f"mcp__{SERVER}",
            "--model", session.model, "--effort", session.effort,
            *(["--include-partial-messages"] if session.call else [])]


def mcp_config(endpoint, credential) -> dict:
    from qorqut.bootstrap.client import service_url

    return {"mcpServers": {SERVER: {"type": "http", "url": service_url(str(endpoint)) + ROUTE,
                                    "headers": {"Authorization": f"Bearer {credential}"}}}}


def environment() -> dict:
    """The client's environment, as an Expert session's is made (``expert_agents/runtime.py``): the owner's own variables,
    the installation's client home and search PATH, and the client's permanent settings."""
    env = agent_cli_launch.session_environment({})
    for name, value in agent_cli_launch.owner_variables().items():
        env.setdefault(name, value)
    if not env.get("CLAUDE_CONFIG_DIR") and os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    env["PATH"] = agent_cli_launch.session_path(env) or env.get("PATH") or os.defpath
    env.update(table.launch_environment(table.CLAUDE, own_compaction=False))
    # The variable would override ``--effort``; deferred tools would bring in a built-in search tool.
    env.update({"CLAUDECODE": None, "CLAUDE_CODE_EFFORT_LEVEL": None, "ENABLE_TOOL_SEARCH": "false"})
    return env


def find_executable(env):
    try:
        return agent_cli_launch.locate(table.CLAUDE, env)
    except Exception:  # noqa: BLE001 - not finding one is "not installed"
        return None


def close(state_dir, *, client=None, launcher=None) -> bool:
    """End the host in ``state_dir`` at once and wait for it to be gone; False when it is still there."""
    launcher = launcher or _launcher()
    if client is None:
        try:
            inspection = launcher.inspect_host(state_dir)
            if inspection.status == "running":
                client = _connection(inspection.host)
            elif inspection.status == "starting":   # never closes itself (no idle limit): ask it through its own socket
                client = HostClient(state_dir)
        except Exception:  # noqa: BLE001 - a host that cannot be inspected is only waited for
            client = None
    if client is not None:
        try:
            client.close("now")
        except HostUnavailable:
            pass
    gone = launcher.wait_until_gone(state_dir, CLOSE_TIMEOUT)
    if not gone:
        LOG.warning("The On-call host in %s did not end; its credential is revoked, so its tools no longer work", state_dir)
    return gone


def _launcher():
    from qorqut.managed_runtime import launcher
    return launcher


def _connection(host):
    found = getattr(host, "client", None)
    return found() if callable(found) else found


def _cancelled(cancelled):
    if cancelled.is_set():
        raise DomainError("session_closed", "On-call was stopped while it was starting")


def _ready_host(launcher, state_dir, spec, deadline, cancelled):
    while True:
        _cancelled(cancelled)
        try:
            host = launcher.start_host(state_dir, spec, timeout=max(1.0, deadline - time.monotonic()),
                                       grace=HOST_GRACE_SECONDS)
        except Exception as error:  # noqa: BLE001 - LaunchError and anything the launcher raised; its detail may carry paths
            reason = str(getattr(error, "reason", "") or "")
            LOG.warning("The On-call host did not start: %s", reason or type(error).__name__)
            raise DomainError("host_start_failed", "On-call could not be started"
                                                   + (f" ({reason})" if reason else "")) from None
        if getattr(host, "state", "ready") == "ready":
            return host
        if time.monotonic() >= deadline:
            raise DomainError("open_timeout", "On-call did not become ready in time", retryable=True)
        time.sleep(POLL_INTERVAL)


def _checked(client, deadline, cancelled) -> int:
    """Send the probe, read the tool list its ``init`` reports and wait for the probe to be over; the event cursor after it.

    ``DomainError`` when the list is not ours alone, when none comes, or when the client ends first."""
    probe = str(uuid.uuid4())
    report, finished, cursor, failure = None, False, 0, None
    try:
        reply = client.send(PROBE_TEXT, probe, False)
        if reply.get("status") != "ok":
            raise DomainError("host_start_failed", "On-call's client did not take its first command", retryable=True)
        while report is None or not finished:
            _cancelled(cancelled)
            batch = client.events(since=cursor)
            for event in batch.get("events") or ():
                kind = event.get("type")
                if kind == "client_tools":
                    report = event
                    problem = tool_problem(event)
                    if problem is not None:
                        raise problem
                elif kind == "turn_finished" and probe in (event.get("message_uuids") or ()):
                    finished = True
                    failure = event.get("error") if event.get("status") == "error" else None
                elif kind == "exited":
                    raise DomainError("host_start_failed", "Claude Code ended while On-call was starting")
            cursor = batch.get("next", cursor)
            if failure is not None and report is None:
                raise DomainError("host_start_failed", f"Claude Code could not start On-call: {str(failure)[:200]}")
            if report is None or not finished:
                if time.monotonic() >= deadline:
                    raise DomainError("open_timeout", "Claude Code did not report its tools in time", retryable=True)
                time.sleep(POLL_INTERVAL)
    except HostUnavailable:
        raise DomainError("host_start_failed", "On-call's client did not answer", retryable=True) from None
    return cursor
