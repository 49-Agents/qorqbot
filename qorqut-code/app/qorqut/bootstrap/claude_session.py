"""One SessionStart/UserPromptSubmit composer for both supported CLIs."""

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
from .transcript_snapshot import run as snapshot_transcript
from .environment import bootstrap_environment_context
from qorqut_agentic.behavior.instructions import (ALWAYS_SKILLS, BOOTSTRAP_BUDGET, EXTENSION_REST_FILE,
                                                  FIRST_CONVERSATION_SKILLS, from_prepared, bootstrap_failure,
                                                  extension_notes, render_skills)

LIFECYCLE_EVENTS = frozenset({"startup", "resume", "clear", "compact", "fork"})

# Claude Code saves hook output longer than 10,000 characters to a file and shows the model only its first 2,000.
CLAUDE_HOOK_LIMIT = 9_500


def extension_items(response, point):
    """The entries with a text that the bootstrap answer carries for ``point`` (``extension_hooks``)."""
    items = (response.get("extension_hooks") or {}).get(point) if isinstance(response.get("extension_hooks"), dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and all(
        isinstance(item.get(key), str) and item[key] for key in ("extension_id", "entry_id", "name", "text"))]


def following_length(response, point, instructions, recovering):
    """How many characters still follow a start's own texts: the extension notes for ``point``, all shown whole, and the
    line that ends a recovery (``run``)."""
    try:
        texts = ["\n\n" + instructions.render("extension-hook-text", NAME=item["name"], TEXT=item["text"])
                 for item in extension_items(response, point)]
        if recovering:
            texts.append(instructions.render("startup-recovered"))
    except KeyError:
        return CLAUDE_HOOK_LIMIT  # Unknown, so nothing optional is added.
    return sum(map(len, texts))


def extension_texts(response, point, own, limit, instructions, workspace, client):
    """``own`` followed by the texts the bootstrap answer carries for ``point`` (``extension_hooks``), within ``limit``.
    What does not fit goes to the point's rest file, which the text points to. The delivered entries wait on ``client``
    until the output is written. Without such texts ``own`` comes back as it is."""
    items = extension_items(response, point)
    if not items:
        return own
    rest_file = EXTENSION_REST_FILE.format(point=point)
    try:
        text, rest, count = extension_notes(instructions, own, [(item["name"], item["text"]) for item in items], limit,
                                            rest_file)
    except KeyError:
        return own  # A prepared snapshot from before these messages existed has nothing to frame them with.
    if rest is not None:
        write_text_private(workspace / rest_file, rest)
    delivered = [{"extension_id": item["extension_id"], "entry_id": item["entry_id"],
                  "place": "shown" if index < count else "rest_file",
                  "text_sha256": hashlib.sha256(item["text"].encode("utf-8")).hexdigest()}
                 for index, item in enumerate(items)]
    client.extension_deliveries = [*(getattr(client, "extension_deliveries", None) or ()), (point, delivered)]
    return text


def message_turn(hook, workspace, runtime) -> bool:
    """Whether this prompt is a message from the owner (the activity hook's ``owner_prompt``; Ordubashy's message to a
    worker is not one here), judged against the session's checkpoint receipt so the checkpoint's own continuation is not
    one."""
    from .activity_hook import checkpoint_receipt, owner_prompt
    session_id = hook.get("session_id")
    state = {}
    if isinstance(session_id, str) and session_id.replace("-", "").replace("_", "").isalnum():
        try:
            state = checkpoint_receipt(workspace / ".qorqut/activity" / (session_id + ".checkpoint.json"))
        except (OSError, ValueError):
            state = {}
    return owner_prompt(hook.get("prompt"), state, runtime=runtime)


