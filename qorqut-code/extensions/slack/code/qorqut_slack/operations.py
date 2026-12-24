"""Owner-approved sending from the owner's Slack.

``slack_send`` is the only way a message leaves the owner's Slack. It is an ordinary ``internal_change`` Signoff
operation, exposed to the exact Global Ordubashy named by the stored connection record and to nobody else. Preparing a
proposal reads Slack (identity, conversation, a person's name; ``conversations.open`` for a direct message, which sends
nothing) but posts nothing. Approving it queues one exact job; the trusted ``slack.send`` program (``program.py``) later
posts it, once.

Owner revisions may change only the text of a pending Signoff, with a newly prepared plan and a separate approval.
Titles, summaries and errors never carry the recipient or the text; they live only in the Signoff's own records."""

from __future__ import annotations

import re

from qorqut.background.unconfirmed_send import unconfirmed_send_fields
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, prepare_job, schema
from qorqut_operations.contracts import DomainError, FieldChange, PolicyDecision, PreviewResource, StructuredPreview, plain

from . import access, store
from .client import Slack, validate_payload
from .access import NOT_SET_UP

OPERATION = "slack_send"
PROGRAM = "slack.send"
TITLE = "Send Slack message"
DESCRIPTION = ("Propose one Slack message from the owner's account. The owner approves it before anything is sent. Give "
               "conversation_id (from slack_conversations) or user_id (to start a direct message), the exact text and, "
               "to reply in a thread, thread_ts from slack_messages.")
