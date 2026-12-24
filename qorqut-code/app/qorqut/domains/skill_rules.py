"""Scoped skill rules: the owner's and coordinator's read, and the one change Ordubashy proposes, the complete new text
of one skill's rule. The owner sees its diff on a Signoff, and approval writes it through the editor's own functions."""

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
from qorqut.agentic.skill_rules import rules_status
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.agents.global_scope import active_role_holder
from qorqut.management.identity import configured_ordubashy, installation_owner

SET = "skill_rule_set"
RESOURCE = "skill_rule"
EFFECT = "Applies to every agent with this skill from its next message."


def _path(key):
    return "user-preferences/" + skill_rules.PREFIX + key + ".md"


def _title(name):
    """The skill's name for the owner: ``qorqut-role-calendar`` is Calendar."""
    plain_name = re.sub(r"^qorqut-(?:(?:role|plugin)-)?", "", name).replace("-", " ").replace("_", " ")
    return plain_name[:1].upper() + plain_name[1:]


def _diff(before, after, path):
    """The whole rule text with its changed lines marked: a rule is short, so nothing around a change is left out."""
    old, new = (text.rstrip("\n").split("\n") if text else [] for text in (before, after))
    return "\n".join(difflib.unified_diff(old, new, fromfile=path, tofile=path, lineterm="", n=len(old) + len(new)))


def _sha(rule):
    """The hash of the rule file once ``rule`` is in place; None once it is removed."""
    return hashlib.sha256(rule.encode("utf-8")).hexdigest() if rule else None


def _current(layer, path):
    """``(sha256, text)`` of a rule file, ``(None, None)`` when there is none; the text is None when it is not UTF-8."""
    try:
        found = browse_http.read_file(layer, path)
    except AgenticError as error:
        raise browse_http.domain_error(error) from error
    except DomainError as error:
        if error.code != "not_found":
            raise
        return None, None
    return found["sha256"], found.get("content")


def _changed():
    return DomainError("revision_conflict", "The rule of this skill changed after it was proposed; nothing was "
                       "overwritten. Propose it again from the current text.")


def _frozen(plan):
    """``(key, hash of the rule file at preparation or None)`` of a prepared change."""
    resources = [item for item in plain(plan.preview).get("resources", ()) if item.get("resource_type") == RESOURCE]
    if len(resources) != 1:
        raise DomainError("invalid_plan", "The skill rule change is missing the state it was prepared against")
    return json.loads(resources[0]["resource_id"])