def prepare_with_retry(client, body):
    """One budgeted request. Persistent helpers own background repair."""
    timeout = getattr(client, 'timeout', BOOTSTRAP_TIMEOUT)
    try:
        client.timeout = min(timeout, BOOTSTRAP_TIMEOUT)
        response = client.post('/api/agent/bootstrap',body)
        if isinstance(response,dict) and response.get('ready') is False:
            error = response.get('error') or {}
            raise DomainError(error.get('code','reprepare_required'),error.get('message','Preparation is unavailable'),
                retryable=error.get('retryable') is True)
        return response
    finally:
        client.timeout = timeout


def clear_skill_gate(workspace, session_id, names):
    """Forget the Claude skill-read gate entries of these changed skills in this conversation only."""
    from .activity_hook import skill_gate_record, skill_gate_record_path, skill_gate_save
    gate = skill_gate_record_path(workspace, session_id)
    with skill_gate_record(gate) as record:
        read = record.get('read')
        refusals = record.get('refusals')
        if isinstance(read, list):
            record['read'] = [name for name in read if name not in names]
        if isinstance(refusals, dict):
            record['refusals'] = {name: value for name, value in refusals.items() if name not in names}
        if isinstance(read, list) or isinstance(refusals, dict):
            skill_gate_save(gate, record)


def preferences_read_with(workspace):
    """How an agent reads its general preferences, as the start file's toolkit section names the helper."""
    request = '{"operation":"catalog.read_entry","arguments":{"ref":"user-preferences/preferences"}}'
    return f"send {request} on stdin to {shlex.quote(str(Path(workspace) / '.qorqut/agentic'))}"


def owner_rules_context(response, workspace, session_id, is_prompt, runtime, client, limit, source=None,
                        block_room=None):
    """Stage this conversation's preference delivery and reset changed Claude skill reads.

    Skills: a conversation with no delivered record gets the current line at a start. A start against a saved
    record announces only the added, changed and removed skills. Either way the Claude gate entries of the skills
    that differ from the record are reset in the same step: a resumed conversation without a record may have read
    a skill before it got its first preference. General preferences: the text is given when what the conversation
    holds (``owner_rules.held_preferences``; ``source`` is a start's lifecycle) is not the current one. Nothing is
    recorded as given unless it was delivered; otherwise the prompt hook retries the difference.

    ``block_room`` is the room for a notice that carries preference lines themselves
    (``owner_rules.with_preference_blocks``), given where a conversation of Ordubashy on Claude can be starting; a prompt
    starts one only while nothing was recorded as given."""
    from .owner_rules import (delivery_record, held_preferences, notice, preferences_notice, valid_preferences,
                              valid_rules, with_preference_blocks)
    rules = valid_rules(response.get('owner_rules'))
    preferences = valid_preferences(response.get('preferences'))
    if rules is None and preferences is None:
        return ''  # Missing metadata is not an empty delivered map.
    path = workspace / '.qorqut/owner-rules' / (hashlib.sha256(session_id.encode()).hexdigest() + '.json')
    if not rules and preferences is None and not path.exists():
        return ''
    try:
        with delivery_record(path) as record:
            previous, told = record['rules'], record.get('preferences')
            keep, line, changed, names = previous, '', [], []
            fresh = not record.present
            start = fresh and not is_prompt
            if is_prompt and not fresh:
                block_room = None
            if rules is not None:
                changed = sorted(name for name in previous.keys() | rules.keys() if previous.get(name) != rules.get(name))
                names = sorted(rules) if start else changed
                if block_room is not None and source == 'compact':
                    # A compaction drops what a hook said at the start, so the start-held skills are told again.
                    names = sorted({*names, *(rules.keys() & set(ALWAYS_SKILLS))})
                line = notice(names, start=start, limit=limit)
                if line or not names:
                    keep = rules
            text, holds = '', told
            if preferences is not None:
                current, body = preferences
                holds = held_preferences(workspace, told, current, at_start=not is_prompt, resumed=source == 'resume',
                                         codex_compaction=runtime == 'codex' and source == 'compact')
                if holds != current:
                    text = preferences_notice(body, preferences_read_with(workspace),
                                              limit=limit - len(line) - 2 if line else limit)
                    if text:
                        holds = current
            if line and block_room is not None:
                line = with_preference_blocks(workspace, names, rules, start=start, line=line, rest=text,
                                              limit=block_room)
            if line or text or record.damaged or holds != told:
                client.owner_rules_delivery = (path, {'rules': keep, **({'preferences': holds} if holds else {})})
            client.owner_rules_pending = (rules is not None and keep != rules
                                          or preferences is not None and holds != preferences[0])
            if line and runtime == 'claude-code':
                client.owner_rules_gate = (workspace, session_id, changed)
    except (OSError, ValueError, TypeError, RecursionError):
        client.owner_rules_pending = True
        return ''
    return '\n\n'.join(filter(None, (line, text)))


