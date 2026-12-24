"""Task presentation types, independent of the owner-request assignment contract.

The existing JSON payload stores these typed attributes under an engine-owned key
that cannot be a custom field name. Public reads/writes expose normal Task fields;
custom-field replacement never overwrites them. All changes use Task revisions,
prepared plans, history and notifications. No separate Story/Customer/Email record exists.

A Customer keeps a person/company kind, one free-text state label and a small contact
profile in the same payload. They are valid only for the Customer type and never move
the Task: the state is a label, not a lifecycle state.

Every type also holds two short lines that are the Task's own record of where it stands: ``status_line`` is what the owner
is told (shown wherever the Task is shown, so nobody keeps a second copy of it), and ``next_step`` is the one pending
action. Both are single lines stored only while they hold something.

A delegated Task may carry a ``plan``: the ordered step instructions its worker follows. The Task holds the plan as it
was handed over; where the work stands on it is the host's reading (see ``TaskOperations.plan_steps``).
A step is its instruction text, or ``{text, notify, check, context, hooks}`` when it carries any of them: a notify tag (tell
the coordinator when the step starts, is done, or both), a check (what finishes it besides the worker's word), context (up
to eight sources handed over with the step) or hooks (actions run when something happens to the step). The rules for these
four are the workflow engine's, restated here. A step with none is stored as the plain text, so a plan without them is
stored exactly as before steps could carry any.
``queue_rank`` orders a worker's open Tasks: lower comes first, and a Task without one sorts as zero.
``plan_template`` names the saved plan the steps were copied from at hand-over, when there was one; the Task's own plan
is what is worked, so later changes to the template never reach it.
``record_type`` names a record type an extension adds on top of the Task's type (see ``record_types``); it is stored only
while set, and the type's extra values are ordinary custom fields.
"""

from qorqut_agentic.behavior.tool_help import text as instruction_text
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
import json
import re
import unicodedata

from qorqut_operations import owner_text
from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks.record_types import TYPE_ID

TYPES = ("task", "story", "customer", "email")
KEY = "$task"
CUSTOMER_KINDS = ("person", "company")
STATE_LIMIT = 120
NOTES_LIMIT = 20000
PROFILE_LIMITS = {"company": 500, "contact_name": 500, "email": 500, "phone": 500, "website": 500, "notes": NOTES_LIMIT}
LINE_LIMIT = 240
PLAN_STEP_LIMIT = 30
PLAN_TEXT_LIMIT = 1000
POSITIONS = ("last", "next")
DEFAULTS = {"task_type": "task", "overview": "", "email_conversation_id": None,
            "customer_kind": None, "customer_state": "", "customer_profile": {},
            "status_line": "", "next_step": "", "plan": [], "queue_rank": None, "plan_template": None,
            "record_type": None}
# Stored whenever the Task is not all-default, exactly as before Customers existed, so a repeated write of an older
# Story or Email Task stays a no-op. The customer attributes are stored only while they hold something.
STORED_ALWAYS = ("task_type", "overview", "email_conversation_id")
CUSTOMER = ("customer_kind", "customer_state", "customer_profile")
LINES = ("status_line", "next_step")
# The owner reads the status line, so it names things in words. A record identifier in it is a sign that working detail
# was pasted where a sentence belongs.
IDENTIFIER = owner_text.RECORD_ID

KIND_SCHEMA = {"anyOf": [{"enum": list(CUSTOMER_KINDS)}, {"type": "null"}],
               "description": instruction_text('types-person-or-company-for-a-customer-a-new')}
# The raw bound only limits payload size; the 120-character limit applies after whitespace normalization.
STATE_SCHEMA = {"type": "string", "maxLength": 1000,
                "description": instruction_text('types-free-text-customer-label-of-at-most-120')}
PROFILE_SCHEMA = {"type": "object", "additionalProperties": False,
                  "properties": {name: {"type": "string", "maxLength": limit} for name, limit in PROFILE_LIMITS.items()},
                  "description": instruction_text('types-customer-contact-profile-replaced-as-a-whole-the')}
