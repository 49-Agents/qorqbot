from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import sys
import uuid
from typing import Callable

from qorqut_operations.errors import DomainError
from .client import (BOOTSTRAP_TIMEOUT, REQUEST_TIMEOUT, BootstrapClient, load_registration, path_has_symlink,
                     receipt_path as delivery_receipt_path, write_json_private, write_text_private)
from .transcript_snapshot import read_hook, run as snapshot_transcript
from .environment import bootstrap_environment_context
from qorqut_agentic.behavior.instructions import (ALWAYS_SKILLS, BOOTSTRAP_BUDGET, EXTENSION_REST_FILE,
                                                  FIRST_CONVERSATION_SKILLS, from_prepared, bootstrap_failure,
                                                  extension_notes, render_skills)
# This program starts for every prompt: what only some prompts use is imported where it is used.

LIFECYCLE_EVENTS = frozenset({"startup", "resume", "clear", "compact", "fork"})
# Characters. Claude Code saves longer than 10,000 to a file and shows the model only the first 2,000.
CLAUDE_HOOK_LIMIT = 9_500


def _join(*parts):
    return "\n\n".join(filter(None, parts))


def _emit(stream, value):
    stream.write(json.dumps(value, separators=(",", ":")) + "\n")
    stream.flush()


def _previous_receipt(path):
    if not path_has_symlink(path):
        try:
            return json.loads(path.read_text())
        except (ValueError, OSError):
            pass
    return {}


def extension_items(response, point):
    """The entries with a text that the bootstrap answer carries for ``point`` (``extension_hooks``)."""
    hooks = response.get("extension_hooks")
    items = hooks.get(point) if isinstance(hooks, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and all(
        isinstance(item.get(key), str) and item[key] for key in ("extension_id", "entry_id", "name", "text"))]


def following_length(response, point, instructions, recovering):
    """How many characters still follow a start's own texts: the extension notes for ``point``, all shown whole, and the
    line that ends a recovery (``_deliver``)."""
    try:
        texts = ["\n\n" + instructions.render("extension-hook-text", NAME=item["name"], TEXT=item["text"])
                 for item in extension_items(response, point)]
        if recovering:
            texts.append(instructions.render("startup-recovered"))
    except KeyError:
        return CLAUDE_HOOK_LIMIT  # unknown, so nothing optional is added
    return sum(map(len, texts))


def extension_texts(response, point, own, limit, instructions, workspace, client):
    """``own`` with the extension texts for ``point`` within ``limit``; the rest goes to a file the text names.
    What was delivered waits on ``client`` until the output is written."""
    items = extension_items(response, point)
    if not items:
        return own
    rest_file = EXTENSION_REST_FILE.format(point=point)
    try:
        text, rest, shown = extension_notes(instructions, own, [(item["name"], item["text"]) for item in items], limit,
                                            rest_file)
    except KeyError:
        return own  # a prepared snapshot older than these messages cannot frame them
    if rest is not None:
        write_text_private(workspace / rest_file, rest)
    delivered = [{"extension_id": item["extension_id"], "entry_id": item["entry_id"],
                  "place": "shown" if index < shown else "rest_file",
                  "text_sha256": hashlib.sha256(item["text"].encode("utf-8")).hexdigest()}
                 for index, item in enumerate(items)]
    client.extension_deliveries = [*(getattr(client, "extension_deliveries", None) or ()), (point, delivered)]
    return text


def message_turn(hook, workspace, runtime) -> bool:
    """Whether the prompt is the owner's own message; the checkpoint's continuation is not."""
    from .activity_hook import checkpoint_receipt, owner_prompt
    session_id = hook.get("session_id")
    state = {}
    if isinstance(session_id, str) and session_id.replace("-", "").replace("_", "").isalnum():
        try:
            state = checkpoint_receipt(workspace / ".qorqut/activity" / (session_id + ".checkpoint.json"))
        except (OSError, ValueError):
            pass
    return owner_prompt(hook.get("prompt"), state, runtime=runtime)


def prepare_with_retry(client, body):
    timeout = getattr(client, "timeout", BOOTSTRAP_TIMEOUT)
    try:
        client.timeout = min(timeout, BOOTSTRAP_TIMEOUT)
        response = client.post("/api/agent/bootstrap", body)
        if isinstance(response, dict) and response.get("ready") is False:
            error = response.get("error") or {}
            raise DomainError(error.get("code", "reprepare_required"),
                              error.get("message", "Preparation is unavailable"),
                              retryable=error.get("retryable") is True)
        return response
    finally:
        client.timeout = timeout