def handle_hook(hook: dict, registration_path: Path, *, runtime="claude-code", client_factory: Callable = BootstrapClient) -> tuple[dict, dict | None, BootstrapClient | None]:
    event = hook.get("hook_event_name")
    if event not in {"SessionStart", "UserPromptSubmit"}:
        raise DomainError("unsupported_hook", "Unsupported Claude hook event")
    lifecycle = hook.get("source", "startup") if event == "SessionStart" else "prompt"
    if lifecycle not in LIFECYCLE_EVENTS | {"prompt"}:
        raise DomainError("unsupported_hook", "Unsupported Claude lifecycle event")
    session_id = hook.get("session_id")
    if not isinstance(session_id, str) or not 1 <= len(session_id) <= 200:
        raise DomainError("invalid_session", "Claude did not provide a valid session identifier")
    registration = load_registration(registration_path)
    from . import compaction_opening
    workspace = Path(registration["workspace"])
    try:
        opening = (compaction_opening.pending(workspace, session_id, hook.get("prompt"))
                   if event == "UserPromptSubmit" and registration.get("runtime_mode") != "terminal" else None)
    except (OSError, ValueError, KeyError, TypeError):
        opening = False
    if opening is False:
        return {"decision": "block", "reason": compaction_opening.WAIT}, None, None
    if runtime not in {"claude-code", "codex"}:
        raise DomainError("unsupported_runtime", "Unsupported agent CLI")
    receipt_path = delivery_receipt_path(registration, session_id)
    last_id = None
    if not path_has_symlink(receipt_path) and receipt_path.is_file():
        try:
            receipt = json.loads(receipt_path.read_text())
            if receipt.get("registration_id") == registration["registration_id"]:
                last_id = receipt.get("effective_config_id")
        except (ValueError, OSError):
            pass
    native = None
    try:
        from .native_binding import attest
        native = attest(hook,registration_path,runtime)
    except (DomainError,OSError,ValueError):
        pass  # The backend refuses unverified ownership; context delivery can still proceed.
    if native:
        # Chat publication describes an attested local session, not successful
        # context preparation. A pending background bootstrap must not hide it.
        snapshot_transcript(hook, registration_path, runtime=runtime)
    client = client_factory(registration)
    client.native = native
    from . import handoff, notice_check, recovery
    if event == "SessionStart":
        notice_check.keep(registration, session_id, None)  # A new or compacted conversation holds nothing yet.
    # An open recovery episode means this session still lacks its context: ask for all of it and skip no part.
    recovering = bool(recovery.read(registration, session_id))
    body = {
        "registration_id": registration["registration_id"], "session_id": session_id,
        "event": lifecycle, "last_effective_config_id": None if recovering else last_id, "runtime": runtime,
    }
    # A system notice asks first whether the preparation this conversation holds still stands.
    notice = (event == "UserPromptSubmit" and opening is None
              and notice_check.system_notice(hook.get("prompt"), runtime))
    held = (notice_check.confirmed(client, registration, session_id, runtime, native, last_id)
            if notice and native and not recovering else None)
    prepared = None if held else handoff.request(registration_path, registration, native, body, reuse=not notice)
    client.handoff = prepared[1] if prepared else None
    if held:
        response = held
    elif prepared:
        response = prepared[0]
    else:
        response = prepare_with_retry(client, body)
        if native:
            from .binding import register_pending
            register_pending(registration_path,native)
    if hasattr(client, "timeout"):client.timeout = REQUEST_TIMEOUT
    if not isinstance(response, dict):
        raise DomainError("bootstrap_unavailable", "Bootstrap did not return a configuration object")
    if response.get("ready") is not True:
        error = response.get("error") or {}
        raise DomainError(error.get("code", "reprepare_required"), error.get("message", "Agent preparation is not ready"))
    binding_error = response.get('inbox_binding_error')
    if not prepared and native and response.get('inbox_generation') is not None:
        from .binding import register
        try:
            register(registration_path,native,response)
        except (OSError,ValueError,DomainError):
            binding_error = 'inbox_delivery_unavailable'
    elif not prepared and not held and native:
        # The response is final and there is no binding to record: the pending repair queued above would never be serviced.
        from .binding import clear_pending
        clear_pending(registration_path,native)
    config_id = response.get("effective_config_id")
    if not isinstance(config_id, str) or len(config_id) > 100:
        raise DomainError("bootstrap_unavailable", "Bootstrap omitted its configuration digest")
    instructions = from_prepared(registration_path)
    # What the hook itself says at a start is what exists only for this session: the inbox binding's outcome, the session id,
    # the environment names and, while the owner is new, the first-conversation line with its skill. The rules, the context
    # and the always-loaded skills are in AGENTS.md, written at preparation.
    setup = ""
    consumer = response.get("inbox_consumer_id")
    if consumer is not None and consumer != str(uuid.UUID(session_id)):
        raise DomainError("invalid_bootstrap", "Inbox consumer does not match this session")
    if binding_error:
        setup = 'Inbox notices are paused: ' + binding_error + '. Pending events remain available through your MCP inbox tools.'
    if response.get('activity_available'):
        setup += instructions.render("startup-session", SESSION_ID=session_id)
    is_prompt = event == "UserPromptSubmit"
    coordinator = registration.get("operational_intake_enabled")
    extensions = response.get("extension_hooks")
    owner_extension = isinstance(extensions, dict) and bool(extensions.get("owner_message"))
    owner_turn = is_prompt and (coordinator or owner_extension) and message_turn(hook, workspace, runtime)
    # Older clients can omit the prompt field. Keep the previous reminder when its origin is unknown.
    remind = is_prompt and (not coordinator or "prompt" not in hook or owner_turn)
    reminder = instructions.render("response-style-reminder").strip() if remind else ""
    if len(reminder) > 1000:
        raise DomainError("invalid_bootstrap", "Response style reminder exceeds its character budget")
    if remind and response.get("context_reads_available") is True:
        # A prepared snapshot from before this message existed has no such reminder.
        try:
            lookup = instructions.render("context-lookup-reminder").strip()
        except KeyError:
            lookup = ""
        if len(lookup) > 1000:
            raise DomainError("invalid_bootstrap", "Context lookup reminder exceeds its character budget")
        reminder = "\n\n".join(filter(None, (lookup, reminder)))
    # Ordubashy's FIRST CONVERSATION line goes first at a start and with each prompt while the owner is new; the operational-
    # intake reminder goes with each owner prompt.
    first = response.get('first_conversation')
    first = first.strip() if isinstance(first, str) and len(first) <= 1000 else ''
    resume_cut = response.get('resume_cut_note')
    resume_cut = resume_cut.strip() if isinstance(resume_cut, str) and len(resume_cut) <= 1000 else ''
    intake = instructions.render("operational-intake") if coordinator and remind else ''
    hook_limit = CLAUDE_HOOK_LIMIT if runtime == "claude-code" else BOOTSTRAP_BUDGET
    message = owner_turn and owner_extension
    # A conversation starts with its session start, or with the first prompt after a start whose preparation was still
    # pending. Only then, for Ordubashy on Claude, may the notice carry preference lines themselves.
    starting = bool(coordinator) and runtime == "claude-code" and (recovering if is_prompt else lifecycle != "resume")

    def room_for_blocks(point, room):
        return room - following_length(response, point, instructions, recovering) if starting else None

    context = response.get("mandatory_context")
    if isinstance(context, dict):
        context = context.get("rendered")
    changed = last_id != config_id or bool(response.get("refresh_required")) or recovering
    configuration_hash = None
    if not is_prompt or changed:
        # The session is recorded as having this configuration. A changed one is not delivered again mid-conversation: its
        # rules, context and skills reach the next conversation through AGENTS.md. Loaded here only: most prompts change nothing,
        # and each one starts this program again.
        from qorqut.agents.context import MAX_CONTEXT_CHARACTERS
        if not isinstance(context, str) or not context.strip() or len(context) > MAX_CONTEXT_CHARACTERS:
            raise DomainError("invalid_bootstrap", "Mandatory bootstrap is missing or exceeds its character budget")
        configuration_hash = "sha256:" + hashlib.sha256(context.encode()).hexdigest()
    if is_prompt:
        own = '\n\n'.join(filter(None, (first, intake, reminder)))
        room = min(hook_limit, BOOTSTRAP_BUDGET) - len(own) - (2 if own else 0)
        rules_notice = owner_rules_context(response, workspace, session_id, True, runtime, client, room,
                                           block_room=room_for_blocks("owner_message" if message else None, room))
        prompt_context = '\n\n'.join(filter(None, (first, rules_notice, intake, reminder)))
        if len(prompt_context) > BOOTSTRAP_BUDGET:
            raise DomainError("invalid_bootstrap", "Combined bootstrap exceeds its character budget")
        if message:
            prompt_context = extension_texts(response, "owner_message", prompt_context, hook_limit, instructions, workspace, client)
        if opening:
            client.compaction_opening = opening
        output = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": prompt_context}} if prompt_context else {}
    else:
        # While the owner is new, the get-set-up skill is loaded with the line, as it always was.
        skill = render_skills(instructions, workspace, runtime, names=FIRST_CONVERSATION_SKILLS) if coordinator and first else ''
        inventory = bootstrap_environment_context(response.get("environment"), instructions=instructions, max_chars=2400)
        own = '\n\n'.join(filter(None, (resume_cut, first, skill, setup, inventory)))
        room = min(hook_limit, BOOTSTRAP_BUDGET) - len(own) - (2 if own else 0)
        rules_notice = owner_rules_context(response, workspace, session_id, False, runtime, client, room, source=lifecycle,
                                           block_room=room_for_blocks("start", room))
        context = '\n\n'.join(filter(None, (resume_cut, first, rules_notice, skill, setup, inventory)))
        # The start texts of the agent's extensions follow Qorqbot's own: what does not fit the hook's room goes to a file.
        context = extension_texts(response, "start", context, hook_limit, instructions, workspace, client)
        if len(context) > BOOTSTRAP_BUDGET:
            raise DomainError("invalid_bootstrap", "Combined bootstrap exceeds its character budget")
        output = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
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
            stream.write(json.dumps(output, separators=(",", ":")) + "\n")
            stream.flush()
            return 0
        native = getattr(client,'native',None)
        if native:
            from .handoff import read as read_state, same
            if not same(read_state(Path(registration['workspace'])/'.qorqut/native-binding.json'),native):
                raise DomainError('inbox_generation_stale','This hook belongs to a replaced native process')
        episode = None
        try:
            from .recovery import read
            episode = read(load_registration(registration_path), hook.get('session_id'))
            if episode and episode.get('told'):  # Its end is news only to a conversation that was shown the failure.
                specific = output.setdefault('hookSpecificOutput', {'hookEventName': hook['hook_event_name']})
                specific['additionalContext'] = (specific.get('additionalContext', '') +
                    from_prepared(registration_path).render("startup-recovered")).strip()
        except (OSError, ValueError, DomainError):
            pass
        prepared_output = json.dumps(output, separators=(",", ":")) + "\n"
        opening = getattr(client, "compaction_opening", None)
        if opening:
            from . import compaction_opening
            if not compaction_opening.release(registration["workspace"], opening, hook["session_id"]):
                raise DomainError("compaction_opening_changed", "The prepared compaction opening changed before it was admitted")
        try:
            stream.write(prepared_output)
            stream.flush()
        except OSError:
            if not opening:
                raise
            diagnostics.write("Qorqut could not confirm publication of the admitted compaction opening.\n")
            return 1
        rules_delivery = getattr(client, 'owner_rules_delivery', None)
        if rules_delivery:
            try:
                from .activity_hook import write_state
                from .owner_rules import delivery_record
                gate = getattr(client, 'owner_rules_gate', None)
                if gate:
                    clear_skill_gate(*gate)
                path, delivered = rules_delivery
                with delivery_record(path):
                    write_state(path, delivered)
            except (OSError, ValueError, TypeError, RecursionError):
                client.preparation = None
                diagnostics.write('Preference delivery could not be recorded.\n')
        if hasattr(client, 'preparation'):
            from . import notice_check
            notice_check.keep(registration, hook['session_id'], client.preparation)
        if opening:
            try:
                compaction_opening.publish(registration["workspace"], opening["handoff"], hook["session_id"])
            except (OSError, ValueError):
                diagnostics.write("The opening was emitted; its publication receipt could not be saved.\n")
        try:
            from .recovery import clear
            if episode:
                clear(load_registration(registration_path), hook.get('session_id'), failure_id=episode['failure_id'])
        except (OSError, ValueError, DomainError):
            diagnostics.write('Preparation recovery state could not be cleared.\n')
        from . import handoff
        prepared = getattr(client,'handoff',None)
        if prepared and not prepared.get('deferred'):
            from qorqut.installation import installation_config
            try:
                handoff.consume(Path(installation_config()['root']),registration,prepared)
            except (OSError,ValueError,DomainError):
                diagnostics.write('Context was emitted; its local handoff receipt could not be saved.\n')
        if receipt:
            path = Path(receipt.pop("receipt_path"))
            try:
                write_json_private(path, receipt)
                if prepared:
                    handoff.queue(registration,prepared,"/api/agent/bootstrap/receipt",receipt)
                else:
                    client.post("/api/agent/bootstrap/receipt", receipt)
            except (DomainError, OSError, ValueError):
                diagnostics.write("Qorqut emitted context; its delivery receipt could not be recorded.\n")
        for point, delivered in getattr(client, 'extension_deliveries', None) or ():
            body = {'registration_id': registration['registration_id'], 'session_id': hook.get('session_id'),
                    'point': point, 'deliveries': delivered}
            try:
                if prepared:
                    handoff.queue(registration, prepared, '/api/agent/extension-deliveries', body)
                else:
                    client.post('/api/agent/extension-deliveries', body)
            except (DomainError, OSError, ValueError):
                diagnostics.write("Qorqut emitted the notes of extensions; their delivery could not be recorded.\n")
        snapshot_transcript(hook, registration_path, runtime=runtime, diagnostics=diagnostics)
        return 0
    except (DomainError, OSError, ValueError) as exc:
        code = exc.code if isinstance(exc, DomainError) else "internal_error"
        message = exc.message if isinstance(exc, DomainError) else "Cannot prepare the local bootstrap delivery"
        from .recovery import DENIALS
        denial = code in DENIALS
        pending = code == 'bootstrap_pending'
        temporary = code in {'bootstrap_unavailable','busy'} or isinstance(exc,DomainError) and exc.retryable
        try:
            reason = bootstrap_failure(from_prepared(registration_path), code=code, message=message,
                pending=pending, denial=denial, temporary=temporary)
        except (OSError, ValueError, KeyError):
            # Missing prepared instructions are an error, never permission to use another rule source.
            diagnostics.write("Prepared Agentic runtime instructions are unavailable.\n")
            stream.write(json.dumps({"decision": "block", "reason": "Prepared Agentic runtime instructions are unavailable"}) + "\n")
            return 0
        try:
            from .recovery import record
            selected = load_registration(registration_path)
            from .handoff import read as read_state
            native = read_state(Path(selected['workspace'])/'.qorqut/native-binding.json')
            owner = native.get('owner') if native.get('session_id') == hook.get('session_id') else None
            receipt_path = delivery_receipt_path(selected, hook.get('session_id', ''))
            delivered = False
            # An earlier receipt covers a prompt whose refresh is only slow. A lifecycle event such as a compaction
            # has to deliver again, so it keeps its recovery episode whatever this session received before.
            if pending and hook.get('hook_event_name') == 'UserPromptSubmit' and not path_has_symlink(receipt_path):
                try:
                    previous = json.loads(receipt_path.read_text())
                    delivered = (previous.get('registration_id') == selected['registration_id']
                                 and previous.get('session_id') == hook.get('session_id')
                                 and bool(previous.get('effective_config_id')))
                except (OSError, ValueError):
                    pass
            if code not in {'inbox_generation_stale','inbox_session_superseded'} and not delivered:
                record(selected, hook.get('session_id'), runtime, code, owner=owner,
                    details=exc.details if isinstance(exc,DomainError) else None)
        except (OSError, ValueError, DomainError):
            diagnostics.write('Preparation recovery state could not be recorded.\n')
        diagnostics.write(reason + "\n")

        def shown():
            try:
                from .recovery import mark_told
                mark_told(load_registration(registration_path), hook.get('session_id'))
            except (OSError, ValueError, DomainError):
                diagnostics.write('Preparation recovery state could not be recorded.\n')

        replacement, marker = False, None
        if (hook.get("hook_event_name") == "UserPromptSubmit" and registration
                and registration.get("runtime_mode") != "terminal"):
            from . import compaction_opening
            try:
                marker = compaction_opening.pending(registration["workspace"], hook.get("session_id"), hook.get("prompt"))
                replacement = marker is not None
            except (OSError, ValueError, KeyError, TypeError):
                replacement = True
        if isinstance(marker, dict) and not denial:
            # The exact staged opening needs no bootstrap answer: the agent's instructions are in its start file. Admit it
            # once with the failure notice, so a slow or pending refresh cannot keep the replacement from starting.
            from . import compaction_opening
            try:
                released = compaction_opening.release(registration["workspace"], marker, hook["session_id"])
            except (OSError, ValueError, KeyError, TypeError):
                released = False
            if released:
                result = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": reason}}
                stream.write(json.dumps(result, separators=(",", ":")) + "\n")
                stream.flush()
                shown()
                try:
                    compaction_opening.publish(registration["workspace"], marker["handoff"], hook["session_id"])
                except (OSError, ValueError):
                    diagnostics.write("The opening was emitted; its publication receipt could not be saved.\n")
                return 0
            result = {"decision": "block", "reason": reason}
        elif hook.get("hook_event_name") == "UserPromptSubmit" and (denial or replacement):
            result = {"decision": "block", "reason": reason}
        else:
            result = {"hookSpecificOutput": {"hookEventName": hook.get("hook_event_name", "SessionStart"), "additionalContext": reason}}
        stream.write(json.dumps(result, separators=(",", ":")) + "\n")
        stream.flush()
        if "hookSpecificOutput" in result:  # A block is shown to the person, not to the conversation.
            shown()
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepared agent bootstrap hook")
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--runtime", choices=("claude-code", "codex"), default="claude-code")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("Hook input exceeds its limit")
        hook = json.loads(raw)
        if not isinstance(hook, dict):
            raise ValueError("Hook input must be an object")
    except ValueError:
        # Malformed input cannot safely be classified as a nonblocking lifecycle event.
        sys.stdout.write(json.dumps({"decision": "block", "reason": "Qorqut received invalid hook input"}) + "\n")
        return 0
    return run(hook, args.registration, runtime=args.runtime)


if __name__ == "__main__":
    raise SystemExit(main())