# These descriptions are literal: a key in the tool-instruction catalog would have to be adopted by every installed
# catalog before the engine could start.
STATUS_LINE_SCHEMA = {"type": "string", "maxLength": 1000,
                      "description": f"Where this Task stands now, in one plain sentence of at most {LINE_LIMIT} characters written "
                                     "for the owner. Replaced as a whole; it is the text shown for the Task, so do not repeat it "
                                     "elsewhere. No record identifiers. Empty clears it."}
NEXT_STEP_SCHEMA = {"type": "string", "maxLength": 1000,
                    "description": f"The one pending action on this Task and who takes it, at most {LINE_LIMIT} characters. "
                                   "Replaced as a whole; empty when nothing is pending."}
RECORD_TYPE_SCHEMA = {"anyOf": [{"type": "string", "pattern": TYPE_ID.pattern}, {"type": "null"}],
                      "description": "A record type an extension adds, by its id from tasks_config_get record_types. It sets "
                                     "task_type to the type's base. Its extra fields go in fields, together with the Task's "
                                     "other custom fields, because fields is replaced as a whole. Null clears it."}
# The fields a plan step may carry beside its text, in the order the engine names them.
STEP_FIELDS = ("notify", "check", "context", "hooks")
NOTIFY_TAGS = ("start", "done", "both")
# What finishes a step besides the worker's word, and the one field that may name the check's target. A ``tool`` check
# names a package tool, ``package-id/entry-id``: the engine runs it when the step is marked done. A ``file`` check
# names its target either as a path or as a registered note's ``document_id``, never both.
CHECK_TARGETS = {"review": None, "signoff": "signoff_id", "task": "task_id", "file": "path", "tool": "tool"}
TARGET_LIMITS = {"signoff_id": 100, "task_id": 100, "path": 1000, "document_id": 100}
# A reference to an entry of the instruction store, as the workflow engine writes it (restated, as the other limits are).
REF = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}")
REF_PATTERN = REF.pattern
# The step id the engine gives a plan's step by its place: ``s1``, ``s2``, ...
STEP_ID = re.compile(r"s([1-9][0-9]*)")
CONTEXT_LIMIT = 8
CONTEXT_KINDS = ("ref", "from_step", "tool")
HOOK_EVENTS = ("started", "done", "submitted", "approved", "returned", "skipped")
HOOK_ACTIONS = ("text", "text_ref", "tool", "notify")
HOOK_RECIPIENTS = ("coordinator", "agent", "starter")
HOOK_ACTION_LIMIT = 5
HOOK_TEXT_LIMIT = 4000
# One step with all its fields, serialized.
STEP_OBJECT_LIMIT = 4000
NOTIFY_SCHEMA = {"enum": list(NOTIFY_TAGS),
                 "description": "Tell the coordinator about this step: start (when it becomes the step in hand), done (when "
                                "it is finished) or both. Left out, nobody is told. The start of the first step is the "
                                "hand-over itself and is not announced, and neither is a step that becomes current by being "
                                "added."}
CHECK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["kind"],
                "properties": {"kind": {"enum": list(CHECK_TARGETS)},
                               **{name: {"type": "string", "minLength": 1, "maxLength": limit}
                                  for name, limit in TARGET_LIMITS.items()},
                               "tool": {"type": "string", "pattern": REF_PATTERN}},
                "description": "What finishes this step besides the worker saying so. review: the coordinator confirms it. "
                               "signoff: the owner has responded to the Signoff signoff_id (approved or answered it, "
                               "whatever the answer says; a rejected or cancelled one never passes). task: another Task, "
                               "task_id, is done. file: the file at path exists in the worker's own agent folder or the "
                               "Task's project folder and is not empty, or the note named by document_id is a registered, "
                               "unarchived note of the Task's project. tool: the package tool named in tool, "
                               "package-id/entry-id, is run when the worker marks the step done and must pass it; its "
                               "feedback comes back to the worker when it does not. Name only the field of the chosen kind; "
                               "left out, the worker names it as evidence when marking the step done (not for tool, which "
                               "always names its tool)."}