def clear_skill_gate(workspace, session_id, names):
    from .activity_hook import skill_gate_record, skill_gate_record_path, skill_gate_save
    gate = skill_gate_record_path(workspace, session_id)
    with skill_gate_record(gate) as record:
        read, refusals = record.get("read"), record.get("refusals")
        if isinstance(read, list):
            record["read"] = [name for name in read if name not in names]
        if isinstance(refusals, dict):
            record["refusals"] = {name: value for name, value in refusals.items() if name not in names}
        if isinstance(read, list) or isinstance(refusals, dict):
            skill_gate_save(gate, record)


def preferences_read_with(workspace):
    """How an agent reads its general preferences, as the start file's toolkit section names the helper."""
    request = '{"operation":"catalog.read_entry","arguments":{"ref":"user-preferences/preferences"}}'
    return f"send {request} on stdin to {shlex.quote(str(Path(workspace) / '.qorqut/agentic'))}"


def owner_rules_context(response, workspace, session_id, is_prompt, runtime, client, limit, source=None,
                        block_room=None):
    """The owner's preferences this conversation still lacks, staging on ``client`` the record to save and the skill gates
    to reset.

    Skills: a start without a record names every skill with preferences, otherwise the added, changed and removed ones.
    General preferences: their text when what the conversation holds (``owner_rules.held_preferences``; ``source`` is a
    start's lifecycle) is not the current one. Nothing undelivered is recorded as given, so a prompt retries it.

    ``block_room`` is the room for a notice that carries preference lines themselves
    (``owner_rules.with_preference_blocks``), given where a conversation of Ordubashy on Claude can be starting; a prompt
    starts one only while nothing was recorded as given."""
    from .owner_rules import (delivery_record, held_preferences, notice, preferences_notice, valid_preferences,
                              valid_rules, with_preference_blocks)
    rules = valid_rules(response.get("owner_rules"))
    preferences = valid_preferences(response.get("preferences"))
    if rules is None and preferences is None:
        return ""  # missing metadata is not an empty map
    path = workspace / ".qorqut/owner-rules" / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")
    if not rules and preferences is None and not path.exists():
        return ""
    try:
        with delivery_record(path) as record:
            previous, told = record["rules"], record.get("preferences")
            keep, line, changed, names = previous, "", [], []
            start = not record.present and not is_prompt
            if is_prompt and record.present:
                block_room = None
            if rules is not None:
                changed = sorted(name for name in previous.keys() | rules.keys()
                                 if previous.get(name) != rules.get(name))
                names = sorted(rules) if start else changed
                if block_room is not None and source == "compact":
                    # A compaction drops what a hook said at the start, so the start-held skills are told again.
                    names = sorted({*names, *(rules.keys() & set(ALWAYS_SKILLS))})
                line = notice(names, start=start, limit=limit)
                if line or not names:
                    keep = rules
            text, holds = "", told
            if preferences is not None:
                current, body = preferences
                holds = held_preferences(workspace, told, current, at_start=not is_prompt, resumed=source == "resume",
                                         codex_compaction=runtime == "codex" and source == "compact")
                if holds != current:
                    text = preferences_notice(body, preferences_read_with(workspace),
                                              limit=limit - len(line) - 2 if line else limit)
                    if text:
                        holds = current
            if line and block_room is not None:
                line = with_preference_blocks(workspace, names, rules, start=start, line=line, rest=text,
                                              limit=block_room)
            if line or text or record.damaged or holds != told:
                client.owner_rules_delivery = (path, {"rules": keep, **({"preferences": holds} if holds else {})})
            client.owner_rules_pending = (rules is not None and keep != rules
                                          or preferences is not None and holds != preferences[0])
            if line and runtime == "claude-code":
                client.owner_rules_gate = (workspace, session_id, changed)
    except (OSError, ValueError, TypeError, RecursionError):
        client.owner_rules_pending = True
        return ""
    return _join(line, text)


