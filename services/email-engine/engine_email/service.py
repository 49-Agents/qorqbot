import json
import re
import threading
from datetime import datetime, timedelta, timezone

from . import routes
from . import store as store_module
from .fastmail import ProviderError
from .history import PrivateHistory
from .mailbox_settings import load_settings
from .models import Outgoing, digest_of
from .store import Store
from .verification import verify_approved_message

ACCOUNT_CURSOR = "@account"
RETRY_DELAYS = (60, 120, 300, 600, 900, 1800, 3600)  # Seconds.
UNSENT = {"queued", "creating", "draft"}
PENDING = UNSENT | {"sending", "accepted", "uncertain"}


class IntentConflict(ValueError):
    pass


class IntentCancelled(ValueError):
    pass


def intent_request_id(client_id, intent_id):
    return "itg-" + digest_of(f"{client_id}:{intent_id}")[:40]


def provider_status(exc):
    status = getattr(exc, "status", None)
    return status if type(status) is int and 100 <= status <= 599 else None


class EmailService:
    def __init__(self, settings, store, provider, *, outlook_provider=None):
        settings = provider.settings = load_settings(settings, store)
        self.settings, self.store, self.provider = settings, store, provider
        self.history = PrivateHistory(settings.history, provider.account_id, settings.database) if settings.history else None
        if self.history is None and any(sender.enabled for sender in settings.shared_senders):
            raise ValueError("Enabled shared sending requires private history")
        store.history = self.history
        store.flush_history()
        store.bind_provider(provider.account_id)
        store.bind_senders(settings.shared_senders)
        if settings.outlook_web:
            store.bind_outlook_provider(settings.outlook_web)
            if outlook_provider is None:
                from .outlook_web import OutlookWeb
                outlook_provider = OutlookWeb(settings.outlook_web, store=store, history=self.history, fastmail=provider)
        self.outlook_provider = outlook_provider
        changed = store.bind_mailboxes(settings.mailboxes)
        # Replies an earlier run missed must stop their sends before anything is dispatched.
        for mailbox in settings.mailboxes:
            store.correlate_replies(mailbox.ref, mailbox.project_id, recover=True)
        if changed:
            self.reset_sync()
        # intent_lock is never held during provider I/O; whoever needs both takes send_lock first.
        self.send_lock, self.sync_lock, self.history_lock, self.intent_lock = (threading.Lock() for _ in range(4))

    def close(self):
        try:
            if self.outlook_provider is not None:
                self.outlook_provider.close()
        finally:
            self.provider.close()

    def outbound_provider(self, row):
        if row["transport"] == "fastmail":
            return self.provider
        if row["transport"] != "outlook_web" or self.outlook_provider is None or self.history is None:
            raise ProviderError("outlook_web_unavailable", status=503)
        return self.outlook_provider

    def _outlook_status(self):
        return self.outlook_provider.status() if self.outlook_provider is not None else {}

    def shared_sender_metadata(self):
        status, quota, metadata = self._outlook_status(), self.store.shared_quota(), []
        for sender in self.settings.shared_senders:
            available = sender.transport == "fastmail" or status.get("available") is True
            item = {**sender.model_dump(), "shared_quota": quota, "send_available": sender.enabled and available}
            if sender.transport == "outlook_web":
                health = self.sender_health(sender)
                if health is not None:
                    item.update(health=health, send_available=sender.enabled and health["status"] == "healthy")
                collector = status.get("collector", {})
                item["collector"] = {"state": collector.get("state", "unavailable"),
                    "last_success_at": collector.get("last_success_at")}
            metadata.append(item)
        return metadata

    def sender_health(self, sender):
        if sender.transport != "outlook_web" or self.settings.outlook_health_file is None:
            return None
        from .outlook_health import read_health
        health, status = read_health(self.settings.outlook_health_file, sender.account_ref), self._outlook_status()
        # A page that responds does not clear a failure the provider reported itself.
        if health["status"] == "healthy" and status.get("available") is False and status.get("error"):
            health = {**health, "status": "unavailable", "reason": status["error"]}
        return health

    # Collection

    def collect_outlook(self):
        if self.outlook_provider is None:
            return {"state": "disabled"}
        if self.history is None:
            raise ValueError("Outlook collection requires private history")
        return self.outlook_provider.collect_history(self.history)

    def collect_history(self):
        if self.history is None:
            return {"state": "disabled"}
        if not self.history_lock.acquire(blocking=False):
            return {"state": "running"}
        try:
            self.store.flush_history()
            return self.provider.collect_history(self.history)
        except ProviderError as exc:
            self.history.collection_gap(exc.code, exc.status)
            raise
        finally:
            self.history_lock.release()

    def reset_sync(self):
        for mailbox in self.settings.mailboxes:
            self.store.reset_folder(mailbox.ref, mailbox.folder_id)
        self.store.reset_folder(ACCOUNT_CURSOR, "all")

    def sync(self):
        if not self.settings.mailboxes:
            return {"state": "idle", "errors": []}
        if not self.sync_lock.acquire(blocking=False):
            return {"state": "running"}
        try:
            return {"state": "synced" if self._sync_pages() else "syncing", "errors": []}
        except ProviderError as exc:
            if exc.status == 410:
                self.reset_sync()
            self._mark_mailboxes("partial", exc.code)
            return {"state": "partial", "errors": [{"error": exc.code}]}
        finally:
            self.sync_lock.release()

    def _mark_mailboxes(self, state, error=None):
        for mailbox in self.settings.mailboxes:
            self.store.mailbox_status(mailbox.ref, state, error)

    def _sync_pages(self):
        self._mark_mailboxes("syncing")
        self.provider.folders()
        cursor = (self.store.folder(ACCOUNT_CURSOR, "all") or {}).get("cursor")
        seen = set()
        for _ in range(20):
            if cursor and cursor in seen:
                raise ProviderError("repeated_jmap_continuation")
            seen.add(cursor)
            data = self.provider.delta(cursor)
            cursor, complete = data["cursor"], data["complete"]
            touched = sorted({item["id"] for item in data["items"]}.union(data["destroyed"]))
            for mailbox in self.settings.mailboxes:
                owned = {item["id"]: item for item in data["items"] if self.provider.owner(item) == mailbox}
                self.store.sync_page(mailbox.ref, mailbox.folder_id,
                    [owned.get(identity, {"id": identity, "@removed": {}}) for identity in touched], cursor, complete=complete)
            # The account cursor moves last: after an interruption the page is read again, which does no harm.
            self.store.sync_page(ACCOUNT_CURSOR, "all", [], cursor, complete=complete)
            if complete:
                for mailbox in self.settings.mailboxes:
                    self.store.mailbox_status(mailbox.ref, "synced")
                    self.store.correlate_replies(mailbox.ref, mailbox.project_id)
                return True
        return False

    # Sending

    def verify_draft(self, mailbox, message, draft, *, provider=None):
        verify_approved_message(provider or self.provider, mailbox, message, draft,
            check_approval=lambda: self._check_approval(message))

    def submit(self, message):
        mailbox = self.settings.mailbox(message.mailbox)
        with self.send_lock:
            row = self.store.send(message.request_id)
            if row:
                if row["digest"] != message.digest():
                    raise ValueError("Request ID already belongs to different content")
                return self.reconcile(row)
            sender = self.settings.sender(mailbox, message)
            row, created = self.store.begin_send(message, queued=sender is not None)
            return self.start_send(mailbox, message, row, sender) if created else self.reconcile(row)

    @staticmethod
    def expired(message):
        return message.expires_at is not None and datetime.fromisoformat(message.expires_at) <= datetime.now(timezone.utc)

    def _check_approval(self, message):
        if self.expired(message):
            raise ProviderError("approval_expired", status=400)

    def _save(self, row, state, result, **values):
        return Store.receipt(self.store.save_send(row["request_id"], state, result=result, **values))

    def _expire(self, row, *, exc=None, stage=None):
        """Only for a caller that knows the submission never started: this frees the reserved quota."""
        result = {"error": "approval_expired", "not_sent": True}
        if exc is not None:
            if isinstance(exc, ProviderError):
                result["provider_status"] = exc.status
            result["reconciliation"] = self.reconciliation_diagnostics({**row, "state": "failed"}, result, stage=stage,
                exc=exc, previous=json.loads(row["result"]).get("reconciliation"), retry=False)
        return self._save(row, "failed", result)

    def _flush_before_dispatch(self, row, message):
        try:
            self.store.flush_history()
        except Exception as exc:
            if self.expired(message):
                self._expire(row)
                if isinstance(exc, (ProviderError, ValueError)):
                    # As another type it passes the handlers that would overwrite the expired receipt.
                    raise RuntimeError("Failed to flush send history") from exc
            raise

    def integration_revoked(self, message):
        intent = self.store.integration_intent_by_request(message.request_id)
        if intent is None:
            return False
        client = next((item for item in self.settings.integrations if item.client_id == intent["client_id"]), None)
        return client is None or not routes.submit_permitted(self, client, message.mailbox, message.project_id, message.sender_ref)

    def _reserve(self, message, sender):
        """(receipt, row): the receipt is set when dispatch must halt."""
        reserved, row = self.store.reserve(message.request_id, sender)
        if row["state"] in UNSENT and self.expired(message):
            return self._expire(row), row
        return None if reserved else Store.receipt(row), row

    def start_send(self, mailbox, message, row, sender, *, scheduled=False):
        if row["state"] == "queued" and self.integration_revoked(message):
            return self._save(row, "canceled", {"reason": routes.REVOKED_REASON, "not_sent": True})
        if stopped := self.store.guard_dispatch(row):
            return stopped
        if self.expired(message):
            return self._expire(row)
        refresh = getattr(self.outlook_provider, "refresh_quota", None)
        if sender and refresh:
            try:
                self._check_approval(message)
                refresh()
            except Exception as exc:
                # Nothing is reserved or written yet, so the queued approval may simply be tried again.
                error = exc if isinstance(exc, (ProviderError, ValueError)) else ProviderError("outlook_quota_refresh_failed")
                if self.expired(message):
                    return self._expire(row, exc=error, stage="quota")
                return self.reconciliation_receipt(row, error, stage="quota", scheduled=scheduled)
            if self.expired(message):
                return self._expire(row)
        if sender:
            halted, row = self._reserve(message, sender)
            if halted:
                return halted
        self._flush_before_dispatch(row, message)
        if stopped := self.store.guard_dispatch(row):
            return stopped
        try:
            provider = self.outbound_provider(row)
            self._check_approval(message)
            identity = provider.create_draft(mailbox, message).get("id")
            if not isinstance(identity, str) or not identity:
                raise ProviderError("missing_provider_draft", uncertain=True)
            self.store.save_send(message.request_id, "draft", draft_id=identity)
            return self.prepare_and_send(mailbox, message, identity, scheduled=scheduled)
        except ProviderError as exc:
            return self.record_error(message.request_id, exc, scheduled=scheduled, approval=message)

    def prepare_and_send(self, mailbox, message, identity, *, scheduled=False):
        try:
            sender = self.settings.sender(mailbox, message)
        except ValueError as exc:
            raise ProviderError("mailbox_configuration_changed") from exc
        self._check_approval(message)
        if sender:
            halted, _ = self._reserve(message, sender)
            if halted:
                return halted
        row = self.store.send(message.request_id)
        if row["transport"] != (message.transport or "fastmail"):
            raise ProviderError("saved_transport_mismatch", status=400)
        provider = self.outbound_provider(row)
        self._check_approval(message)
        draft = provider.get_message(mailbox, identity)
        self._check_approval(message)
        self.verify_draft(mailbox, message, draft, provider=provider)
        self._check_approval(message)
        # From this row on no recovery submits the message again.
        row = self.store.save_send(message.request_id, "sending", draft_internet_message_id=draft.get("internetMessageId"))
        self._flush_before_dispatch(row, message)
        if stopped := self.store.guard_dispatch(row, final=True):
            return stopped
        if self.expired(message):
            return self._expire(row)
        submission = provider.send_draft(mailbox, identity, message)
        return self.reconcile(self.store.save_send(message.request_id, "accepted", result={"submission": submission}),
            scheduled=scheduled)

    # Diagnostics

    @staticmethod
    def transient_error(exc):
        status = getattr(exc, "status", None)
        return (getattr(exc, "uncertain", False) or type(status) is int and (status == 429 or status >= 500)
            or getattr(exc, "code", None) == "fastmail_connection_failed")

    @staticmethod
    def failure_code(exc):
        if isinstance(exc, ProviderError) and isinstance(exc.code, str) and re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,99}", exc.code):
            return exc.code
        return "reconciliation_configuration_invalid" if isinstance(exc, ValueError) else "provider_reconciliation_failed"

    @staticmethod
    def failure_stage(row, stage=None):
        return stage or ("submission" if row["state"] in {"sending", "accepted", "uncertain"} else "draft")

    @staticmethod
    def submission_status(row, result, *, stage=None, exc=None):
        final = {"sent": "confirmed", "failed": "failed", "canceled": "failed"}.get(row["state"])
        if final:
            return final
        if exc is not None and stage == "submission":
            return "uncertain" if EmailService.transient_error(exc) else "failed"
        submission = result.get("submission") if isinstance(result, dict) else None
        if isinstance(submission, dict):
            return {"final": "confirmed", "canceled": "failed"}.get(submission.get("undoStatus"), "waiting")
        return {"sending": "submitting", "uncertain": "uncertain"}.get(row["state"], "waiting")

    @staticmethod
    def project_copy_status(row, *, stage=None, exc=None):
        if row["state"] == "sent":
            return "linked"
        refused = exc is not None and stage == "project_copy" and not EmailService.transient_error(exc)
        return "blocked" if refused or row["state"] in {"failed", "canceled"} else "pending"

    @staticmethod
    def correlation(row, result):
        submission = result.get("submission")
        found = {"request_id": row["request_id"], "draft_id": row.get("draft_id"),
            "submission_id": submission.get("id") if isinstance(submission, dict) else None}
        for key in ("submission_id", "message_id", "internet_message_id", "native_internet_message_id"):
            found[key] = result.get(key) or found.get(key)
        return {key: value for key, value in found.items() if value}

    def _failure(self, row, stage, exc):
        status = provider_status(exc)
        return {"stage": self.failure_stage(row, stage), "code": self.failure_code(exc),
            **({"provider_status": status} if status else {})}

    def reconciliation_diagnostics(self, row, result, *, stage=None, exc=None, previous=None, retry=True):
        previous = previous if isinstance(previous, dict) else {}
        failure = None if exc is None else self._failure(row, stage, exc)
        prior = previous.get("failure") if isinstance(previous.get("failure"), dict) else None
        count = previous.get("check_count", 0) if prior == failure else 0
        count = count + 1 if type(count) is int and count >= 0 else 1
        checked_at, next_check_at = store_module.now(), None
        if retry:
            delay = RETRY_DELAYS[min(count, len(RETRY_DELAYS)) - 1]
            retry_after = getattr(exc, "retry_after", None)
            if type(retry_after) is int:
                delay = max(delay, retry_after)
            next_check_at = (datetime.fromisoformat(checked_at).astimezone(timezone.utc) + timedelta(seconds=delay)).isoformat()
        return {"submission_status": self.submission_status(row, result, stage=stage, exc=exc),
            "project_copy_status": self.project_copy_status(row, stage=stage, exc=exc),
            "correlation": self.correlation(row, result), "last_check_at": checked_at, "check_count": count,
            "next_check_at": next_check_at, "retry_safety": "same_request_no_resend",
            **({"failure": failure} if failure else {})}

    def _diagnose(self, row, result, prior, exc, stage, scheduled):
        """The saved diagnostics while an unscheduled look meets the same failure again, else new ones."""
        if not scheduled and isinstance(prior, dict) and prior.get("failure") == self._failure(row, stage, exc):
            return prior
        return self.reconciliation_diagnostics(row, result, stage=stage, exc=exc, previous=prior, retry=row["state"] in PENDING)

    def record_error(self, request_id, exc, *, stage=None, scheduled=False, approval=None):
        row = self.store.send(request_id)
        if row["state"] in UNSENT and approval is not None and self.expired(approval):
            return self._expire(row, exc=exc, stage=stage)
        transient, state = self.transient_error(exc), "failed"
        if row["state"] in {"sending", "accepted"} and (transient or exc.status is None):
            state = "uncertain"
        elif row["state"] in {"creating", "draft"} and transient:
            state = row["state"]
        result = {"error": exc.code, "provider_status": exc.status,
            **({"not_sent": True} if state == "failed" and row["state"] in UNSENT else {})}
        result["reconciliation"] = self._diagnose({**row, "state": state}, result,
            json.loads(row["result"]).get("reconciliation"), exc, stage, scheduled)
        return self._save(row, state, result)

    def reconciliation_receipt(self, row, exc=None, *, stage=None, scheduled=False):
        """Notes how a lookup went; the state and the evidence of the send stay as they are."""
        previous = json.loads(row["result"])
        prior = previous.get("reconciliation")
        result = {key: value for key, value in previous.items()
            if key not in {"reconciliation", "reconciliation_error", "reconciliation_provider_status"}}
        if exc is not None:
            if status := provider_status(exc):
                result["reconciliation_provider_status"] = status
            result["reconciliation_error"] = self.failure_code(exc)
            result["reconciliation"] = self._diagnose(row, result, prior, exc, stage, scheduled)
        elif scheduled and row["state"] in PENDING:
            result["reconciliation"] = self.reconciliation_diagnostics(row, result, stage=stage, previous=prior)
        return Store.receipt(row) if result == previous else self._save(row, row["state"], result)

    # Recovery

    def reconcile(self, row, *, scheduled=False):
        """Takes a send one step further from what was saved; never submits a message a second time."""
        if row["state"] not in PENDING:
            return Store.receipt(row)
        request_id, stage, original = row["request_id"], None, None
        try:
            mailbox = self.settings.mailbox(row["mailbox"])
            original = Outgoing.model_validate_json(row["payload"])
            if row["transport"] != (original.transport or "fastmail"):
                raise ValueError("Saved transport does not match the approval")
            unsent = row["state"] in UNSENT
            if unsent:
                try:
                    sender = self.settings.sender(mailbox, original)
                except ValueError:
                    return self.record_error(request_id, ProviderError("mailbox_configuration_changed", status=400),
                        scheduled=scheduled, approval=original)
                if self.expired(original):
                    return self._expire(row)
                if row["state"] == "queued":
                    return self.start_send(mailbox, original, row, sender, scheduled=scheduled)
                if stopped := self.store.guard_dispatch(row):
                    return stopped
            provider = self.outbound_provider(row)
            stage = "draft"
            if not row["draft_id"]:
                if unsent:
                    self._check_approval(original)
                draft = provider.find_draft(mailbox, request_id)
                if draft is None:
                    if unsent and self.expired(original):
                        return self._expire(row)
                    return self.reconciliation_receipt(row, scheduled=scheduled)
                row = self.store.save_send(request_id, "draft" if row["state"] == "creating" else "uncertain", draft_id=draft["id"])
            if row["state"] == "draft":
                try:
                    return self.prepare_and_send(mailbox, original, row["draft_id"], scheduled=scheduled)
                except ProviderError as exc:
                    return self.record_error(request_id, exc, scheduled=scheduled, approval=original)
            stage = "submission"
            saved = json.loads(row["result"])
            submission = saved.get("submission")
            if not submission or submission.get("undoStatus") not in {"final", "canceled"}:
                submission = provider.submission(mailbox, row["draft_id"], original)
                if submission:
                    prior = saved.get("reconciliation")
                    row = self.store.save_send(request_id, row["state"], result={"submission": submission,
                        **({"reconciliation": prior} if isinstance(prior, dict) else {})})
            outcome = submission.get("undoStatus") if submission else None
            if outcome == "final":
                stage = "project_copy"
                message = provider.get_message(mailbox, row["draft_id"])
                result = {"message_id": message["id"], "internet_message_id": message.get("internetMessageId"),
                    "conversation_id": message.get("conversationId"), "sent_at": submission.get("sendAt"),
                    "submission_id": submission["id"], "url": message.get("webLink"), "delivery": "submission_confirmed"}
                if row["transport"] == "outlook_web":
                    result.update(outlook_message_id=message.get("outlookMessageId"),
                        outlook_conversation_id=message.get("outlookConversationId"),
                        native_internet_message_id=message.get("nativeInternetMessageId"))
                row = self.store.save_send(request_id, "sent", result=result)
            elif outcome == "canceled":
                row = self.store.save_send(request_id, "failed", result={"error": "provider_submission_canceled"})
            return self.reconciliation_receipt(row, scheduled=scheduled)
        except (ProviderError, ValueError) as exc:
            row = self.store.send(request_id) or row
            if row["state"] in UNSENT and original is not None and self.expired(original):
                return self._expire(row, exc=exc, stage=stage)
            return self.reconciliation_receipt(row, exc, stage=stage, scheduled=scheduled)

    def reconcile_pending(self, *, scheduled=False):
        with self.send_lock:
            self.store.flush_history()
            rows = self.store.pending_sends(due_only=scheduled, as_of=store_module.now())
        results = []
        for pending in rows:
            with self.send_lock:
                row = self.store.send(pending["request_id"])
                if row is not None:
                    results.append(self.reconcile(row, scheduled=scheduled))
                self.store.flush_history()
        return results

    def cancel(self, mailbox, request_id):
        with self.send_lock:
            row = self.store.cancel_queued(request_id, mailbox)
            self.store.flush_history()
            return Store.receipt(row)

    # Integration intents

    @staticmethod
    def intent_receipt(intent_row, send_row):
        identity = {key: intent_row[key] for key in ("intent_id", "client_id", "request_id", "category", "workflow_owner")}
        if send_row is None:
            # An older engine could save the intent alone, so a transmission cannot be ruled out.
            return {**identity, "state": "uncertain", "transmission_began": True, "updated_at": intent_row["created_at"],
                "result": {"error": "missing_send_record"}}
        result, state = send_row["result"], send_row["state"]
        result = json.loads(result) if isinstance(result, str) else result
        public = {"sent": "confirmed", "canceled": "cancelled", "failed": "failed", "uncertain": "uncertain"}.get(state)
        if public is None:
            deferred = result.get("reason") in {"sender_quota", "shared_sender_quota"}
            public = "capacity_deferred" if deferred else "queued" if state == "queued" else "sending"
        return {**identity, "state": public, "transmission_began": state != "queued" and not result.get("not_sent"),
            "updated_at": send_row["updated_at"], "result": result}

    @staticmethod
    def tombstone_receipt(client, intent_id, tombstone):
        return {"intent_id": intent_id, "client_id": client.client_id, "request_id": None, "category": None,
            "workflow_owner": None, "state": "cancelled", "cancelled": True, "transmission_began": False, "tombstone": True,
            "updated_at": tombstone["created_at"], "result": {"reason": "integration_canceled", "not_sent": True}}

    def submit_intent(self, client, submission):
        """Queues a new intent, or returns the receipt of one already recorded; sending happens in a later pass."""
        correlation, payload, stop = submission.correlation, submission.message, submission.correlation.stop_key
        project_id, mailbox_ref = payload.get("project_id"), payload.get("mailbox")
        if correlation.workflow_owner not in (None, client.workflow_owner):
            raise ValueError("correlation.workflow_owner must match the integration client")
        if correlation.project_id not in (None, project_id):
            raise ValueError("correlation.project_id must match message.project_id")
        if stop.project_id != project_id:
            raise ValueError("correlation.stop_key.project_id must match message.project_id")
        if mailbox_ref in client.allowed_mailboxes and client.project_ids and project_id not in client.project_ids:
            raise ValueError("Project is outside this integration client's scope")
        if not routes.submit_permitted(self, client, mailbox_ref, project_id, payload.get("sender_ref")):
            raise ValueError("Mailbox is outside this integration client's scope")
        if (payload.get("expires_at") or submission.expires_at) != submission.expires_at:
            raise ValueError("The wrapped message's expires_at must match the envelope deadline")
        message = Outgoing.model_validate({**payload, "request_id": intent_request_id(client.client_id, submission.intent_id),
            "category": submission.category, "workflow_owner": client.workflow_owner, "stop_key": stop.model_dump(),
            "expires_at": submission.expires_at})
        mailbox = self.settings.mailbox(message.mailbox)
        digest = message.digest()
        # Intent, queued send and history event commit together, and only if no cancellation came first.
        with self.intent_lock, self.store.write_transaction() as db:
            if self.store.cancellation_tombstone(client.client_id, submission.intent_id, db=db):
                raise IntentCancelled("Intent was cancelled before this submission")
            intent = self.store.integration_intent(client.client_id, submission.intent_id, db=db)
            if intent:
                if intent["payload_digest"] != digest:
                    raise IntentConflict("Intent already recorded with different content")
                return self.intent_receipt(intent, self.store.send(intent["request_id"], db=db))
            self.settings.sender(mailbox, message)  # Refuses now what could never be sent.
            intent, _ = self.store.begin_integration_intent(db=db, client_id=client.client_id, intent_id=submission.intent_id,
                request_id=message.request_id, payload_digest=digest, workflow_owner=client.workflow_owner,
                project_id=message.project_id, mailbox=message.mailbox, category=submission.category,
                stop_contact_key=stop.contact_key, stop_project_id=stop.project_id, correlation=correlation.model_dump(),
                **correlation.model_dump(include={"campaign_id", "enrollment_id", "step_index", "manifest_digest"}))
            return self.intent_receipt(intent, self.store.begin_send(message, queued=True, db=db)[0])

    def intent(self, client, intent_id):
        with self.intent_lock:
            if row := self.store.integration_intent(client.client_id, intent_id):
                return self.intent_receipt(row, self.store.send(row["request_id"]))
            tombstone = self.store.cancellation_tombstone(client.client_id, intent_id)
            return self.tombstone_receipt(client, intent_id, tombstone) if tombstone else None

    def cancel_intent(self, client, intent_id):
        """An unknown id is recorded as cancelled, so that a submission still on its way is refused."""
        with self.send_lock, self.intent_lock:
            with self.store.write_transaction() as db:
                intent = self.store.integration_intent(client.client_id, intent_id, db=db)
                if intent is None:
                    return self.tombstone_receipt(client, intent_id,
                        self.store.record_cancellation_tombstone(client.client_id, intent_id, db=db))
                row = self.store.cancel_send_if_queued(intent["request_id"], reason="integration_canceled", missing_ok=True, db=db)
            if row is not None:
                self.store.flush_history()
            return self.intent_receipt(intent, row)

    def handoff(self, client, thread_or_message_id, request):
        destination = request.workflow_owner or client.workflow_owner
        if destination not in {client.workflow_owner, *client.handoff_destinations}:
            raise ValueError("workflow_owner must be the client's own owner or a configured handoff destination")
        target = {"thread_or_message_id": thread_or_message_id, "workflow_owner": destination}
        digest = digest_of(json.dumps(target, sort_keys=True))
        mailboxes, project_ids = routes.handoff_scope(self, client)
        row, _ = self.store.begin_handoff(thread_or_message_id, request.idempotency_key, client_id=client.client_id,
            source_owner=client.workflow_owner, destination_owner=destination, payload_digest=digest,
            result={**target, "client_id": client.client_id, "ownership": "transferred"}, mailboxes=mailboxes,
            project_ids=project_ids)
        if row["payload_digest"] != digest:
            raise IntentConflict("Handoff already recorded with different content")
        return {"thread_or_message_id": row["thread_or_message_id"], "idempotency_key": row["idempotency_key"],
            **json.loads(row["result"])}