CONTEXT_SCHEMA = {"type": "array", "minItems": 1, "maxItems": CONTEXT_LIMIT,
                  "items": {"type": "object", "additionalProperties": False, "minProperties": 1, "maxProperties": 1,
                            "properties": {"ref": {"type": "string", "pattern": REF_PATTERN},
                                           "from_step": {"type": "string", "pattern": STEP_ID.pattern},
                                           "tool": {"type": "string", "pattern": REF_PATTERN}}},
                  "description": f"What is handed over with the step when it becomes the step in hand, up to {CONTEXT_LIMIT} "
                                 "sources, each one of: ref (a saved text of the instruction store, package-id/entry-id, "
                                 "frozen when the plan starts), from_step (an earlier step of this plan, s1, s2, ...: its note "
                                 "and output), tool (a package tool, package-id/entry-id, run once when the step becomes "
                                 "the step in hand; its answer is the context)."}
HOOKS_SCHEMA = {"type": "object", "additionalProperties": False,
                "properties": {event: {"type": "array", "minItems": 1, "maxItems": HOOK_ACTION_LIMIT,
                                       "items": {"type": "object", "additionalProperties": False, "minProperties": 1,
                                                 "maxProperties": 1,
                                                 "properties": {"text": {"type": "string", "minLength": 1,
                                                                         "maxLength": HOOK_TEXT_LIMIT},
                                                                "text_ref": {"type": "string", "pattern": REF_PATTERN},
                                                                "tool": {"type": "string", "pattern": REF_PATTERN},
                                                                "notify": {"enum": list(HOOK_RECIPIENTS)}}}}
                               for event in HOOK_EVENTS},
                "description": "Actions run when something happens to the step, by event: started (it became the step in "
                               "hand), done, submitted (handed in for review), approved, returned (sent back) or skipped. "
                               f"Each event takes up to {HOOK_ACTION_LIMIT} actions, run in order, each one of: text (up to "
                               f"{HOOK_TEXT_LIMIT} characters, handed to the worker), text_ref (a saved text, "
                               "package-id/entry-id, handed to the worker), tool (a package tool; when it answers an object "
                               "with a text, that text is handed to the worker) or notify (coordinator, agent or starter: "
                               "that principal gets an inbox note). An action that fails is recorded and never stops the "
                               "step."}
PLAN_STEP_SCHEMA = {"anyOf": [
    {"type": "string", "minLength": 1, "maxLength": PLAN_TEXT_LIMIT},
    {"type": "object", "additionalProperties": False, "required": ["text"],
     "properties": {"text": {"type": "string", "minLength": 1, "maxLength": PLAN_TEXT_LIMIT},
                    "notify": NOTIFY_SCHEMA, "check": CHECK_SCHEMA, "context": CONTEXT_SCHEMA, "hooks": HOOKS_SCHEMA}}]}
PLAN_SCHEMA = {"type": "array", "maxItems": PLAN_STEP_LIMIT, "items": PLAN_STEP_SCHEMA,
               "description": f"The steps the worker follows, in order: at most {PLAN_STEP_LIMIT}, each one instruction of at "
                              f"most {PLAN_TEXT_LIMIT} characters, including where to stop and ask. A step is its text, or "
                              "{text, notify, check, context, hooks} to have the coordinator told about it, to say what finishes it, "
                              "to hand sources over with it or to run actions when something happens to it. "
                              "Leave the plan out for a quick Task that needs only the brief. Replaces an earlier plan as a "
                              "whole; an empty list removes it. While the earlier plan has an unfinished step with a check, "
                              "only the coordinator or the owner replaces or removes it."}
TEMPLATE_SCHEMA = {"type": "string", "minLength": 3, "maxLength": 200,
                   "description": "A saved plan to hand over instead of writing the steps: its reference, package-id/entry-id. "
                                  "Its steps are copied into the Task's plan. Give plan or template, not both."}