def handle_hook(hook: dict, registration_path: Path, *, runtime="claude-code", client_factory: Callable = BootstrapClient) -> tuple[dict, dict | None, BootstrapClient | None]:
    """``(hook output, delivery receipt or None, client)``."""
    event = hook.get("hook_event_name")
    if event not in {"SessionStart", "UserPromptSubmit"}:
        raise DomainError("unsupported_hook", "Unsupported Claude hook event")
    is_prompt = event == "UserPromptSubmit"
    lifecycle = "prompt" if is_prompt else hook.get("source", "startup")
    if lifecycle not in LIFECYCLE_EVENTS | {"prompt"}:
        raise DomainError("unsupported_hook", "Unsupported Claude lifecycle event")
    session_id = hook.get("session_id")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 200:
        raise DomainError("invalid_session", "Claude did not provide a valid session identifier")
    registration = load_registration(registration_path)
    from . import compaction_opening, handoff, notice_check, recovery
    workspace = Path(registration["workspace"])
    opening = None
    if is_prompt and registration.get("runtime_mode") != "terminal":
        try:
            opening = compaction_opening.pending(workspace, session_id, hook.get("prompt"))
        except (OSError, ValueError, KeyError, TypeError):
            opening = False
    if opening is False:
        return {"decision": "block", "reason": compaction_opening.WAIT}, None, None
    if runtime not in {"claude-code", "codex"}:
        raise DomainError("unsupported_runtime", "Unsupported agent CLI")
    receipt_path = delivery_receipt_path(registration, session_id)
    previous = _previous_receipt(receipt_path)
    last_id = (previous.get("effective_config_id")
               if previous.get("registration_id") == registration["registration_id"] else None)
    native = None
    try:
        from .native_binding import attest
        native = attest(hook, registration_path, runtime)
    except (DomainError, OSError, ValueError):
        pass  # the backend refuses unverified ownership; context can still be delivered
    if native:  # the chat view shows an attested session also while its bootstrap is pending
        snapshot_transcript(hook, registration_path, runtime=runtime)
    client = client_factory(registration)
    client.native = native
    if not is_prompt:
        notice_check.keep(registration, session_id, None)  # a new or compacted conversation holds nothing yet
    # An open recovery episode: the session still lacks its context, so ask for all of it.
    recovering = bool(recovery.read(registration, session_id))
    body = {"registration_id": registration["registration_id"], "session_id": session_id, "event": lifecycle,
            "last_effective_config_id": None if recovering else last_id, "runtime": runtime}
    # A system notice asks first whether the preparation this conversation holds still stands.
    system = is_prompt and opening is None and notice_check.system_notice(hook.get("prompt"), runtime)
    held = (notice_check.confirmed(client, registration, session_id, runtime, native, last_id)
            if system and native and not recovering else None)
    prepared = None if held else handoff.request(registration_path, registration, native, body, reuse=not system)
    client.handoff = prepared[1] if prepared else None
    if held:
        response = held
    elif prepared:
        response = prepared[0]
    else:
        response = prepare_with_retry(client, body)
        if native:
            from .binding import register_pending
            register_pending(registration_path, native)
    if hasattr(client, "timeout"):
        client.timeout = REQUEST_TIMEOUT
    if not isinstance(response, dict):
        raise DomainError("bootstrap_unavailable", "Bootstrap did not return a configuration object")
    if response.get("ready") is not True:
        error = response.get("error") or {}
        raise DomainError(error.get("code", "reprepare_required"),
                          error.get("message", "Agent preparation is not ready"))
    binding_error = response.get("inbox_binding_error")
    if not prepared and not held and native:
        if response.get("inbox_generation") is not None:
            from .binding import register
            try:
                register(registration_path, native, response)
            except (OSError, ValueError, DomainError):
                binding_error = "inbox_delivery_unavailable"
        else:  # nothing to bind: the queued repair would never be serviced
            from .binding import clear_pending
            clear_pending(registration_path, native)
    config_id = response.get("effective_config_id")
    if not isinstance(config_id, str) or len(config_id) > 100:
        raise DomainError("bootstrap_unavailable", "Bootstrap omitted its configuration digest")
    instructions = from_prepared(registration_path)
    # The hook says only what is particular to this session; rules and context are in AGENTS.md.
    setup = ""
    consumer = response.get("inbox_consumer_id")
    if consumer is not None and consumer != str(uuid.UUID(session_id)):
        raise DomainError("invalid_bootstrap", "Inbox consumer does not match this session")
    if binding_error:
        setup = ("Inbox notices are paused: " + binding_error
                 + ". Pending events remain available through your MCP inbox tools.")
    if response.get("activity_available"):
        setup += instructions.render("startup-session", SESSION_ID=session_id)
    coordinator = registration.get("operational_intake_enabled")
    extensions = response.get("extension_hooks")
    owner_extension = isinstance(extensions, dict) and bool(extensions.get("owner_message"))
    owner_turn = is_prompt and (coordinator or owner_extension) and message_turn(hook, workspace, runtime)
    # Without a prompt field (older clients) the origin is unknown, so the reminder stays.
    remind = is_prompt and (not coordinator or "prompt" not in hook or owner_turn)
    reminder = instructions.render("response-style-reminder").strip() if remind else ""
    if len(reminder) > 1000:
        raise DomainError("invalid_bootstrap", "Response style reminder exceeds its character budget")
    if remind and response.get("context_reads_available") is True:
        try:
            lookup = instructions.render("context-lookup-reminder").strip()
        except KeyError:  # an older prepared snapshot
            lookup = ""
        if len(lookup) > 1000:
            raise DomainError("invalid_bootstrap", "Context lookup reminder exceeds its character budget")
        reminder = _join(lookup, reminder)

    def short(key):
        value = response.get(key)
        return value.strip() if isinstance(value, str) and len(value) <= 1000 else ""

    first, resume_cut = short("first_conversation"), short("resume_cut_note")
    intake = instructions.render("operational-intake") if coordinator and remind else ""
    hook_limit = CLAUDE_HOOK_LIMIT if runtime == "claude-code" else BOOTSTRAP_BUDGET
    point = ("owner_message" if owner_turn and owner_extension else None) if is_prompt else "start"
    # A conversation starts with its session start, or with the first prompt after a start whose preparation was still
    # pending. Only then, for Ordubashy on Claude, may the notice carry preference lines themselves.
    starting = bool(coordinator) and runtime == "claude-code" and (recovering if is_prompt else lifecycle != "resume")
    context = response.get("mandatory_context")
    if isinstance(context, dict):
        context = context.get("rendered")
    changed = last_id != config_id or bool(response.get("refresh_required")) or recovering
    configuration_hash = None
    if not is_prompt or changed:
        # A changed configuration is not delivered again mid-conversation: AGENTS.md carries it to the next one.
        from qorqut.agents.context import MAX_CONTEXT_CHARACTERS
        if not isinstance(context, str) or not context.strip() or len(context) > MAX_CONTEXT_CHARACTERS:
            raise DomainError("invalid_bootstrap", "Mandatory bootstrap is missing or exceeds its character budget")
        configuration_hash = "sha256:" + hashlib.sha256(context.encode()).hexdigest()

    def rules_line(own):
        room = min(hook_limit, BOOTSTRAP_BUDGET) - len(own) - (2 if own else 0)
        return owner_rules_context(
            response, workspace, session_id, is_prompt, runtime, client, room, source=None if is_prompt else lifecycle,
            block_room=room - following_length(response, point, instructions, recovering) if starting else None)

    def bounded(text):
        if len(text) > BOOTSTRAP_BUDGET:
            raise DomainError("invalid_bootstrap", "Combined bootstrap exceeds its character budget")

    if is_prompt:
        rules = rules_line(_join(first, intake, reminder))
        text = _join(first, rules, intake, reminder)
        bounded(text)
        if point:
            text = extension_texts(response, point, text, hook_limit, instructions, workspace, client)
        if opening:
            client.compaction_opening = opening
        output = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}} if text else {}
    else:
        skill = (render_skills(instructions, workspace, runtime, names=FIRST_CONVERSATION_SKILLS)
                 if coordinator and first else "")
        inventory = bootstrap_environment_context(response.get("environment"), instructions=instructions,
                                                  max_chars=2400)
        rules = rules_line(_join(resume_cut, first, skill, setup, inventory))
        text = _join(resume_cut, first, rules, skill, setup, inventory)
        text = extension_texts(response, point, text, hook_limit, instructions, workspace, client)
        bounded(text)
        output = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        if runtime == "claude-code":
            output["hookSpecificOutput"]["reloadSkills"] = bool(response.get("reload_skills", True))
    if not held:
        undelivered = binding_error or getattr(client, "owner_rules_pending", False)
        client.preparation = None if undelivered else response
    if is_prompt and not changed:
        return output, None, client
    from qorqut_operations.contracts import utc_now
    receipt = {"registration_id": registration["registration_id"], "session_id": session_id,
               "effective_config_id": config_id, "bundle_hash": configuration_hash,
               "event": lifecycle, "emitted_at": utc_now(), "receipt_path": str(receipt_path)}
    return output, receipt, client


