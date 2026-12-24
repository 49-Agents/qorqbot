"""Preferences, what the owner wants from now on, for all agents or for one skill: the owner's and coordinator's read, and
the one change Ordubashy proposes, the complete new text. The owner sees its diff on a Signoff, and approval writes it
through the editor's own functions. ``skill_rule_set``, its name before, stays registered so its past Signoffs can be read."""

import difflib
import hashlib
import json
import re
from types import SimpleNamespace

from qorqut_agentic.errors import AgenticError
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, PreviewResource, TextPreview, canonical_bytes, plain

from qorqut.agentic import browse_http, skill_rules
from qorqut.agentic.installation import seed_files
from qorqut.agentic.skill_rules import rules_status
from qorqut.agents.preferences import PREFERENCES_ROOT
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.agents.global_scope import active_role_holder
from qorqut.management.identity import configured_ordubashy, installation_owner

LIST = "preferences_list"
SET = "preference_set"
RETIRED_SET = "skill_rule_set"
RESOURCE = "preference"
# The target that names the preferences every agent has, whatever skill it uses; every other target is a skill's key.
ALL = "all"
# What they may hold, their front matter not counted. A longer file the owner saved himself still loads.
MAX_ALL_BYTES = 8192
EFFECT = "Applies to every agent with this skill from its next message."
ALL_EFFECT = "Applies to every agent from its next message."
# Unchanged lines a diff of the preferences for all agents keeps around each change, so a long text stays readable.
ALL_CONTEXT = 2


def _path(target):
    return PREFERENCES_ROOT if target == ALL else "user-preferences/" + skill_rules.PREFIX + target + ".md"


def _title(name):
    """The skill's name for the owner: ``qorqut-role-calendar`` is Calendar."""
    plain_name = re.sub(r"^qorqut-(?:(?:role|plugin)-)?", "", name).replace("-", " ").replace("_", " ")
    return plain_name[:1].upper() + plain_name[1:]


def _diff(before, after, path, context=None):
    """The changed lines marked. Without ``context`` the whole text: a skill's is short, so nothing around a change is
    left out."""
    old, new = (text.rstrip("\n").split("\n") if text else [] for text in (before, after))
    return "\n".join(difflib.unified_diff(old, new, fromfile=path, tofile=path, lineterm="",
                                          n=len(old) + len(new) if context is None else context))