POSITION_SCHEMA = {"enum": list(POSITIONS),
                   "description": "Where the Task goes in the worker's queue: last (the default for a new hand-over) or "
                                  "next, ahead of the worker's other open Tasks. It never interrupts the Task being worked on."}


def queue_rank(position, at):
    """The rank a hand-over at ``at`` gets: later hand-overs sort later, and ``next`` sorts ahead of every earlier one."""
    seconds = round(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp(), 3)
    return -seconds if position == "next" else seconds


def normalize_state(value):
    """The label with surrounding whitespace trimmed and every internal whitespace run collapsed to one space."""
    return " ".join(value.split())


def state_key(value):
    """Comparison key of a label: whitespace-collapsed, Unicode-normalized and case-folded."""
    folded = unicodedata.normalize("NFKC", normalize_state(value)).casefold()
    return normalize_state(unicodedata.normalize("NFKC", folded))


def resolve_state(value, known):
    """The display spelling for a requested label: the first-introduced spelling of an equal one, else its own."""
    shown = normalize_state(value)
    key = state_key(shown)
    return next((item for item in known if state_key(item) == key), shown)


def normalize_check(value):
    """A step's check in its stored form, ``{kind}`` or ``{kind, <target>}``; refuses any other shape with the reason."""
    if not isinstance(value, Mapping) or not isinstance(value.get("kind"), str) or value["kind"] not in CHECK_TARGETS:
        raise DomainError("validation_error", "A step's check names its kind: " + ", ".join(CHECK_TARGETS))
    kind, target = value["kind"], CHECK_TARGETS[value["kind"]]
    # A ``file`` check names its target as a path or as a registered note's document_id; every other kind has one field.
    fields = ("path", "document_id") if kind == "file" else ((target,) if target else ())
    extra = sorted(set(value) - {"kind", *fields})
    if extra:
        allowed = "takes only " + " or ".join(fields) + " besides its kind" if fields else "takes nothing besides its kind"
        raise DomainError("validation_error", f"A {kind} check {allowed}; remove {', '.join(map(str, extra))}")
    if kind == "tool":
        # A tool check always names its tool: nothing the worker says when marking the step done could.
        named = value["tool"].strip() if isinstance(value.get("tool"), str) else ""
        if not REF.fullmatch(named):
            raise DomainError("validation_error", "A tool check names its tool as package-id/entry-id")
        return {"kind": kind, "tool": named}
    given = [name for name in fields if value.get(name) is not None]
    if len(given) > 1:
        raise DomainError("validation_error", f"A {kind} check names one of {' or '.join(fields)}, not both")
    if not given:
        return {"kind": kind}
    name = given[0]
    named = value[name].strip() if isinstance(value[name], str) else ""
    if not named or len(named) > TARGET_LIMITS[name]:
        raise DomainError("validation_error", f"A {kind} check's {name} is text of at most {TARGET_LIMITS[name]} characters")
    return {"kind": kind, name: named}


def reference(value, what):
    """A reference to an entry of the instruction store, as written; refuses any other text with what it was for."""
    named = value.strip() if isinstance(value, str) else ""
    if not REF.fullmatch(named):
        raise DomainError("validation_error", f"{what} names an entry as package-id/entry-id")
    return named


