"""The Signoff warning for a message whose identical earlier send was never confirmed.

A lost provider answer leaves a send that may have arrived. Proposing the same message again is allowed, and the owner's
approval is the deliberate resend; this read-only check gives that proposal's preview the one field saying so. It reads the
stored jobs and Signoffs only: no provider call, no new store, nothing refused. The sentence is frozen in the proposal, so it
tells the state at the time of the proposal and cannot change what approval checks."""

from __future__ import annotations

from qorqut import retired_operations
from qorqut.composition import public_ids
from qorqut_operations.contracts import FieldChange, canonical_hash, plain
from qorqut_operations.local_time import shown
from qorqut_operations.storage.repositories import decode_row

FIELD = "send_warning"
# Error codes with which a send call itself says that nothing was sent. A later read-back lookup fails with the same codes,
# so they prove a refusal only on a job's first attempt (see ``sent_nothing``).
REFUSALS = frozenset({
    "validation_error", "not_found", "forbidden", "operation_unavailable", "slack_reconnect_required", "slack_missing_scope",
    "fastmail_sender_identity_denied", "fastmail_account_mismatch", "google_sender_identity_denied", "google_account_mismatch",
    "google_reconnect_required", "google_api_not_enabled", "google_scope_missing"})
# ``slack_error`` is also an unreadable reply, and these words of Slack's do not say whether the message was posted.
SLACK_REFUSED = "Slack refused the request ("
SLACK_UNSURE = ("fatal_error", "internal_error", "request_timeout", "service_unavailable", "unknown")


def _content(job, account):
    """What makes two jobs the same message: the whole stored job, or for email its account, tool and message fields."""
    args = job.get("arguments")
    if not isinstance(args, dict):
        return job                       # Slack and WhatsApp jobs hold only the account, the conversation and the content
    message = {key: value for key, value in args.items() if key not in ("account_id", "rationale") and value not in (None, "", [])}
    for key in ("to", "cc", "bcc"):
        if key in message:
            message[key] = sorted(address.lower() for address in message[key])
    if "from_address" in message:
        message["from_address"] = message["from_address"].lower()
    if "attachments" in message:
        # By content alone: a job made before files were named by source holds the digest as ``sha256``.
        message["attachments"] = sorted(item.get("expected_sha256") or item["sha256"] for item in message["attachments"])
    return {"account_id": account(job.get("account_id")), "operation": retired_operations.canonical(job["operation"]),
            "message": message}


def sent_nothing(job):
    """Whether this job, which reached its send call, is proven to have sent nothing. Anything less certain is not confirmed."""
    error = job["error_json"] or {}
    if error.get("code") == "external_failed" or ((job["result_json"] or {}).get("external_receipt") or {}).get("state") == "failed":
        return True                      # the email engine's own receipt says the provider rejected it
    # The job does not record which call failed. On its first attempt no recovery has run, so the failure is the send
    # call's own. After an earlier wait a real refusal is warned about too: a lost send must never go without a warning.
    if job["state"] != "failed" or job["attempts"] != 1:
        return False
    if error.get("code") == "slack_error":
        message = str(error.get("message"))
        return message.startswith(SLACK_REFUSED) and message[len(SLACK_REFUSED):].rstrip(")") not in SLACK_UNSURE
    return error.get("code") in REFUSALS


def unconfirmed_send_fields(uow, program, job, *, account=lambda value: value):
    """The preview fields to add to a proposal of ``job`` for the send program ``program``: none, or the one warning about
    the newest identical send that was dispatched and never confirmed. ``account`` maps a stored email job's account name
    to the current one."""
    wanted = canonical_hash(_content(plain(job), account))
    rows = uow.connection.execute(
        "SELECT * FROM jobs WHERE project_id IS NULL AND kind=? AND state<>'succeeded' "
        "AND json_extract(result_json,'$.dispatch_intent') IS NOT NULL ORDER BY created_at DESC, id DESC", (program,))
    for row in map(decode_row, rows.fetchall()):
        if sent_nothing(row) or canonical_hash(_content(row["arguments_json"], account)) != wanted:
            continue
        signoff = uow.connection.execute("SELECT id FROM signoffs WHERE state='applied' "
                                         "AND json_extract(apply_result_json,'$.data.job_id')=?", (row["id"],)).fetchone()
        if signoff is None:
            continue
        name = public_ids.names(uow, [("record", signoff["id"])]).get(signoff["id"], signoff["id"])
        state = ("not confirmed after checking" if row["state"] in ("failed", "cancelled")
                 else "not confirmed yet and still being checked")
        return (FieldChange(FIELD, None, f"An identical message may already have been sent: the result of Signoff {name}, "
                            f"approved at {shown(row['created_at'])}, was never confirmed, and when this was proposed it was {state}."),)
    return ()