def _publish_opening(registration, opening, hook, diagnostics):
    from . import compaction_opening
    try:
        compaction_opening.publish(registration["workspace"], opening["handoff"], hook["session_id"])
    except (OSError, ValueError):
        diagnostics.write("The opening was emitted; its publication receipt could not be saved.\n")


def _record_rules(client, diagnostics):
    delivery = getattr(client, "owner_rules_delivery", None)
    if not delivery:
        return
    try:
        from .activity_hook import write_state
        from .owner_rules import delivery_record
        if gate := getattr(client, "owner_rules_gate", None):
            clear_skill_gate(*gate)
        path, delivered = delivery
        with delivery_record(path):
            write_state(path, delivered)
    except (OSError, ValueError, TypeError, RecursionError):
        client.preparation = None
        diagnostics.write("Preference delivery could not be recorded.\n")


def _deliver(hook, registration_path, registration, output, receipt, client, stream, diagnostics, runtime):
    """Write the output, then record what it delivered; returns the exit code."""
    if native := getattr(client, "native", None):
        from .handoff import read as read_state, same
        if not same(read_state(Path(registration["workspace"]) / ".qorqut/native-binding.json"), native):
            raise DomainError("inbox_generation_stale", "This hook belongs to a replaced native process")
    episode = None
    try:
        from .recovery import read
        episode = read(load_registration(registration_path), hook.get("session_id"))
        if episode and episode.get("told"):  # its end is news only to a conversation that was shown the failure
            specific = output.setdefault("hookSpecificOutput", {"hookEventName": hook["hook_event_name"]})
            specific["additionalContext"] = (specific.get("additionalContext", "")
                + from_prepared(registration_path).render("startup-recovered")).strip()
    except (OSError, ValueError, DomainError):
        pass
    text = json.dumps(output, separators=(",", ":")) + "\n"
    opening = getattr(client, "compaction_opening", None)
    if opening:
        from . import compaction_opening
        if not compaction_opening.release(registration["workspace"], opening, hook["session_id"]):
            raise DomainError("compaction_opening_changed",
                              "The prepared compaction opening changed before it was admitted")
    try:
        stream.write(text)
        stream.flush()
    except OSError:
        if not opening:
            raise
        diagnostics.write("Qorqut could not confirm publication of the admitted compaction opening.\n")
        return 1
    _record_rules(client, diagnostics)
    if hasattr(client, "preparation"):
        from . import notice_check
        notice_check.keep(registration, hook["session_id"], client.preparation)
    if opening:
        _publish_opening(registration, opening, hook, diagnostics)
    try:
        from .recovery import clear
        if episode:
            clear(load_registration(registration_path), hook.get("session_id"), failure_id=episode["failure_id"])
    except (OSError, ValueError, DomainError):
        diagnostics.write("Preparation recovery state could not be cleared.\n")
    from . import handoff
    prepared = getattr(client, "handoff", None)
    if prepared and not prepared.get("deferred"):
        from qorqut.installation import installation_config
        try:
            handoff.consume(Path(installation_config()["root"]), registration, prepared)
        except (OSError, ValueError, DomainError):
            diagnostics.write("Context was emitted; its local handoff receipt could not be saved.\n")

    def send(route, body):
        if prepared:
            handoff.queue(registration, prepared, route, body)
        else:
            client.post(route, body)

    if receipt:
        path = Path(receipt.pop("receipt_path"))
        try:
            write_json_private(path, receipt)
            send("/api/agent/bootstrap/receipt", receipt)
        except (DomainError, OSError, ValueError):
            diagnostics.write("Qorqut emitted context; its delivery receipt could not be recorded.\n")
    for point, delivered in getattr(client, "extension_deliveries", None) or ():
        try:
            send("/api/agent/extension-deliveries", {"registration_id": registration["registration_id"],
                 "session_id": hook.get("session_id"), "point": point, "deliveries": delivered})
        except (DomainError, OSError, ValueError):
            diagnostics.write("Qorqut emitted the notes of extensions; their delivery could not be recorded.\n")
    snapshot_transcript(hook, registration_path, runtime=runtime, diagnostics=diagnostics)
    return 0