def normalize_context(value, position=None):
    """A step's context in its stored form: a list of one-source objects; refuses any other shape with the reason.

    ``position`` is the step's place in its plan, counted from one: a ``from_step`` must then name an earlier step by the
    id the engine gives it (``s1`` is the first). Without it, only the shape of the id is checked."""
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= CONTEXT_LIMIT:
        raise DomainError("validation_error", f"A step's context is a list of 1 to {CONTEXT_LIMIT} sources")
    stored = []
    for item in value:
        if not isinstance(item, Mapping) or len(item) != 1 or next(iter(item)) not in CONTEXT_KINDS:
            raise DomainError("validation_error", "Each context source is one of " + ", ".join("{%s}" % kind for kind in CONTEXT_KINDS))
        kind, source = next(iter(item.items()))
        if kind == "from_step":
            named = source.strip() if isinstance(source, str) else ""
            found = STEP_ID.fullmatch(named)
            if not found:
                raise DomainError("validation_error", "A context from_step names a step of the plan as s1, s2, and so on")
            if position is not None and int(found.group(1)) >= position:
                raise DomainError("validation_error", f"A context from_step names an earlier step; {named} does not come "
                                                      f"before step s{position}")
            stored.append({kind: named})
        else:
            stored.append({kind: reference(source, f"A context {kind}")})
    return stored


def normalize_hooks(value):
    """A step's hooks in their stored form: events with their actions, in order; refuses any other shape with the reason."""
    if not isinstance(value, Mapping):
        raise DomainError("validation_error", "A step's hooks are {event: [action, ...]}")
    stored = {}
    for event, actions in value.items():
        if event not in HOOK_EVENTS:
            raise DomainError("validation_error", f"A hook event is one of {', '.join(HOOK_EVENTS)}; remove {event}")
        if not isinstance(actions, (list, tuple)) or not 1 <= len(actions) <= HOOK_ACTION_LIMIT:
            raise DomainError("validation_error", f"The {event} hook is a list of 1 to {HOOK_ACTION_LIMIT} actions")
        items = []
        for action in actions:
            if not isinstance(action, Mapping) or len(action) != 1 or next(iter(action)) not in HOOK_ACTIONS:
                raise DomainError("validation_error", "A hook action is one of " + ", ".join("{%s}" % kind for kind in HOOK_ACTIONS))
            kind, source = next(iter(action.items()))
            if kind == "text":
                text = source.strip() if isinstance(source, str) else ""
                if not text or len(text) > HOOK_TEXT_LIMIT:
                    raise DomainError("validation_error", f"A hook text is 1 to {HOOK_TEXT_LIMIT} characters")
                items.append({kind: text})
            elif kind == "notify":
                if source not in HOOK_RECIPIENTS:
                    raise DomainError("validation_error", "A hook notify names " + ", ".join(HOOK_RECIPIENTS))
                items.append({kind: source})
            else:
                items.append({kind: reference(source, f"A hook {kind}")})
        stored[event] = items
    return stored


def normalize_step(step, position=None):
    """One plan step in its stored form: the plain text, or ``{text, notify, check, context, hooks}`` when it carries any.

    ``position`` is the step's place in its plan, counted from one, when it is known (see ``normalize_context``). A whole
    step, with every field, serializes to at most ``STEP_OBJECT_LIMIT`` characters."""
    if isinstance(step, str):
        return step.strip()
    if not isinstance(step, Mapping):
        return step
    extra = sorted(set(step) - {"text", *STEP_FIELDS})
    if extra or not isinstance(step.get("text"), str):
        raise DomainError("validation_error", "A plan step is its text, or {text, " + ", ".join(STEP_FIELDS) + "}"
                                              + (f"; remove {', '.join(map(str, extra))}" if extra else ""))
    stored = {"text": step["text"].strip()}
    if step.get("notify") is not None:
        if step["notify"] not in NOTIFY_TAGS:
            raise DomainError("validation_error", "A step's notify tag is start, done or both")
        stored["notify"] = step["notify"]
    if step.get("check") is not None:
        stored["check"] = normalize_check(step["check"])
    # An empty list of sources or set of hooks says nothing, so it is stored as nothing.
    if step.get("context"):
        stored["context"] = normalize_context(step["context"], position)
    elif step.get("context") is not None and not isinstance(step["context"], (list, tuple)):
        raise DomainError("validation_error", f"A step's context is a list of 1 to {CONTEXT_LIMIT} sources")
    if step.get("hooks"):
        stored["hooks"] = normalize_hooks(step["hooks"])
    elif step.get("hooks") is not None and not isinstance(step["hooks"], Mapping):
        raise DomainError("validation_error", "A step's hooks are {event: [action, ...]}")
    if len(json.dumps(stored, ensure_ascii=False, separators=(",", ":"))) > STEP_OBJECT_LIMIT:
        raise DomainError("validation_error", f"A plan step with all its fields is at most {STEP_OBJECT_LIMIT} characters")
    return stored if len(stored) > 1 else stored["text"]