class SkillRules:
    def __init__(self, resolver, paths=None):
        self.resolver, self.paths = resolver, paths

    def register(self, registry):
        registry.register(OperationDescriptor("skill_rules_list", schema({"scope": {"const": "global"},
                "key": {"type": "string", "minLength": 1, "maxLength": 300,
                        "description": "Only this skill, with the current text of its rule."}}),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context", effect_kind="read",
            supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}),
            description="Owner and coordinator read of scoped skill rules and their status. With key: that skill's rule text.",
            resolve_namespace=lambda ctx, args: "global", read=self.read))
        registry.register(OperationDescriptor(SET, schema({
                "key": {"type": "string", "minLength": 1, "maxLength": 300,
                        "description": "The skill's key, from skill_rules_list."},
                "rule": {"type": "string", "maxLength": 16000,
                         "description": "The complete new text of this skill's rule file, keeping the rules it already "
                                        "holds. An empty string removes the rule."},
                "rationale": {"type": "string", "maxLength": 500,
                              "description": "Optional short reason, shown on the owner's card."},
            }, ("key", "rule")), effect_kind="records", supports_signoff=True, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", exposure=frozenset({"mcp"}),
            description="Ordubashy only. Propose the standing rule of one skill, for an owner preference about that "
                        "skill. The owner sees the change as a diff on a Signoff, and approval puts it in place at once "
                        "(check signoffs_get for the outcome).",
            resolve_namespace=lambda ctx, args: "global", prepare=self.prepare, deliver=self.deliver,
            apply=self.apply, validate_targets=self.validate_targets))
        return self

    def read(self, ctx, args, options, uow):
        if ctx.principal_id not in {installation_owner(uow), configured_ordubashy(uow),
                                    active_role_holder(uow.connection, LEARNING_APPLIER_ROLE)} - {None}:
            raise DomainError("forbidden", "Skill rules are read by the owner, the coordinator or the Learning Applier")
        view, key = self.resolver.require_agentic_view(), args.get("key")
        if key is None:
            return rules_status(view)

        def one():
            report = rules_status(view)
            found = {kind: [row for row in rows if row["key"] == key] for kind, rows in report.items()}
            if not found["skills"] and not found["rules"]:
                raise DomainError("not_found", f"No installed skill has the key {key}")
            return {**found, "text": _current(view.layer, _path(key))[1]}
        return view.consistent(one)

    @staticmethod
    def _caller(ctx, uow):
        if ctx.principal_kind != "agent" or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError("forbidden", "Only the configured Ordubashy may propose a skill rule")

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

    def _judge(self, view, key, rule):
        """Refuse a change that would change nothing or would not take effect. Returns the skill's name as agents see it
        and the rule file's current hash and text."""
        def read():
            known = skill_rules.known_skills(view)
            if key not in known:
                raise DomainError("validation_error",
                                  f"No installed skill has the key {key}. Read the keys with skill_rules_list.")
            name = known[key]
            before, text = _current(view.layer, _path(key))
            if before is not None and text is None:
                raise DomainError("validation_error",
                                  f"The rule file of {name} is not UTF-8 text; the owner has to fix or remove it first")
            if not rule and before is None:
                raise DomainError("validation_error", f"{name} has no rule to remove")
            if rule and text is not None and text.strip() == rule.strip():
                raise DomainError("validation_error", f"The rule of {name} already reads like this; nothing would change")
            body = rule.encode("utf-8", "surrogatepass") if rule else None
            now, then = skill_rules.candidate_statuses(view, key, body)
            if rule:
                problem = then[key]["reason"] or self._insert_problem(view, key, body)
                if problem:
                    raise DomainError("validation_error", f"This rule would not be applied to {name}: {problem}")
            pushed = [known[other] for other in sorted(known) if other != key
                      and now.get(other, {}).get("status") == "applied" and then[other]["status"] != "applied"]
            if pushed:
                raise DomainError("validation_error", "This change would push the rule of " + ", ".join(pushed)
                                  + f" out: all rules together may hold {skill_rules.MAX_TOTAL_BYTES} bytes")
            return name, before, text

        try:
            return view.consistent(read)
        except AgenticError as error:
            raise browse_http.domain_error(error) from error

    def prepare(self, ctx, args, options, uow):
        self._caller(ctx, uow)
        key, rule = args["key"], args["rule"]
        name, before, text = self._judge(self.resolver.require_agentic_view(), key, rule)
        name = _title(name)
        verb = "Remove the" if not rule else "New" if before is None else "Change the"
        builder = PlanBuilder(ctx, SET, args, f"{verb} rule for {name}",
                              namespace="global", affected_scope={"kind": "global"})
        # The preview's identity freezes what the change was prepared against: the file's hash, or that there is none.
        resource = PreviewResource(RESOURCE, canonical_bytes([key, before]).decode(), name)
        builder.resources.append(resource)
        old = text or ""
        builder.previews.append(TextPreview(resource, old, rule, _diff(old, rule, _path(key))))
        builder.effects.append(EFFECT)
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self._caller(ctx, uow)
        key, before = _frozen(plan)
        current, _ = _current(self.resolver.require_agentic_view().layer, _path(key))
        # This also runs after delivery wrote the approved text, so a file that holds it is as current.
        if current not in (before, _sha(plan.arguments["rule"])):
            raise _changed()

    def deliver(self, ctx, plan):
        view = self.resolver.require_agentic_view()
        layer = view.layer
        key, before = _frozen(plan)
        path, rule = _path(key), plan.arguments["rule"]
        why = f"Skill rule proposed by Ordubashy ({ctx.principal_id}) and approved by the owner on a Signoff"
        try:
            # One lock over the check and the write, so what was judged is what gets written.
            with layer.catalog.ctx.store.lock(exclusive=True):
                browse_http.require_recovered(layer)  # a write that was cut off is finished or undone first
                current, _ = _current(layer, path)
                if current == _sha(rule):
                    return  # already in place: the process ended after the commit
                if current != before:
                    raise _changed()
                self._judge(view, key, rule)  # the skill or the other rules may have changed since the proposal
                if not rule:
                    browse_http.delete_file(layer, ctx.principal_id, {"path": path, "expected_sha256": before}, view, why)
                elif before is None:
                    browse_http.create_file(layer, ctx.principal_id, {"path": path, "content": rule}, view, why)
                else:
                    browse_http.save_file(layer, ctx.principal_id,
                                          {"path": path, "content": rule, "expected_sha256": before}, view, why)
        except AgenticError as error:
            raise browse_http.domain_error(error) from error

    def apply(self, ctx, plan, uow):
        view = self.resolver.require_agentic_view()
        key, _ = _frozen(plan)
        path, rule = _path(key), plan.arguments["rule"]
        row = next((item for item in rules_status(view)["rules"] if item["path"] == path), None)
        current, _ = _current(view.layer, path)
        if current != _sha(rule) or (rule and (row is None or row["status"] != "applied")):
            reason = row["reason"] if row and row["reason"] else "the rule file does not hold the approved text"
            raise DomainError("validation_error", "The rule was not applied: " + reason)
        return {"key": key, "path": path, "status": row["status"] if rule else "removed"}