def _mark_told(hook, registration_path, diagnostics):
    try:
        from .recovery import mark_told
        mark_told(load_registration(registration_path), hook.get("session_id"))
    except (OSError, ValueError, DomainError):
        diagnostics.write("Preparation recovery state could not be recorded.\n")


def _remember_failure(exc, code, hook, registration_path, runtime):
    from .recovery import record
    selected = load_registration(registration_path)
    from .handoff import read as read_state
    native = read_state(Path(selected["workspace"]) / ".qorqut/native-binding.json")
    session_id = hook.get("session_id")
    owner = native.get("owner") if native.get("session_id") == session_id else None
    # An earlier receipt covers a prompt whose refresh is only slow; a lifecycle event must deliver again.
    if code == "bootstrap_pending" and hook.get("hook_event_name") == "UserPromptSubmit":
        previous = _previous_receipt(delivery_receipt_path(selected, hook.get("session_id", "")))
        if (previous.get("registration_id") == selected["registration_id"]
                and previous.get("session_id") == session_id and previous.get("effective_config_id")):
            return
    if code not in {"inbox_generation_stale", "inbox_session_superseded"}:
        record(selected, session_id, runtime, code, owner=owner,
               details=exc.details if isinstance(exc, DomainError) else None)


def _report_failure(exc, hook, registration_path, registration, runtime, stream, diagnostics):
    domain = isinstance(exc, DomainError)
    code = exc.code if domain else "internal_error"
    message = exc.message if domain else "Cannot prepare the local bootstrap delivery"
    from .recovery import DENIALS
    denial = code in DENIALS
    try:
        reason = bootstrap_failure(from_prepared(registration_path), code=code, message=message,
            pending=code == "bootstrap_pending", denial=denial,
            temporary=code in {"bootstrap_unavailable", "busy"} or domain and exc.retryable)
    except (OSError, ValueError, KeyError):
        # Missing prepared instructions are an error, never permission to use another rule source.
        diagnostics.write("Prepared Agentic runtime instructions are unavailable.\n")
        stream.write(json.dumps({"decision": "block",
                                 "reason": "Prepared Agentic runtime instructions are unavailable"}) + "\n")
        return 0
    try:
        _remember_failure(exc, code, hook, registration_path, runtime)
    except (OSError, ValueError, DomainError):
        diagnostics.write("Preparation recovery state could not be recorded.\n")
    diagnostics.write(reason + "\n")
    is_prompt = hook.get("hook_event_name") == "UserPromptSubmit"
    replacement, marker = False, None
    if is_prompt and registration and registration.get("runtime_mode") != "terminal":
        from . import compaction_opening
        try:
            marker = compaction_opening.pending(registration["workspace"], hook.get("session_id"), hook.get("prompt"))
            replacement = marker is not None
        except (OSError, ValueError, KeyError, TypeError):
            replacement = True
    block = {"decision": "block", "reason": reason}
    if isinstance(marker, dict) and not denial:
        # The staged opening needs no bootstrap answer: admit it once with the notice, so a slow or pending refresh
        # cannot keep the replacement from starting.
        from . import compaction_opening
        try:
            released = compaction_opening.release(registration["workspace"], marker, hook["session_id"])
        except (OSError, ValueError, KeyError, TypeError):
            released = False
        if released:
            _emit(stream, {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": reason}})
            _mark_told(hook, registration_path, diagnostics)
            _publish_opening(registration, marker, hook, diagnostics)
            return 0
        result = block
    elif is_prompt and (denial or replacement):
        result = block
    else:
        result = {"hookSpecificOutput": {"hookEventName": hook.get("hook_event_name", "SessionStart"),
                                         "additionalContext": reason}}
    _emit(stream, result)
    if result is not block:  # a block is shown to the person, not to the conversation
        _mark_told(hook, registration_path, diagnostics)
    return 0


def run(hook: dict, registration_path: Path, *, stream=sys.stdout, diagnostics=sys.stderr,
        runtime="claude-code", client_factory: Callable = BootstrapClient) -> int:
    registration = None
    try:
        registration = load_registration(registration_path)
    except (DomainError, OSError, ValueError):
        pass
    try:
        output, receipt, client = handle_hook(hook, registration_path, runtime=runtime, client_factory=client_factory)
        if output.get("decision") == "block":
            _emit(stream, output)
            return 0
        return _deliver(hook, registration_path, registration, output, receipt, client, stream, diagnostics, runtime)
    except (DomainError, OSError, ValueError) as exc:
        return _report_failure(exc, hook, registration_path, registration, runtime, stream, diagnostics)


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepared agent bootstrap hook")
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--runtime", choices=("claude-code", "codex"), default="claude-code")
    args = parser.parse_args()
    try:
        hook = read_hook(4 * 1024 * 1024)
    except ValueError:
        # Malformed input cannot safely count as a nonblocking event.
        sys.stdout.write(json.dumps({"decision": "block", "reason": "Qorqut received invalid hook input"}) + "\n")
        return 0
    return run(hook, args.registration, runtime=args.runtime)


if __name__ == "__main__":
    raise SystemExit(main())