# Sizes and shapes are checked in code with fixed messages that never quote the value.
ARGUMENTS = schema({
    "conversation_id": {"type": "string", "description": "Exact id from slack_conversations"},
    "user_id": {"type": "string", "description": "A Slack user id, to send a direct message"},
    "text": {"type": "string", "description": "The exact message, 1 to 4000 characters"},
    "thread_ts": {"type": "string", "description": "ts of the thread's first message, to reply in that thread"},
}, ("text",))
_USER_ID = re.compile(r"^[UW][A-Z0-9]{2,20}$")
_TS = re.compile(r"^[0-9]{1,12}\.[0-9]{1,8}$")


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Signoff for the Global Ordubashy, but only once the owner's grant exists (default deny, as for WhatsApp); an
    explicit owner deny is respected; every other role is denied."""
    granted = overrides.get(name, defaults.get(name, "deny")) != "deny"
    return PolicyDecision("signoff" if role_id == "ordubashy" and scope == "global" and granted else "deny",
                          "slack_owner_approval")


class SlackSendOperations:
    def __init__(self, application, paths, programs, *, client_factory=Slack):
        self.app, self.paths, self.programs = application, paths, programs
        self.client_factory = client_factory
        application.slack_send = self

    # -- current installation and caller ------------------------------------------------------------------------------

    def settings(self):
        """The stored connection record of this instance (tokens included; never log it), or None."""
        return store.load(self.paths.instance_root)

    def client(self, record):
        return self.client_factory(record["user_token"])

    def bound_agent(self, uow):
        return access.bound_agent(self.paths, uow)

    def _access(self, ctx, uow):
        return access.require(self.app, self.paths, ctx, uow)

    # -- registration -------------------------------------------------------------------------------------------------

    def register(self, registry):
        registry.register(OperationDescriptor(OPERATION, ARGUMENTS, effect_kind="compound", supports_signoff=True,
            scope_kinds={"global"}, exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context", signoff_category="internal_change", description=DESCRIPTION,
            prepare=self.prepare, apply=self.apply, validate_targets=self.validate_targets,
            editable_fields=("text",), revise=self.revise, sends=True))
        return self

    # -- preparation: reads Slack, posts nothing -------------------------------------------------------------------------

    def _require_worker(self, uow):
        """The trusted ``slack.send`` program worker is registered when set-up finishes. Without it nothing can be
        proposed, queued or sent; the refusal is fixed and names no caller data."""
        unset = DomainError("operation_unavailable", NOT_SET_UP)
        authority = getattr(self.programs, "authority", None)
        if authority is None:
            raise unset
        try:
            authority.require_worker(authority.worker_id(PROGRAM, uow), None, uow)
        except DomainError:
            raise unset from None

    def prepare(self, ctx, args, options, uow):
        record = self._access(ctx, uow)
        self._require_worker(uow)
        args = plain(args)
        conversation_id, user_id, thread_ts = args.get("conversation_id"), args.get("user_id"), args.get("thread_ts")
        if (conversation_id is None) == (user_id is None):
            raise DomainError("validation_error", "Give exactly one of conversation_id and user_id",
                              field_errors={"conversation_id": "Give exactly one of conversation_id and user_id"})
        if user_id is not None and (not isinstance(user_id, str) or _USER_ID.fullmatch(user_id) is None or thread_ts):
            raise DomainError("validation_error", "user_id must be a Slack user id, and a new direct message has no thread",
                              field_errors={"user_id": "Not a Slack user id, or thread_ts was also given"})
        if thread_ts is not None and (not isinstance(thread_ts, str) or _TS.fullmatch(thread_ts) is None):
            raise DomainError("validation_error", "thread_ts must be a message ts from slack_messages",
                              field_errors={"thread_ts": "Not a message ts"})
        validate_payload(conversation_id if conversation_id is not None else "D000", args["text"])
        client = self.client(record)
        # Freeze the workspace and the owner's identity now; a later reconnect cannot send this message elsewhere.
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
                # Every check on the installation has passed, so say so: an agent must not read this as "sending is off".
                raise DomainError("not_found", "conversation_id is not a conversation of the owner's Slack; use an exact id "
                                  "from slack_conversations. This concerns this conversation only: Slack sending itself "
                                  "is set up and working") from None
        frozen = {"team_id": record["team_id"], "user_id": record["user_id"], "conversation_id": conversation_id}
        return self._build(ctx, args, frozen, record["team_name"], name, uow)

    def revise(self, ctx, original, changes, uow):
        # The workspace, identity and conversation stay the frozen ones; editing performs no Slack I/O.
        self.validate_targets(ctx, original, uow)
        self._require_worker(uow)
        args = {**plain(original.arguments), "text": changes["text"]}
        job = plain(self._job_change(original).values)["arguments_json"]
        validate_payload(job["conversation_id"], args["text"])
        fields = {field["path"]: field["after"] for field in plain(original.preview)["changes"][0]["fields"]}
        frozen = {key: job[key] for key in ("team_id", "user_id", "conversation_id")}
        return self._build(ctx, args, frozen, fields["workspace"], fields["conversation_name"], uow)

    def _build(self, ctx, args, frozen, workspace, conversation_name, uow):
        text, thread_ts = args["text"], args.get("thread_ts")
        builder = PlanBuilder(ctx, OPERATION, plain(args), TITLE, namespace="global", affected_scope={"kind": "global"})
        label = PreviewResource("slack_account", "personal", "Slack")
        builder.resources.append(label)
        job = {"scope": "global", **frozen, "text": text, **({"thread_ts": thread_ts} if thread_ts else {})}
        fields = [*unconfirmed_send_fields(uow, PROGRAM, job),
                  FieldChange("workspace", None, workspace or "(not available)"),
                  FieldChange("conversation_id", None, frozen["conversation_id"]),
                  FieldChange("conversation_name", None, conversation_name or "(not available)")]
        if thread_ts:
            fields.append(FieldChange("thread_ts", None, thread_ts))
        fields.append(FieldChange("text", None, text))
        builder.previews.append(StructuredPreview(label, tuple(fields)))
        builder.effects.append("After approval, posts exactly this text to exactly this conversation from the owner's "
                               "Slack account. Delivery and reading are not confirmed.")
        shown = (len(builder.resources), len(builder.previews), len(builder.effects))
        prepare_job(builder, uow, PROGRAM, job, programs=self.programs,
                    definition_extra={"slack_send": {"operation": OPERATION, "agent_id": ctx.principal_id}})
        # The exact job stays in the plan's changes (it is what approval applies), but the owner reviews the message, not
        # the queue row: drop the automatic job presentation and its effect line.
        del builder.resources[shown[0]:], builder.previews[shown[1]:], builder.effects[shown[2]:]
        return builder.build()

    # -- approval: recheck, then queue the exact job --------------------------------------------------------------------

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
        if (job.get("team_id") != record["team_id"] or job.get("user_id") != record["user_id"]
                or job.get("text") != args.get("text") or job.get("thread_ts") != args.get("thread_ts")
                or job.get("conversation_id") != (args.get("conversation_id") or job.get("conversation_id"))
                or values.get("kind") != PROGRAM):
            raise DomainError("forbidden", "The Slack connection changed since this proposal; propose again")

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        apply_records(ctx, plan, uow)
        return {"job_id": self._job_change(plan).resource.resource_id}
