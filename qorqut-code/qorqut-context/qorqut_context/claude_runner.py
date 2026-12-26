from __future__ import annotations

import json
from pathlib import Path
import re
import socket
import sys
import threading

from qorqut_system import channel

from .runner import (DATA_NOTICE, AppServerRunner, RunnerError, RunResult, Turn, launch_overrides, model_error, require,
                     run_turn)
from .schema import encode, refuse
from .usage import Usage

SERVER = "context"
USAGE_SOURCE = "claude-stream-json/result"


def is_claude(config):
    return Path(config.executable).name in ("claude", "claude.exe")


def served_model(requested, observed):
    """The requested model when the client reports it, or the full model that a requested alias stands for."""
    if not isinstance(observed, str) or not observed:
        return requested
    alias = re.fullmatch(r"(opus|sonnet|haiku|fable)(\[[0-9a-z]+\])?", requested or "")
    if alias and observed.startswith(f"claude-{alias[1]}-") and observed.endswith(alias[2] or ""):
        return requested
    return observed


class ClaudeTurn(Turn):
    EOF = "Claude ended without a result"
    TOO_LONG = "Claude protocol message exceeds the configured byte limit"
    MALFORMED = "Malformed Claude stream-json record"
    PIPE_FAILED = "Claude output pipe failed"
    decode = staticmethod(json.loads)

    def __post_init__(self):
        super().__post_init__()
        self.identities = {"stage": self.stage, "runner": "claude", **self.config.identity()}
        self.allowed = [f"mcp__{SERVER}__{spec['name']}" for spec in self.definitions]
        self.server, self.calls = None, 0

    def offer_tools(self):
        """The arguments that make the client start the relay, which passes every tool call to this process."""
        address, definitions, configuration = (self.scratch / name for name in ("tools.sock", "tools.json", "mcp.json"))
        definitions.write_text(json.dumps(self.definitions, ensure_ascii=False))
        relay = Path(__file__).with_name("claude_tools.py")
        configuration.write_text(json.dumps({"mcpServers": {SERVER: {
            "type": "stdio", "command": sys.executable,
            "args": ["-I", "-B", str(relay), str(address), str(definitions)]}}}))
        self.server = channel.listen_here(str(address), backlog=8, mode=0o600, timeout=0.2)
        threading.Thread(target=self.serve, daemon=True).start()
        return ["--mcp-config", str(configuration), "--allowedTools", ",".join(self.allowed)]

    def serve(self):
        while not self.stopped.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with connection:
                try:
                    data = bytearray()
                    while not data.endswith(b"\n") and (chunk := connection.recv(65536)):
                        data.extend(chunk)
                        if len(data) > self.config.payload_bytes:
                            raise ValueError("Tool request exceeds the payload limit")
                    reply = self.answer(json.loads(data))
                except (ValueError, OSError) as error:
                    reply = self.fail(self.failure or "Malformed relay request", str(error)[:200])
                try:
                    connection.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
                except OSError:
                    pass

    def fail(self, failure, text):
        self.failure = failure
        return {"ok": False, "text": text}

    def answer(self, request):
        name, arguments = request.get("name"), request.get("arguments")
        if name not in self.names:
            return self.fail("Claude requested an unregistered tool", "Unknown tool")
        if self.calls >= self.config.tool_calls:
            return self.fail("Propagation application tool-call limit exceeded",
                             "The tool-call limit is reached; finish now")
        self.calls += 1
        result = self.tools.dispatch(name, arguments)
        if len(encode(result)) > self.config.tool_response_bytes:
            return self.fail("Application tool response exceeds the configured byte limit",
                             "The tool response exceeds its byte limit")
        self.log.write("tool_call", call=self.calls, tool=name, arguments=arguments, result=result)
        return {"ok": bool(result.get("ok")), "text": json.dumps(result, ensure_ascii=False)}

    def run(self):
        config, schema = self.config, self.output_schema
        self.start([
            "-p", "--model", config.model, "--effort", {"none": "low", "minimal": "low"}.get(config.effort, config.effort),
            "--output-format", "stream-json", "--verbose", "--tools", "", "--setting-sources", "",
            "--strict-mcp-config", "--no-session-persistence", "--permission-mode", "dontAsk",
            "--system-prompt", f"{self.instructions}\n\n{DATA_NOTICE}",
            *(() if schema is None else ("--json-schema", json.dumps(schema, ensure_ascii=False))),
            *(self.offer_tools() if self.definitions else ())],
            # The client must not take itself for a part of an outer session, or keep a memory of this turn.
            dropped=("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_AGENT_SDK_VERSION"),
            CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
        self.identity(executable="claude", tools=self.allowed)
        with refuse(OSError, "Claude input pipe failed", RunnerError):
            self.process.stdin.write(json.dumps(self.payload, ensure_ascii=False).encode())
            self.process.stdin.close()
        session = observed = None
        while (value := self.receive()).get("type") != "result":
            if value.get("type") == "system" and value.get("subtype") == "init":
                session, observed = value.get("session_id"), value.get("model")
                self.check_start(value, session, observed)
            else:
                self.log.write("record", record=value)
        self.log.write("result", **{name: value.get(name) for name in (
            "subtype", "is_error", "result", "usage", "total_cost_usd", "num_turns")})
        usage = _usage(value, session)
        if usage and self.on_usage:
            self.on_usage(usage)
        if value.get("is_error") or value.get("subtype") != "success":
            raise model_error("Claude", value.get("result") if value.get("is_error") else None)
        require(not self.failure, self.failure)
        structured = None if schema is None else value.get("structured_output")
        output = value.get("result") or "" if structured is None else json.dumps(structured, ensure_ascii=False)
        self.identity(status="completed", application_tool_calls=self.calls)
        return RunResult("completed", output, session or "", session or "", served_model(config.model, observed), usage)

    def check_start(self, record, session, observed):
        """The client must report the event's tools and no other; with an output schema it adds its answer tool."""
        offered, version = sorted(record.get("tools") or []), record.get("claude_code_version")
        servers = {item.get("name"): item.get("status") for item in record.get("mcp_servers") or []}
        self.log.write("init", model=observed, tools=offered, mcp_servers=servers, cli_version=version,
                       permission_mode=record.get("permissionMode"))
        require(offered == sorted([*self.allowed, *(() if self.output_schema is None else ("StructuredOutput",))]),
                "Claude offered tools other than the event's Context tools")
        require(not self.definitions or servers.get(SERVER) == "connected", "The Context tool relay did not connect")
        # A session is this one turn; usage is accepted only for an announced thread and turn.
        self.identity(thread_id=session, turn_id=session, observed_model=observed, cli_version=version,
                      application_tools=len(self.allowed))

    def close(self):
        super().close()
        if self.server:
            self.server.close()


def _usage(final, session):
    counters = final.get("usage")
    if not isinstance(counters, dict):
        return None
    fresh, cached, created, output = values = [counters.get(name, 0) for name in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")]
    if not all(type(value) is int and value >= 0 for value in values):
        return None
    cost = final.get("total_cost_usd")
    return Usage(input_tokens=fresh + cached + created, cached_input_tokens=cached, output_tokens=output,
                 total_tokens=sum(values), cost_usd=float(cost) if isinstance(cost, (int, float)) and cost >= 0 else None,
                 thread_id=session, turn_id=session, source=USAGE_SOURCE)


class ClaudeRunner:
    def __init__(self, config, *, environment=None, arguments=()):
        require(is_claude(config), "The Claude runner needs the claude executable")
        require(config.service_tier == "default", "The Claude runner has no service tiers")
        self.config = config
        self.environment, self.arguments = launch_overrides(environment, arguments)

    def run(self, *, stage, instructions, payload, directory, tools=None, output_schema=None, on_identity=None,
            on_usage=None):
        return run_turn(ClaudeTurn, self, stage, instructions, payload, directory, tools, output_schema, on_identity,
                        on_usage)


def runner_for(config):
    return (ClaudeRunner if is_claude(config) else AppServerRunner)(config)
