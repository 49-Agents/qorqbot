from __future__ import annotations

import re

from qorqut.background.unconfirmed_send import unconfirmed_send_fields
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.contracts import DomainError, FieldChange, PolicyDecision, PreviewResource, StructuredPreview, plain

from . import access, store
from .access import NOT_SET_UP
from .client import Slack, invalid, validate_payload

OPERATION = "slack_send"
PROGRAM = "slack.send"
TITLE = "Send Slack message"  # titles and errors never carry the recipient or the text
DESCRIPTION = ("Propose one Slack message from the owner's account. The owner approves it before anything is sent. Give "
               "conversation_id (from slack_conversations) or user_id (to start a direct message), the exact text and, "
               "to reply in a thread, thread_ts from slack_messages.")
# Values are checked in code, with messages that never quote them.
ARGUMENTS = schema({key: {"type": "string", "description": description} for key, description in (
    ("conversation_id", "Exact id from slack_conversations"),
    ("user_id", "A Slack user id, to send a direct message"),
    ("text", "The exact message, 1 to 4000 characters"),
    ("thread_ts", "ts of the thread's first message, to reply in that thread"))}, ("text",))


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "slack_owner_approval")


class SlackSendOperations:
    def __init__(self, application, paths, programs, *, client_factory=Slack):
        self.app, self.paths, self.programs = application, paths, programs
        self.client_factory = client_factory
        application.slack_send = self

    def settings(self):
        """The connection record, tokens included: never log it."""
        return store.load(self.paths.instance_root)

    def client(self, record):
        return self.client_factory(record["user_token"])

    def bound_agent(self, uow):
        return access.bound_agent(self.paths, uow)

    def _access(self, ctx, uow):
        return access.require(self.app, self.paths, ctx, uow)

    def register(self, registry):
        registry.register(OperationDescriptor(
            OPERATION, ARGUMENTS, effect_kind="compound", supports_signoff=True, scope_kinds={"global"},
            exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context", signoff_category="internal_change", description=DESCRIPTION,
            prepare=self.prepare, apply=self.apply, validate_targets=self.validate_targets, editable_fields=("text",),
            revise=self.revise, sends=True))
        return self

    def _require_worker(self, uow):
        authority = getattr(self.programs, "authority", None)
        try:
            if authority is not None:
                authority.require_worker(authority.worker_id(PROGRAM, uow), None, uow)
                return
        except DomainError:
            pass
        raise DomainError("operation_unavailable", NOT_SET_UP)

    def prepare(self, ctx, args, options, uow):
        record = self._access(ctx, uow)
        self._require_worker(uow)
        args = plain(args)
        conversation_id, user_id, thread_ts = args.get("conversation_id"), args.get("user_id"), args.get("thread_ts")
        if (conversation_id is None) == (user_id is None):
            raise invalid("Give exactly one of conversation_id and user_id", "conversation_id")
        if user_id is not None and (
                not isinstance(user_id, str) or not re.fullmatch("[UW][A-Z0-9]{2,20}", user_id) or thread_ts):
            raise invalid("user_id must be a Slack user id, and a new direct message has no thread", "user_id",
                          "Not a Slack user id, or thread_ts was also given")
        if thread_ts is not None and (
                not isinstance(thread_ts, str) or not re.fullmatch(r"[0-9]{1,12}\.[0-9]{1,8}", thread_ts)):
            raise invalid("thread_ts must be a message ts from slack_messages", "thread_ts", "Not a message ts")
        validate_payload("D000" if conversation_id is None else conversation_id, args["text"])
        client = self.client(record)
        # Freeze workspace and identity, so a later reconnect cannot send this elsewhere.
        who = client.auth_test()
        if (who["team_id"], who["user_id"]) != (record["team_id"], record["user_id"]):
            raise DomainError("forbidden", "The connected Slack account differs from the saved connection")
        if user_id is not None:
            conversation_id = client.open_dm(user_id)["conversation_id"]
            validate_payload(conversation_id, args["text"])
            name = client.user(user_id)["name"]
        else:
            try:
                found = client.info(conversation_id)
                name = found["name"] or (client.user(found["user_id"])["name"] if found["user_id"] else None)
            except DomainError as exc:
                if exc.code != "not_found":
                    raise
                raise DomainError(
                    "not_found", "conversation_id is not a conversation of the owner's Slack; use an exact id from "
                    "slack_conversations. This concerns this conversation only: Slack sending itself is set up and "
                    "working") from None
        frozen = {"team_id": record["team_id"], "user_id": record["user_id"], "conversation_id": conversation_id}
        return self._build(ctx, args, frozen, record["team_name"], name, uow)

    def revise(self, ctx, original, changes, uow):
        self.validate_targets(ctx, original, uow)
        self._require_worker(uow)
        args = {**plain(original.arguments), "text": changes["text"]}
        job = plain(self._job_change(original).values)["arguments_json"]
        validate_payload(job["conversation_id"], args["text"])
        fields = {field["path"]: field["after"] for field in plain(original.preview)["changes"][0]["fields"]}
        frozen = {key: job[key] for key in ("team_id", "user_id", "conversation_id")}
        return self._build(ctx, args, frozen, fields["workspace"], fields["conversation_name"], uow)

    def _build(self, ctx, args, frozen, workspace, conversation_name, uow):
        thread = {"thread_ts": args["thread_ts"]} if args.get("thread_ts") else {}
        builder = PlanBuilder(ctx, OPERATION, plain(args), TITLE, namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("slack_account", "personal", "Slack")
        builder.resources.append(label)
        job = {"scope": "global", **frozen, "text": args["text"], **thread}
        shown = {"workspace": workspace or "(not available)", "conversation_id": frozen["conversation_id"],
                 "conversation_name": conversation_name or "(not available)", **thread, "text": args["text"]}
        builder.previews.append(StructuredPreview(label, (
            *unconfirmed_send_fields(uow, PROGRAM, job),
            *(FieldChange(path, None, value) for path, value in shown.items()))))
        builder.effects.append("After approval, posts exactly this text to exactly this conversation from the owner's "
                               "Slack account. Delivery and reading are not confirmed.")
        # The job is applied on approval but not presented: the owner reviews the message, not the queue row.
        marks = [(items, len(items)) for items in (builder.resources, builder.previews, builder.effects)]
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"slack_send": {"operation": OPERATION, "agent_id": ctx.principal_id}})
        for items, size in marks:
            del items[size:]
        return builder.build()

    @staticmethod
    def _job_change(plan):
        found = [change for change in plan.changes if change.resource.resource_type == "jobs"]
        if len(found) != 1:
            raise DomainError("invalid_plan", "Prepared Slack send is invalid")
        return found[0]

    def validate_targets(self, ctx, plan, uow):
        record = self._access(ctx, uow)
        values = plain(self._job_change(plan).values)
        job, args = values.get("arguments_json") or {}, plan.arguments
        expected = {"team_id": record["team_id"], "user_id": record["user_id"], "text": args.get("text"),
                    "thread_ts": args.get("thread_ts")}
        if (any(job.get(key) != value for key, value in expected.items()) or values.get("kind") != PROGRAM
                or job.get("conversation_id") != (args.get("conversation_id") or job.get("conversation_id"))):
            raise DomainError("forbidden", "The Slack connection changed since this proposal; propose again")

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        apply_records(ctx, plan, uow)
        return {"job_id": self._job_change(plan).resource.resource_id}