def step_text(step):
    """The instruction text of a stored plan step."""
    return step if isinstance(step, str) else step["text"]


def step_tags(step):
    """The notify tag and check of a stored plan step, holding only what the step carries."""
    return {} if isinstance(step, str) else {name: deepcopy(step[name]) for name in ("notify", "check") if name in step}


def step_fields(step):
    """The notify tag, check, context and hooks of a stored plan step, holding only what the step carries."""
    return {} if isinstance(step, str) else {name: deepcopy(step[name]) for name in STEP_FIELDS if name in step}


def attributes(task):
    stored = task.get("fields_json", {}).get(KEY, {})
    return {**deepcopy(DEFAULTS), **deepcopy(stored)} if isinstance(stored, dict) else deepcopy(DEFAULTS)


def custom_fields(task):
    return {key: value for key, value in task["fields_json"].items() if key not in {KEY, "$task_links"}}


def apply_attributes(current, edits, states=()):
    """Apply the typed edits (popping them) and the custom-field replacement; ``states`` is the scope's label vocabulary."""
    links = deepcopy(current.get("fields_json", {}).get("$task_links", []))
    values = attributes(current)
    given = {key: edits.pop(key) for key in DEFAULTS if key in edits}
    values.update(given)
    if values["task_type"] != "email" and "email_conversation_id" not in given:
        # A historical Email Task keeps its binding as read-only data; changing the type away from email ends it, so the caller
        # never has to name (or look up) the conversation to do so.
        values["email_conversation_id"] = None
    if isinstance(given.get("customer_state"), str):
        values["customer_state"] = resolve_state(given["customer_state"], states)
    for name in LINES:
        if isinstance(given.get(name), str):
            values[name] = normalize_state(given[name])
    if isinstance(given.get("plan"), (list, tuple)):
        values["plan"] = [normalize_step(step, number) for number, step in enumerate(given["plan"], 1)]
    if values["status_line"] != attributes(current)["status_line"]:
        # Checked when the line changes, so a Task whose older line predates the rule can still be written.
        problem = owner_text.problem(values["status_line"])
        if problem:
            raise DomainError("validation_error", f"The status line is read by the owner, and {problem}: say where the work "
                                                  "stands in words and put the detail in a working note")
    if values["task_type"] == "customer" and values["customer_kind"] is None and "customer_kind" not in given:
        values["customer_kind"] = "person"
    if "fields" in edits:
        fields = edits.pop("fields")
        if KEY in fields or "$task_links" in fields:
            raise DomainError("validation_error", "Use the Task type and overview fields directly")
    else:
        fields = custom_fields(current)
    current["fields_json"] = deepcopy(fields)
    if links:
        current["fields_json"]["$task_links"] = links
    if values != DEFAULTS:
        current["fields_json"][KEY] = {name: value for name, value in values.items()
                                       if name in STORED_ALWAYS or value != DEFAULTS[name]}


def validate_customer(values):
    """The Customer attributes: kind, normalized state label and profile. Other types hold none of them."""
    kind, state, profile = (values[name] for name in CUSTOMER)
    if values["task_type"] != "customer":
        if kind is not None or state != "" or profile != {}:
            raise DomainError("validation_error", "Customer kind, state and profile belong to a Customer; clear them explicitly "
                                                  "(customer_kind null, customer_state empty, customer_profile {}) when changing the type")
        return
    if kind not in CUSTOMER_KINDS:
        raise DomainError("validation_error", "A Customer is a person or a company")
    if not isinstance(state, str) or state != normalize_state(state) or len(state) > STATE_LIMIT:
        raise DomainError("validation_error", f"Customer state must be a label of at most {STATE_LIMIT} characters with single spaces")
    if not isinstance(profile, dict) or set(profile) - set(PROFILE_LIMITS):
        raise DomainError("validation_error", "Customer profile may hold only " + ", ".join(PROFILE_LIMITS))
    for name, value in profile.items():
        if not isinstance(value, str) or len(value) > PROFILE_LIMITS[name]:
            raise DomainError("validation_error", f"Customer profile {name} must be text up to {PROFILE_LIMITS[name]} characters")