def _sha(content):
    """The hash of the file once ``content`` is in place; None once it is removed."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest() if content else None


def _split(content):
    """``(head, body)`` of the file for all agents: the head is its front matter and the blank lines after it, which a
    change keeps as they are."""
    match = skill_rules.FRONTMATTER.match(content)
    body = content[match.end() if match else 0:].lstrip("\r\n")
    return content[:len(content) - len(body)], body


def _join(head, body):
    return head + ("\n" if head and not head.endswith("\n") else "") + body


def _body(text):
    """The body the file for all agents holds once ``text`` is applied: an empty text puts back the one an installation
    starts with."""
    if text:
        return text.lstrip("\r\n")
    return _split(seed_files("user-preferences")["SKILL.md"].decode("utf-8"))[1]


def _current(layer, path):
    """``(sha256, text)`` of a preferences file, ``(None, None)`` when there is none; the text is None when it is not
    UTF-8."""
    try:
        found = browse_http.read_file(layer, path)
    except AgenticError as error:
        raise browse_http.domain_error(error) from error
    except DomainError as error:
        if error.code != "not_found":
            raise
        return None, None
    return found["sha256"], found.get("content")


def _applied(target, current, text):
    """Whether a file, as ``_current`` read it, already holds what ``text`` asks for."""
    sha, content = current
    if target != ALL:
        return sha == _sha(text)
    return content is not None and content == _join(_split(content)[0], _body(text))


def _refused(message):
    return DomainError("validation_error", message)


def _changed():
    return DomainError("revision_conflict", "These preferences changed after they were proposed; nothing was "
                       "overwritten. Propose them again from the current text.")


def _frozen(plan):
    """``(target, hash of its file at preparation or None when there was none)`` of a prepared change."""
    resources = [item for item in plain(plan.preview).get("resources", ()) if item.get("resource_type") == RESOURCE]
    if len(resources) != 1:
        raise DomainError("invalid_plan", "The preference change is missing the state it was prepared against")
    return json.loads(resources[0]["resource_id"])


def _retired(*_arguments):
    raise DomainError("operation_unavailable", "Retired: use preference_set.")


def _propose_again(*_arguments):
    """For a card made under the old name that still waits, or was approved and not carried out: the owner reads this."""
    raise DomainError("revision_conflict", "This rule was proposed before an update changed how rules are kept, so it can "
                      "no longer be approved. Ask Ordubashy to propose it again.")


class Preferences:
    def __init__(self, resolver, paths=None):
        self.resolver, self.paths = resolver, paths

    def register(self, registry):
        registry.register(OperationDescriptor(LIST, schema({"scope": {"const": "global"},
                "target": {"type": "string", "minLength": 1, "maxLength": 300,
                           "description": "all, or a skill's key: only that one, with its current text."}}),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", effect_kind="read",
            supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}),
            description="Owner and coordinator read of the preferences, for all agents and per skill, with their status. "
                        "With target: that text too.",
            resolve_namespace=lambda ctx, args: "global", read=self.read))
        rationale = {"type": "string", "maxLength": 500,
                     "description": "Optional short reason, shown on the owner's card."}
        registry.register(OperationDescriptor(SET, schema({
                "target": {"type": "string", "minLength": 1, "maxLength": 300,
                           "description": "all (every agent, whatever the skill), or a skill's key from preferences_list."},
                "text": {"type": "string", "maxLength": 100000,
                         "description": "The complete new text, keeping what still holds. For all: without front matter. "
                                        "An empty string removes it."},
                "rationale": rationale,
            }, ("target", "text")), effect_kind="records", supports_signoff=True, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", exposure=frozenset({"mcp"}),
            description="Ordubashy only. Propose the owner's preferences for one skill, or for all agents (target all). The "
                        "owner sees the change as a diff on a Signoff, and approval puts it in place at once (check "
                        "signoffs_get for the outcome).",
            resolve_namespace=lambda ctx, args: "global", prepare=self.prepare, deliver=self.deliver,
            apply=self.apply, validate_targets=self.validate_targets, local_check=True))
        # Retired: kept with its old arguments for the Signoffs made under this name. It is offered to no agent
        # (``composition.policy.HOST_STAGED_OPERATIONS``) and refuses every call.
        registry.register(OperationDescriptor(RETIRED_SET, schema({
                "key": {"type": "string", "minLength": 1, "maxLength": 300},
                "rule": {"type": "string", "maxLength": 16000},
                "rationale": rationale,
            }, ("key", "rule")), effect_kind="records", supports_signoff=True, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", exposure=frozenset({"mcp"}),
            description="Retired. Past preference proposals remain readable.",
            resolve_namespace=lambda ctx, args: "global", prepare=_retired, apply=_retired,
            validate_targets=_propose_again, local_check=True))
        return self

    def read(self, ctx, args, options, uow):
        if ctx.principal_id not in {installation_owner(uow), configured_ordubashy(uow),
                                    active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)} - {None}:
            raise DomainError("forbidden", "Preferences are read by the owner, the coordinator or the Learning Applier")
        view, target = self.resolver.require_agentic_view(), args.get("target")

        def report():
            status = rules_status(view)
            rows = status["rules"]
            skills = [{"key": row["key"], "name": row["name"], "has_preferences": row["has_rule"]}
                      for row in status["skills"]]
            content = _current(view.layer, PREFERENCES_ROOT)[1]
            body = None if content is None else _split(content)[1]
            answer = {"preferences": rows, "skills": skills,
                      "all": {"path": PREFERENCES_ROOT, "bytes": len((body or "").encode("utf-8")),
                              "limit": MAX_ALL_BYTES}}
            if target is None:
                return answer
            found = {"preferences": [row for row in rows if row["key"] == target],
                     "skills": [row for row in skills if row["key"] == target]}
            if target != ALL:
                if not found["skills"] and not found["preferences"]:
                    raise DomainError("not_found", f"No installed skill has the key {target}")
                body = _current(view.layer, _path(target))[1]
            return {**answer, **found, "text": body}
        return view.consistent(report)

    @staticmethod
    def _caller(ctx, uow):
        if ctx.principal_kind != "agent" or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError("forbidden", "Only the configured Ordubashy may propose a preference")

    def _insert_problem(self, view, key, body):
        """Why the skill of ``key``, as agents receive it, cannot take ``body``; None when it can."""
        from qorqut.experience.instructions import _delivered_skill
        try:
            files = _delivered_skill(SimpleNamespace(paths=self.paths, agentic_view=view), view, key)
        except UnicodeDecodeError:
            return "The skill's text is not UTF-8"
        except DomainError as error:
            if error.code == "agentic_revision_conflict":
                raise
            return error.message
        return skill_rules.insert(files, key, body)[2]

    def _judge(self, view, target, text):
        """Refuse a change that would change nothing or would not take effect. Returns what the card and the write need:
        the name the card shows, the file's hash now, the text now and then, and the file's content then. A hash or a
        content of None stands for no file."""
        def read():
            return self._judge_all(view, text) if target == ALL else self._judge_skill(view, target, text)

        try:
            return view.consistent(read)
        except AgenticError as error:
            raise browse_http.domain_error(error) from error

    @staticmethod
    def _judge_all(view, text):
        before, content = _current(view.layer, PREFERENCES_ROOT)
        if content is None:
            raise _refused("The preferences for all agents are missing or not UTF-8 text; the owner has to restore the "
                           "file first")
        head, body = _split(content)
        then = _body(text)
        if not text:
            if body.strip() == then.strip():
                raise _refused("There are no preferences for all agents to remove")
        else:
            if not then.strip():
                raise _refused("The text is only white space; send an empty string to remove the preferences")
            try:
                size = len(then.encode("utf-8"))
            except UnicodeEncodeError:
                raise _refused("The text is not valid UTF-8") from None
            if "!`" in then:
                raise _refused("Executable skill substitutions are not supported")
            if skill_rules.FRONTMATTER.match(then.lstrip("\ufeff \t\r\n")):
                raise _refused("Send the text only: the file keeps its own front matter")
            if size > MAX_ALL_BYTES:
                raise _refused(f"The preferences for all agents may hold {MAX_ALL_BYTES} bytes; this text has {size}")
            if body.strip() == then.strip():
                raise _refused("The preferences for all agents already read like this; nothing would change")
        return "all agents", before, body, then, _join(head, then)

    def _judge_skill(self, view, key, text):
        known = skill_rules.known_skills(view)
        if key not in known:
            raise _refused(f"No installed skill has the key {key}. Read the keys with preferences_list.")
        name = known[key]
        before, current = _current(view.layer, _path(key))
        if before is not None and current is None:
            raise _refused(f"The preferences file of {name} is not UTF-8 text; the owner has to fix or remove it first")
        if not text and before is None:
            raise _refused(f"{name} has no preferences to remove")
        if text and current is not None and current.strip() == text.strip():
            raise _refused(f"The preferences of {name} already read like this; nothing would change")
        body = text.encode("utf-8", "surrogatepass") if text else None
        now, then = skill_rules.candidate_statuses(view, key, body)
        if text:
            problem = then[key]["reason"] or self._insert_problem(view, key, body)
            if problem:
                raise _refused(f"These preferences would not be applied to {name}: {problem}")
        pushed = [known[other] for other in sorted(known) if other != key
                  and now.get(other, {}).get("status") == "applied" and then[other]["status"] != "applied"]
        if pushed:
            raise _refused("This change would push the preferences of " + ", ".join(pushed) + " out: the preferences of "
                           f"all skills together may hold {skill_rules.MAX_TOTAL_BYTES} bytes")
        return _title(name), before, current or "", text, text or None

    def prepare(self, ctx, args, options, uow):
        self._caller(ctx, uow)
        target, text = args["target"], args["text"]
        name, before, old, new, _ = self._judge(self.resolver.require_agentic_view(), target, text)
        if target == ALL:
            title, effect, context = "Change preferences for all agents", ALL_EFFECT, ALL_CONTEXT
        else:
            verb = "Remove" if not text else "New" if before is None else "Change"
            title, effect, context = f"{verb} preferences for {name}", EFFECT, None
        builder = PlanBuilder(ctx, SET, args, title, namespace="global", affected_scope={"kind": "global"})
        # The preview's identity freezes what the change was prepared against: the file's hash, or that there is none.
        resource = PreviewResource(RESOURCE, canonical_bytes([target, before]).decode(), name)
        builder.resources.append(resource)
        builder.previews.append(TextPreview(resource, old, new, _diff(old, new, _path(target), context)))
        builder.effects.append(effect)
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self._caller(ctx, uow)
        target, before = _frozen(plan)
        current = _current(self.resolver.require_agentic_view().layer, _path(target))
        # This also runs after delivery wrote the approved text, so a file that holds it is as current.
        if current[0] != before and not _applied(target, current, plan.arguments["text"]):
            raise _changed()

    def deliver(self, ctx, plan):
        view = self.resolver.require_agentic_view()
        layer = view.layer
        target, before = _frozen(plan)
        path, text = _path(target), plan.arguments["text"]
        why = f"Preferences proposed by Ordubashy ({ctx.principal_id}) and approved by the owner on a Signoff"
        try:
            # One lock over the check and the write, so what was judged is what gets written.
            with layer.catalog.ctx.store.lock(exclusive=True):
                browse_http.require_recovered(layer)  # a write that was cut off is finished or undone first
                current = _current(layer, path)
                if _applied(target, current, text):
                    return  # already in place: the process ended after the commit
                if current[0] != before:
                    raise _changed()
                # The skill or the other preferences may have changed since the proposal.
                content = self._judge(view, target, text)[-1]
                if content is None:
                    browse_http.delete_file(layer, ctx.principal_id, {"path": path, "expected_sha256": before}, view, why)
                elif before is None:
                    browse_http.create_file(layer, ctx.principal_id, {"path": path, "content": content}, view, why)
                else:
                    browse_http.save_file(layer, ctx.principal_id,
                                          {"path": path, "content": content, "expected_sha256": before}, view, why)
        except AgenticError as error:
            raise browse_http.domain_error(error) from error

    def apply(self, ctx, plan, uow):
        view = self.resolver.require_agentic_view()
        target, _ = _frozen(plan)
        path, text = _path(target), plan.arguments["text"]
        row = None if target == ALL else next((item for item in rules_status(view)["rules"] if item["path"] == path), None)
        skipped = target != ALL and bool(text) and (row is None or row["status"] != "applied")
        if skipped or not _applied(target, _current(view.layer, path), text):
            reason = row["reason"] if row and row["reason"] else "the file does not hold the approved text"
            raise _refused("The preferences were not applied: " + reason)
        return {"target": target, "path": path, "status": "applied" if text else "removed"}