def validate_lines(values):
    """The status line and next step: each one line within the limit, and a status line free of record identifiers."""
    for name in LINES:
        value = values[name]
        if not isinstance(value, str) or value != normalize_state(value) or len(value) > LINE_LIMIT:
            raise DomainError("validation_error", f"Task {name} must be one line of at most {LINE_LIMIT} characters")
    if IDENTIFIER.search(values["status_line"]):
        raise DomainError("validation_error", "The status line is read by the owner: name things in words, not by record identifier")


def validate_plan(values):
    """The plan's steps, the template they came from and the queue rank."""
    plan, rank, template = values["plan"], values["queue_rank"], values["plan_template"]
    if not isinstance(plan, list) or len(plan) > PLAN_STEP_LIMIT:
        raise DomainError("validation_error", f"A plan is at most {PLAN_STEP_LIMIT} steps")
    for number, step in enumerate(plan, 1):
        if isinstance(step, Mapping):
            # A step with fields is stored only in its normalized form; a step without any is stored as its text.
            if "text" not in step or len(step) < 2 or normalize_step(step, number) != step:
                raise DomainError("validation_error", "A plan step is its text, or {text, " + ", ".join(STEP_FIELDS) + "}")
        text = step_text(step) if isinstance(step, (str, Mapping)) else None
        if not isinstance(text, str) or not text or text != text.strip() or len(text) > PLAN_TEXT_LIMIT:
            raise DomainError("validation_error", f"A plan is at most {PLAN_STEP_LIMIT} steps, each one instruction of at most "
                                                  f"{PLAN_TEXT_LIMIT} characters")
    if rank is not None and (isinstance(rank, bool) or not isinstance(rank, (int, float))):
        raise DomainError("validation_error", "Invalid Task queue rank")
    if template is not None and (not isinstance(template, str) or not 3 <= len(template) <= 200 or not plan):
        raise DomainError("validation_error", "Invalid Task plan template")


def validate_attributes(task):
    links = task["fields_json"].get("$task_links", [])
    if (not isinstance(links, list) or len(links) > 100
            or any(not isinstance(item, dict) or set(item) != {"project_id", "task_id"}
                   or not isinstance(item["task_id"], str) or not item["task_id"]
                   or (item["project_id"] is not None and not isinstance(item["project_id"], str)) for item in links)):
        raise DomainError("validation_error", "Invalid Task links")
    raw = task["fields_json"].get(KEY, {})
    if not isinstance(raw, dict) or set(raw) - set(DEFAULTS):
        raise DomainError("validation_error", "Invalid Task type attributes")
    values = attributes(task)
    if values["task_type"] not in TYPES:
        raise DomainError("validation_error", "Task type must be task, story, customer or email")
    record_type = values["record_type"]
    if record_type is not None and (not isinstance(record_type, str) or not TYPE_ID.fullmatch(record_type)):
        raise DomainError("validation_error", "Invalid Task record type")
    if not isinstance(values["overview"], str) or len(values["overview"]) > 20000:
        raise DomainError("validation_error", "Task overview must be text up to 20000 characters")
    email = values["email_conversation_id"]
    if values["task_type"] == "email":
        if not isinstance(email, str) or not email:
            raise DomainError("validation_error", "Select an email conversation for an Email Task")
    elif email is not None:
        raise DomainError("validation_error", "Only an Email Task can bind an email conversation")
    validate_customer(values)
    validate_lines(values)
    validate_plan(values)
