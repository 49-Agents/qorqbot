from dataclasses import replace
import hashlib
import json
import logging
from operator import itemgetter
import re

from qorqut.agents.global_scope import active_global
from qorqut.signoffs.execution import execution_sql
from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, canonical_bytes, new_id
from qorqut_operations.signoffs.inputs import browser_action, validate_response
from qorqut_operations.signoffs.notes import eligible as has_owner_note
from qorqut_operations.signoffs.questions import is_questionnaire
from . import store
from .inbound import NOT_CURRENT, OUT_OF_DATE, attachment_marker, clean_text
from .outbox import enqueue_markup, enqueue_notice, enqueue_text

LOGGER = logging.getLogger(__name__)
POSTS = "telegram_signoff_posts"
UP, DOWN = "👍", "👎"
REFRESH_SECONDS = 24 * 3600  # Telegram deletes a bot's message only within 48 hours, so a card is replaced before
REACTION_FEEDBACK = "Owner reacted 👎 in Telegram"
BUTTON_FEEDBACK = "Owner rejected in Telegram"
SUMMARY_LINES = 20
TEXT_BUDGET = 3800
FACTS_BUDGET = 1800
EARLIER_MESSAGE = re.compile(r"\bwrote( here)?$")  # "They wrote", "You last wrote here"; as sgEarlierMessage in signoffs.js
DECISION_ATTEMPTS = 8
CALLBACK_DATA_LIMIT = 64  # bytes, by Telegram
# By form, in the order shown: the label, the letter in the button's data and the decision.
CARD_BUTTONS = {"action": (("Approve", "a", "approve"), ("Reject", "r", "reject")),
                "binary_input": (("Yes", "y", "yes"), ("No", "n", "no"))}
DECIDED_TOASTS = {"approve": "Approved.", "reject": "Rejected.", "yes": "Answered.", "no": "Answered."}
ALREADY_TOASTS = {decision: "Already " + toast.lower() for decision, toast in DECIDED_TOASTS.items()}
# A post that ended this way is not posted again for the same delivery and proposal.
SUPPRESSING = ("replied", "decision_failed", "send_failed")
RETRYABLE = (*store.HELD, "operation_unavailable", "storage_error", "lock_held")
STATUS_TEXTS = {"conflicted": "This is outdated and was not carried out",
                "failed": "This was approved but failed",
                "reconciliation_required": "This was approved, but it is not confirmed whether it was carried out"}
BROWSER_ACTION_HELP = "This is a browser action: open it in the app to do it."
HELP = {
    "action": "React 👍 to approve or 👎 to reject. A reply adds a comment and never decides.",
    "binary_input": "React 👍 for Yes or 👎 for No, or reply with a written answer.",
    "input": "Reply to this message with your answer. Choices can only be selected in the dashboard.",
}
CARD_HELP = {
    "action": "Tap Approve or Reject (or react 👍/👎). A reply adds a comment and never decides.",
    "binary_input": "Tap Yes or No (or react 👍/👎), or reply with a written answer.",
}
CHOICE_HELP = {
    "binary_input": "React 👍 for Yes or 👎 for No. A written reply is saved as a comment and leaves the question open.",
    "input": "This question needs a choice, which can only be selected in the dashboard. A written reply is saved as a comment "
             "and leaves the question open.",
}
KINDS = {"input_request": "Question"}
# The forms that only the dashboard answers: the title's kind, the help line and what a reaction is told.
IN_APP = {
    "draft_review": ("Draft review", "Edit, approve or reject the draft in the dashboard. Replies add comments; reactions do not answer the draft.",
                     "Edit, approve or reject this draft in the dashboard; a reaction does not answer it. "),
    "acknowledge": ("For your attention", "Acknowledge it in the dashboard. Replies add comments; reactions do not acknowledge.",
                    "Acknowledge this in the dashboard; a reaction does not acknowledge it. "),
}
REFUSED_REPLIES = {"too_long": "That reply is longer than 16000 characters, so it was not recorded.",
                   "control_characters": "That reply contains terminal control characters, so it was not recorded.",
                   "empty": "That reply had no text to record."}
# Their preview holds the recipient and the words of a personal message, which stay in the app.
PRIVATE_OPERATIONS = ("whatsapp_send", "whatsapp_send_file", "slack_send", "imessage_send")
# What a Signoff proposes now, and what a post froze of it.
_proposed = itemgetter("proposal_revision", "payload_hash", "status_revision")
_posted = itemgetter("proposal_revision", "payload_hash", "expected_status_revision")
_FROZEN = "signoff_id=? AND proposal_revision=? AND payload_hash=? AND expected_status_revision=?"


def bridgeable(item) -> bool:
    return item["operation_name"] not in PRIVATE_OPERATIONS


def _in_app(form):
    return is_questionnaire(form) or (form or {}).get("kind") in IN_APP


def form_of(row):
    """How Telegram can answer it: ``action``, ``binary_input`` (yes or no) or ``input`` (only a comment or a written answer)."""
    if row["category"] != "input_request":
        return "action"
    form = (row["preview_json"] or {}).get("input") or {}
    binary = (not _in_app(form) and form.get("selection_mode") == "single" and not form.get("notes_required")
              and sorted(choice["id"] for choice in form.get("choices", [])) == ["no", "yes"])
    return "binary_input" if binary else "input"


def tag(row):
    """Of a post's frozen binding, so that a changed proposal never matches an old card's buttons."""
    return hashlib.sha256(canonical_bytes([row["id"], *_posted(row)])).hexdigest()[:12]


def _button_data(post):
    """``{callback data: (label, decision)}``; computed again for a press, never stored."""
    return {f"s1:{post['id']}:{letter}:{tag(post)}": (label, decision)
            for label, letter, decision in CARD_BUTTONS.get(post["input_form"], ())}


def keyboard(post):
    """None for a post that is not decided with buttons."""
    buttons = [{"text": label, "callback_data": data} for data, (label, _) in _button_data(post).items()]
    if any(len(button["callback_data"].encode()) > CALLBACK_DATA_LIMIT for button in buttons):
        LOGGER.warning("A Signoff post identifier is too long for a Telegram button")
        return None
    return {"inline_keyboard": [buttons]} if buttons else None


def _undecided(row):
    return row is not None and row["state"] == "pending" and not row["superseded_by_id"]


def _matches(row, post):
    return _undecided(row) and _proposed(row) == _posted(post)


def _ignored(reason, toast=None):
    return "ignored", reason, toast and {"toast": toast}


def _posts(uow, where, *args):
    return [store.decode(row) for row in uow.connection.execute(f"SELECT * FROM {POSTS} WHERE {where}", args)]


def _exists(uow, sql, *args):
    return bool(uow.connection.execute(sql, args).fetchone())


class _Budget:
    """Cuts text to size and remembers in ``truncated`` that something was cut."""

    truncated = False

    def clip(self, value, limit):
        text = " ".join(str(value).split())
        if len(text) <= limit:
            return text
        self.truncated = True
        return text[:limit - 1] + "…"

    def first(self, items, limit):
        self.truncated |= len(items) > limit
        return items[:limit]

    def fit(self, lines, limit):
        used = 0
        for index, line in enumerate(lines):
            used += len(line) + 1
            if used > limit:
                self.truncated = True
                return lines[:index]
        return lines


class SignoffBridge:
    """Not a second way to decide: posts mirror the owner's deliveries of the host, and an accepted answer is stored as an intent
    (``decision_json``) that the host's Signoff service carries out.

    Checks call and replace the private methods too, so each keeps its parameters, also one that it does not read."""

    def __init__(self, bridge):
        self.bridge = bridge
        self._fingerprint = self._swept_at = None
        bridge.admit_hooks["signoff"], bridge.sent_hooks["signoff"] = self.admit, self.sent
        bridge.steps.append(self.run)

    @property
    def service(self):
        return getattr(self.bridge.runtime, "signoffs", None) or getattr(self.bridge.application, "signoffs", None)

    @property
    def _chat(self):
        return self.bridge.config.chat("signoffs")

    def owner_id(self, uow):
        return self.bridge.check_binding(uow)["owner"]

    def context(self, uow, project_id=None, *, owner=None):
        """``owner`` is the one that a stored intent was accepted under; nothing is built when that is no longer the pinned one."""
        pinned = self.owner_id(uow)
        if owner not in (None, pinned):
            raise DomainError("binding_changed", "The Telegram owner binding changed after this was accepted")
        return self.bridge.application.policy.context_for(pinned, project_id=project_id, review_project_id=project_id, uow=uow)

    @staticmethod
    def signoff(uow, signoff_id):
        return store.decode(store.first(uow, "SELECT * FROM signoffs WHERE id=?", signoff_id))

    @staticmethod
    def post_of(uow, **where):
        (column, value), = where.items()
        return store.decode(store.first(uow, f"SELECT * FROM {POSTS} WHERE {column}=?", value))

    def url(self, dto):
        place = "/global/signoffs" if dto.get("review_project_id") is None else dto.get("project_slug") or ""
        return f"{self.bridge.config.dashboard_origin or ''}/#{place}"

    def _notice(self, uow, update_id, code, text):
        enqueue_notice(self.bridge, uow, "signoffs", text, f"signoff:{update_id}:{code}")

    @staticmethod
    def _action_lines(dto, budget):
        preview, lines = dto["preview"], []
        if preview.get("not_before"):
            lines.append(f"Goes out {local_time.local(preview['not_before']):%a %Y-%m-%d %H:%M %Z}, also if you approve it earlier.")
        for change in budget.first(preview.get("changes") or [], 6):
            label = (change.get("resource") or {}).get("label", "")
            if change.get("kind") != "text":
                for field in (change.get("fields") or [])[:8]:
                    after = field.get("after")
                    after = local_time.shown(after) if isinstance(after, str) else after
                    lines.append(f"- {label} {field.get('path')}: {budget.clip(after, 240)}")
            elif (change.get("before") or dto.get("operation_name") == "preference_set") and isinstance(change.get("diff"), str):
                # Without the two lines that name the sides, and without the lines of positions.
                marked = [line for line in change["diff"].splitlines()[2:] if line.startswith(("+", "-", " "))]
                lines += [f"- {label}:", *(f"  {line[0]} {budget.clip(line[1:], 240)}" for line in budget.first(marked, 12))]
            else:
                lines.append(f"- {label}: {budget.clip(change.get('after', ''), 500)}")
        submission = (dto.get("platform") or {}).get("submission") or {}
        for name, value in budget.first(list(submission.items()), 10):
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            lines.append(f"  {name}: {budget.clip(value, 240)}")
        return lines + ["• " + budget.clip(effect, 220) for effect in budget.first(preview.get("effects") or [], 8)]

    @staticmethod
    def _input_lines(dto, budget):
        form = (dto["preview"] or {}).get("input") or {}
        return [budget.clip(form.get("explanation", ""), 1200), *(
            f"• {choice['id']}: {budget.clip(choice['label'], 80)} — {budget.clip(choice['explanation'], 200)}"
            for choice in form.get("choices", [])[:26])]

    def _fact_lines(self, dto, budget):
        """The same facts in the same order as the dashboard's card. The messages that came before are left out: the owner opens
        them on that card."""
        preview = dto["preview"] or {}
        lines = ["Reason: " + budget.clip(preview["rationale"], 500)] if preview.get("rationale") else []
        for fact in preview.get("facts") or []:
            if EARLIER_MESSAGE.search(fact["label"]):
                continue
            parts = [fact["text"], fact.get("at") and f"{self._age(fact['at'])}, {local_time.shown(fact['at'])}"]
            lines.append(f"{fact['label']}: " + budget.clip(" · ".join(filter(None, parts)), 450))
        return lines

    def _age(self, at):
        count, unit = max(0, int((store.parse(self.bridge.now()) - local_time.instant(at)).total_seconds() // 60)), "minute"
        if count >= 1440:
            count, unit = count // 1440, "day"
        elif count >= 60:
            count, unit = count // 60, "hour"
        return f"{count} {unit}{'s' * (count != 1)} ago"

    @staticmethod
    def _help(dto, form, buttons):
        asked = dto.get("input") or {}
        if is_questionnaire(asked):
            return (f"Answer all {len(asked['questions'])} questions together in the dashboard. Replies add comments; "
                    "reactions do not submit answers.")
        if asked.get("kind") in IN_APP:
            return IN_APP[asked["kind"]][1]
        if browser_action(asked):
            return BROWSER_ACTION_HELP
        if buttons:
            return CARD_HELP[form]
        chosen = ((dto.get("preview") or {}).get("input") or {}).get("selection_required")
        return chosen and CHOICE_HELP.get(form) or HELP[form]

    def render(self, dto, form, url):
        return self.compose(dto, form, url)[0]

    def compose(self, dto, form, url):
        """``(text, whether the card has buttons)``. A cut text has none: the owner decides only what they have seen whole."""
        question, attention = dto["category"] == "input_request", dto.get("attention") or {}
        kind = (dto.get("input") or {}).get("kind")
        title = IN_APP[kind][0] if kind in IN_APP else KINDS.get(dto["category"], "Approval")
        for limit in (1600, 800, 300, 0):
            budget = _Budget()
            body = budget.fit(self._input_lines(dto, budget) if question else self._action_lines(dto, budget), limit)
            facts = [] if question else budget.fit(self._fact_lines(dto, budget), FACTS_BUDGET)
            buttons = form in CARD_BUTTONS and not budget.truncated
            lines = [f"{title}: {dto['title']}",
                     f"{dto.get('project_name') or 'Global'} · requested by {dto.get('proposer_display_name') or 'an agent'}",
                     "", *body, "", *facts]
            if facts:
                lines.append("")
            if attention.get("reason"):
                lines.append("Why now: " + budget.clip(attention["reason"], 400))
            if attention.get("deadline"):
                lines.append("Deadline: " + local_time.shown(attention["deadline"]))
            lines += [self._help(dto, form, buttons), f"Open the Signoffs view: {url}"]
            if budget.truncated:
                lines.append(f"Truncated: the complete text is in the Signoffs view: {url}")
            text = "\n".join(lines).strip()
            if len(text) <= TEXT_BUDGET and store.utf16_units(text) <= store.MAX_UTF16_UNITS - 60:
                return text, buttons
        raise DomainError("validation_error", "The Signoff post does not fit a Telegram message")

    def fingerprint(self, uow):
        def row(sql):
            return tuple(uow.connection.execute(sql).fetchone() or (None,))
        return (row("SELECT value FROM change_sequences WHERE name='signoffs'")[0],
                row("SELECT count(*), max(rowid), count(dismissed_at) FROM signoff_notifications"),
                row("SELECT count(*), max(updated_at) FROM signoff_attention"))

    def run(self):
        bridge = self.bridge
        if not bridge.config.enabled or self.service is None:
            return False
        worked, now = self.execute_decisions(), bridge.now()
        with bridge.read() as uow:
            current = self.fingerprint(uow)
            due = _exists(uow, f"SELECT 1 FROM {POSTS} WHERE state='active' AND refresh_at<=? LIMIT 1", now)
            unsent = _exists(uow, f"SELECT 1 FROM {POSTS} p JOIN telegram_outbox o ON o.id=p.outbox_id WHERE p.state='queued' "
                             "AND o.state IN ('failed','cancelled') LIMIT 1")
        if (current != self._fingerprint or due or unsent or self._swept_at is None
                or (store.parse(now) - store.parse(self._swept_at)).total_seconds() >= bridge.timings["sweep_interval"]):
            worked = self.reconcile(current) or worked
        return worked

    def reconcile(self, fingerprint=None):
        bridge, current, changed = self.bridge, {}, []
        now = bridge.now()
        with bridge.write("signoffs.reconcile") as uow:
            state = store.get_state(uow)
            if state is None:
                return False
            ctx = self.context(uow)
            for delivery in self.service.notifications.deliveries_in(ctx, uow)["items"]:
                if delivery["kind"] == "summary":
                    changed.append(self._summary(uow, delivery, now))
                for item in delivery["items"]:
                    # An item that a summary lists only because it waits long gets no post of its own.
                    if bridgeable(item) and item["attention"]["notify"]:
                        current[item["id"]] = delivery, item
                    elif delivery["kind"] == "individual":
                        changed.append(self._private_waits(uow, item))
            for post in self._current_posts(uow):
                reason = self._retire_reason(uow, post, current, now, ctx.principal_id)
                if reason:
                    self.retire(uow, post, reason, now)
                    changed.append(True)
                elif post["signoff_id"] in current:
                    changed.append(self._follow_delivery(uow, post, current[post["signoff_id"]][0]))
            changed += [self._refresh(uow, ctx, post, current, now) for post in self._refreshable(uow, now)]
            for signoff_id, (delivery, item) in current.items():
                if self._needs_post(uow, signoff_id, delivery, item):
                    changed.append(self._create_post(uow, ctx, delivery, item, state, now))
            changed += [self._send_failures(uow, now), self._status_notices(uow, state, now), self._release_held(uow, now),
                        self.release_predecessors(uow, now)]
        if fingerprint is not None:
            self._fingerprint = fingerprint
        self._swept_at = now
        if any(changed):
            bridge.wake()
        return any(changed)

    def _summary(self, uow, delivery, now):
        """What is not mirrored here is only counted."""
        waiting = delivery["items"]
        shown = [item for item in waiting if bridgeable(item)][:SUMMARY_LINES]
        lines = [f"Still waiting for you: {len(waiting)}"]
        for item in shown:
            days = (store.parse(now) - store.parse(item["created_at"])).days
            since = f", {days} day{'s' * (days != 1)}" if days else ""
            lines.append(f"• {_Budget().clip(item['title'], 120)} ({item.get('project_name') or 'Global'}{since})")
        if len(waiting) > len(shown):
            lines.append(f"{'And ' if shown else ''}{len(waiting) - len(shown)} more in the app.")
        lines.append(f"Open the Signoffs view: {self.url({})}")
        return enqueue_notice(self.bridge, uow, "signoffs", "\n".join(lines), f"summary:{delivery['id']}")[2]

    def _private_waits(self, uow, item):
        text = "A personal message waits for your approval. Its text is only in the app: " + self.url(item)
        return enqueue_notice(self.bridge, uow, "signoffs", text, f"private:{item['id']}")[2]

    @staticmethod
    def _current_posts(uow):
        return _posts(uow, "state IN ('queued','active') AND input_form!='status' ORDER BY created_at, rowid")

    def _refreshable(self, uow, now):
        return _posts(uow, "state='active' AND input_form!='status' AND refresh_at<=? ORDER BY refresh_at, rowid LIMIT 20", now)

    def _refresh(self, uow, ctx, post, current, now):
        if post["signoff_id"] not in current:
            return False
        self.retire(uow, post, "refreshed", now, cleanup=False)
        return self._create_post(uow, ctx, *current[post["signoff_id"]], store.get_state(uow), now)

    @staticmethod
    def _follow_delivery(uow, post, delivery):
        """A newer delivery of the same proposal keeps the card: the owner is not notified again."""
        moved = delivery["id"] != post["notification_id"]
        if moved:
            store.change(uow, POSTS, post, notification_id=delivery["id"])
        return moved

    def _send_failures(self, uow, now):
        failed = False
        for post in self._current_posts(uow):
            outbox = store.outbox(uow, post["outbox_id"]) if post["state"] == "queued" and post["outbox_id"] else None
            if outbox and outbox["state"] in ("failed", "cancelled"):
                self.retire(uow, post, "send_failed", now)
                failed = True
        return failed

    def _retire_reason(self, uow, post, current, now, owner):
        """``current`` holds the owner's ``(delivery, item)`` by Signoff id."""
        message = store.message(uow, post["message_id"]) if post["message_id"] else None
        if message is not None and not store.in_destination(message, self._chat):
            return "chat_changed"
        row = self.signoff(uow, post["signoff_id"])
        if not _undecided(row):
            return "resolved"
        if post["signoff_id"] in current:
            return None if _proposed(current[post["signoff_id"]][1]) == _posted(post) else "replaced"
        attention = store.first(uow, "SELECT * FROM signoff_attention WHERE signoff_id=?", post["signoff_id"])
        if attention and attention["notify"] and (attention["snoozed_until"] or "") > now:
            return "snoozed"
        if not self._carried(uow, post, row, attention, owner):
            return "notify_cleared"
        # Nothing of the pinned owner can refresh it, so their next delivery publishes a new post.
        return "owner_changed" if post["refresh_at"] and post["refresh_at"] <= now else None

    @staticmethod
    def _carried(uow, post, row, attention, owner):
        """Whether this is still the live delivery of the owner before an explicit repin, for which the pinned owner has none yet."""
        if not (attention and attention["notify"] and post["notification_id"]):
            return False
        delivery = store.first(uow, "SELECT owner_id, dismissed_at, signoff_ids_json FROM signoff_notifications WHERE id=?",
                               post["notification_id"])
        return (bool(delivery) and delivery["owner_id"] != owner and delivery["dismissed_at"] is None
                and post["signoff_id"] in json.loads(delivery["signoff_ids_json"]) and _matches(row, post))

    @staticmethod
    def _needs_post(uow, signoff_id, delivery, item):
        return not (
            _exists(uow, f"SELECT 1 FROM {POSTS} WHERE signoff_id=? AND state IN ('queued','active') AND input_form!='status' LIMIT 1", signoff_id)
            or _exists(uow, f"SELECT 1 FROM {POSTS} WHERE {_FROZEN} AND notification_id=? AND retire_reason IN {SUPPRESSING} LIMIT 1",
                       signoff_id, *_proposed(item), delivery["id"]))

    def _detail(self, uow, ctx, item):
        project_id = item["review_project_id"]
        row = self.service._row(replace(ctx, project_id=project_id, review_project_id=project_id), item["id"], uow)
        return row, {**self.service._dto(row, uow), "project_name": item.get("project_name"), "project_slug": item.get("project_slug")}

    def _create_post(self, uow, ctx, delivery, item, state, now):
        row, dto = self._detail(uow, ctx, item)
        if row["state"] != "pending" or _proposed(row) != _proposed(item):
            return False
        form = form_of(row)
        text, buttons = self.compose(dto, form, self.url(dto))
        # A proposal the owner was already told about comes back without a sound, unless they asked to be reminded.
        silent = _exists(uow, f"SELECT 1 FROM {POSTS} WHERE {_FROZEN} AND input_form!='status' AND ifnull(retire_reason,'')!='snoozed' "
                         "LIMIT 1", row["id"], *_proposed(row))
        return self._publish(uow, row, text, form, state, now, buttons=buttons, silent=silent, category=row["category"],
                             notification_id=delivery["id"])

    def _publish(self, uow, row, text, form, state, now, *, buttons=False, silent=False, **values):
        proposal, payload_hash, status = _proposed(row)
        post = {"id": new_id(), "signoff_id": row["id"], "proposal_revision": proposal, "payload_hash": payload_hash,
                "expected_status_revision": status, "input_form": form, "state": "queued", "activation_at": state["activation_at"],
                "generation": (store.scalar(uow, f"SELECT max(generation) FROM {POSTS} WHERE signoff_id=?", row["id"]) or 0) + 1,
                "created_at": now, "updated_at": now, **values}
        message, outbox, _ = enqueue_text(self.bridge, uow, self._chat, text=text, purpose="signoff_post", source_kind="signoff",
                                          source_key=f"post:{post['id']}", reply_markup=keyboard(post) if buttons else None, silent=silent)
        uow.repository(POSTS).insert({**post, "message_id": message["id"], "outbox_id": outbox["id"]})
        return True

    def _status_notices(self, uow, state, now):
        """Says once that something decided here was not carried out. Such a post has the form ``status`` and decides nothing."""
        outcome, changed = execution_sql("s"), False
        for found in store.query(
                uow, f"SELECT s.id, {outcome} AS outcome FROM signoffs s WHERE s.category!='input_request' AND s.superseded_by_id IS NULL "
                f"AND s.state!='rejected' AND EXISTS (SELECT 1 FROM {POSTS} p WHERE p.signoff_id=s.id AND p.input_form!='status') "
                f"AND {outcome} IN {tuple(STATUS_TEXTS)}"):
            row, marker = self.signoff(uow, found["id"]), f"status:{found['outcome']}"
            if _exists(uow, f"SELECT 1 FROM {POSTS} WHERE signoff_id=? AND category=? AND input_form='status' "
                       "AND expected_status_revision=?", row["id"], marker, row["status_revision"]):
                continue
            dto = self.service._dto(row, uow)
            project = self._project(uow, row)
            name = project.get("name") or "Global"
            dto.update(project_name=name, project_slug=project.get("slug"))
            detail = (row["error_json"] or (row["execution_json"] or {}).get("error")
                      or ((dto.get("platform") or {}).get("execution") or {}).get("error"))
            detail = detail.get("message") if isinstance(detail, dict) else detail
            detail = _Budget().clip(detail if isinstance(detail, str) and detail else "no reason was recorded", 400)
            text = (f"Status: {dto['title']}\n{name}\n\n{STATUS_TEXTS[found['outcome']]}: {detail}\n"
                    f"Nothing was retried automatically.\nDetails are in the Signoffs view: {self.url(dto)}")
            changed = self._publish(uow, row, text[:store.MAX_UNICODE_CHARS], "status", state, now, category=marker)
        return changed

    @staticmethod
    def _project(uow, row):
        return (uow.repository("projects").get(row["review_project_id"]) if row["review_project_id"] else None) or {}

    def retire(self, uow, post, reason, now, *, cleanup=True, cancel_send=True):
        """A retired post decides nothing. ``cancel_send`` False is for ``admit``, whose verdict closes the outbox entry."""
        current = uow.repository(POSTS).get(post["id"])
        if current is None or current["state"] == "retired":
            return current
        retired = store.change(uow, POSTS, current, state="retired", retire_reason=reason, retired_at=now)
        outbox = store.outbox(uow, current["outbox_id"]) if cancel_send and current["outbox_id"] else None
        if outbox and outbox["state"] == "queued":
            store.set_outbox(uow, outbox, state="cancelled", error_code="post_retired")
        # A post that answers a reply which nobody has received yet is kept until ``_release_held``.
        if cleanup and not current["handoff_json"]:
            self._clean(uow, {**current, "retire_reason": reason}, now)
        return retired

    @staticmethod
    def _clean(uow, post, now):
        if post["message_id"]:
            store.enqueue_cleanup(uow, post["message_id"], f"signoff_{post['retire_reason']}", now=now)

    def release_predecessors(self, uow, now):
        """A replaced card is deleted only when no successor is still on its way."""
        rows = store.query(
            uow, f"SELECT p.* FROM {POSTS} p WHERE p.state='retired' AND p.retire_reason IN ('replaced','refreshed') "
            "AND p.handoff_json IS NULL AND p.message_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM telegram_cleanup_jobs c WHERE c.message_id=p.message_id) "
            f"AND NOT EXISTS (SELECT 1 FROM {POSTS} q WHERE q.signoff_id=p.signoff_id AND q.state='queued' AND q.input_form!='status')")
        for row in rows:
            self._clean(uow, row, now)
        return bool(rows)

    def admit(self, uow, outbox):
        post = self.post_of(uow, outbox_id=outbox["id"])
        if post is None or post["state"] == "retired":
            return "cancelled", "post_retired", "The Signoff post was retired before it was sent"
        if post["input_form"] == "status" or _matches(self.signoff(uow, post["signoff_id"]), post):
            return None
        self.retire(uow, post, "resolved", self.bridge.now(), cleanup=False, cancel_send=False)
        return "cancelled", "post_stale", "The Signoff changed before its post was sent"

    def sent(self, uow, outbox, provider_id):
        post = self.post_of(uow, outbox_id=outbox["id"])
        if post is None:
            return
        now = self.bridge.now()
        if post["state"] == "queued":
            refresh_at = None if post["input_form"] == "status" else store.plus(now, REFRESH_SECONDS)
            store.change(uow, POSTS, post, state="active", refresh_at=refresh_at)
        self.release_predecessors(uow, now)

    @staticmethod
    def _intend(uow, post, item, now, **intent):
        store.change(uow, POSTS, post, decision_json={**intent, "update_id": item["update_id"], "at": now, "state": "pending", "attempts": 0,
                                                      "binding": item["binding"]})

    def _decide(self, uow, post, item, now, kind, decision, feedback):
        if decision != "reject" or has_owner_note(uow, post["signoff_id"]):
            feedback = None
        self._intend(uow, post, item, now, kind=kind, decision=decision, feedback=feedback)
        return {"post_id": post["id"], "decision": decision}

    def route_reaction(self, uow, item, now):
        """It names no topic, so only the stored message tells where the owner reacted; elsewhere it gets no notice."""
        new, old = item.get("new") or [], item.get("old") or []
        added = [emoji for emoji in new if emoji not in old]
        thumb = next((emoji for emoji in added if emoji in (UP, DOWN)), None)
        if thumb is None:
            return _ignored("not_a_decision_reaction")
        ambiguous = len(added) != 1 or {UP, DOWN} <= set(new)
        message = store.message_by_provider(uow, item["chat_id"], item["message_id"])
        if message is not None and not store.in_destination(message, self._chat):
            return _ignored("other_destination")
        post = self.post_of(uow, message_id=message["id"]) if message else None
        if post is None or post["input_form"] == "status":
            return _ignored("ambiguous_reaction" if ambiguous else "not_actionable" if post else "unknown_post")
        if ambiguous:
            self._notice(uow, item["update_id"], "ambiguous", "Both 👍 and 👎 (or another reaction) are on that post, so nothing was "
                         "decided. Leave exactly one of them to decide, or reply to comment.")
            return _ignored("ambiguous_reaction")
        row = self.signoff(uow, post["signoff_id"])
        if post["state"] != "active" or not _matches(row, post):
            self._notice(uow, item["update_id"], "stale", self._stale_text(uow, row, "Your reaction decided nothing"))
            return _ignored("stale_post")
        if post["decision_json"] is not None:
            return _ignored("decision_already_recorded")
        if post["input_form"] == "input":
            self._notice(uow, item["update_id"], "form", self._no_reaction(row) + self._record_link(uow, row))
            return _ignored("reaction_not_supported")
        _, _, decision = CARD_BUTTONS[post["input_form"]][thumb == DOWN]
        return "done", None, self._decide(uow, post, item, now, "reaction", decision, REACTION_FEEDBACK)

    @staticmethod
    def _no_reaction(row):
        form = row["preview_json"].get("input") or {}
        if browser_action(form):
            return BROWSER_ACTION_HELP + " "
        if is_questionnaire(form):
            return "Answer these questions together in the dashboard; a reaction does not submit them. "
        if form.get("kind") in IN_APP:
            return IN_APP[form["kind"]][2]
        return ("This request needs a written answer, so a reaction cannot answer it. Reply to its post, or answer it in the "
                "dashboard: ")

    def route_callback(self, uow, item, now):
        """The third value's ``toast`` answers the press."""
        placed = item.get("chat_id") is not None and item.get("message_id") is not None
        message = store.message_by_provider(uow, item["chat_id"], item["message_id"]) if placed else None
        known = message is not None and store.in_destination(message, self._chat)
        post = self.post_of(uow, message_id=message["id"]) if known else None
        if post is None or message["direction"] != "outbound" or post["input_form"] == "status":
            return _ignored("not_a_signoff_card", NOT_CURRENT)
        data = item.get("data")
        _, decision = _button_data(post).get(data if isinstance(data, str) else None, (None, None))
        if decision is None or post["state"] != "active" or not _matches(self.signoff(uow, post["signoff_id"]), post):
            self._remove_buttons(uow, message)
            return _ignored("stale_card", OUT_OF_DATE)
        intent = post["decision_json"]
        if intent is not None:
            return _ignored("decision_already_recorded",
                            ALREADY_TOASTS[decision] if intent.get("decision") == decision else "Already decided.")
        return "done", None, {**self._decide(uow, post, item, now, "button", decision, BUTTON_FEEDBACK), "toast": DECIDED_TOASTS[decision]}

    def _remove_buttons(self, uow, message):
        enqueue_markup(self.bridge, uow, self._chat, message, source_kind="signoff_buttons", source_key=f"buttons:{message['id']}")

    def route_reply(self, uow, chat, item, now):
        update_id, reply = item["update_id"], (item.get("reply") or {}).get("message_id")
        parent = store.message_by_provider(uow, chat.chat_id, reply) if reply else None
        post = self.post_of(uow, message_id=parent["id"]) if store.in_destination(parent, chat) else None
        if post is None:
            self._notice(uow, update_id, "hint", "Reply directly to a Signoff post to respond to it; other messages here are not read.")
            return _ignored("not_a_signoff_reply")
        attachments, text, refusal = item.get("attachments") or [], None, item.get("refused")
        if not refusal and (item.get("text") or not attachments):
            text, refusal = clean_text(item.get("text") or "")
        if attachments and not refusal:
            text = "\n".join(filter(None, (text, attachment_marker(attachments))))
            self._notice(uow, update_id, "attachments", "Attachments are not supported: only the text was recorded. Files, images and "
                         "voice are never downloaded. Send text, or use the dashboard upload flow for files.")
        message = store.insert_message(
            uow, direction="inbound", chat=chat, purpose="signoff_reply", body=f"[not delivered: {refusal}]" if refusal else text, now=now,
            occurred_at=item["sent_at"], reply_to_id=parent["id"], reply_to_telegram_id=reply, update_id=update_id,
            telegram_message_id=item["message_id"])
        if refusal:
            self._notice(uow, update_id, "refused", REFUSED_REPLIES[refusal])
            return "done", "refused_" + refusal, {"recorded": False}
        row, result = self.signoff(uow, post["signoff_id"]), {"post_id": post["id"]}
        if row is None:
            return _ignored("unknown_signoff")
        live = post["state"] == "active" and post["decision_json"] is None and _matches(row, post)
        if live and row["category"] == "input_request" and self.answers_alone(row, text):
            self._intend(uow, post, item, now, kind="reply", decision="respond", message_id=message["id"])
            return "done", None, {**result, "recorded": "pending_response"}
        note_id = self.comment(uow, row, text, message, now, post=post, retire_post=live, binding=item["binding"])
        if note_id is None:
            return "done", "comment_failed", {**result, "recorded": False}
        if not live:
            self._notice(uow, update_id, "stale-reply", self._stale_text(
                uow, row, "Your reply was saved as a comment on the original Signoff and decided nothing"))
        return "done", None, {**result, "recorded": "comment", "note_id": note_id}

    def _record_link(self, uow, row):
        """There is no link to one proposal: this opens the Signoffs view of its workspace."""
        current = row["superseded_by_id"] and self.signoff(uow, row["superseded_by_id"]) or row
        return self.url({"review_project_id": current["review_project_id"], "project_slug": self._project(uow, current).get("slug")})

    def _stale_text(self, uow, row, outcome):
        if row is None:
            return f"{outcome}: that Signoff no longer exists."
        why = ("it was replaced by a newer proposal" if row["superseded_by_id"] else "it is no longer pending" if row["state"] != "pending"
               else "that post is no longer the current one")
        return f"{outcome}, because {why}. Open the Signoffs view (it lists what is current there): {self._record_link(uow, row)}"

    @staticmethod
    def answers_alone(row, text):
        """Whether the text without a choice is a valid response."""
        form = row["preview_json"]["input"]
        if _in_app(form) or form.get("selection_required"):
            return False
        try:
            validate_response(form, text, [])
        except DomainError:
            return False
        return True

    def comment(self, uow, row, text, message, now, *, post=None, retire_post=False, binding=None):
        """Returns the note's id, or None when it could not be saved. ``post`` is the one answered, live or not."""
        note = self._append_note(uow, row, text)
        if note is None:
            self._notice(uow, message["update_id"], "comment-failed", "Your reply could not be saved on the Signoff, so it stays here "
                         "and nothing was deleted. Open the Signoff in the dashboard to comment.")
            return None
        if self.handoff(uow, row, note["id"], message, now, post=post, binding=binding) and retire_post and post is not None:
            self.retire(uow, post, "replied", now)
        return note["id"]

    def _append_note(self, uow, row, text):
        """A refusal leaves nothing partial."""
        run = uow.connection.execute
        run("SAVEPOINT telegram_note")
        try:
            return self.service.notes.append(self.context(uow, row["review_project_id"]), row, text, uow)
        except DomainError:
            run("ROLLBACK TO telegram_note")
        finally:
            run("RELEASE telegram_note")

    def handoff(self, uow, row, note_id, message, now, *, post=None, binding=None):
        """Whether the proposer gets the reply. If not, the reply and the post it answers are held (``handoff_json``). ``binding`` is
        the identity that the reply was accepted under."""
        binding = binding or self.bridge.check_binding(uow)
        if self._can_receive(uow, row):
            self._queue_input(uow, row, note_id, message, now, binding)
            return True
        self._notice(uow, message["update_id"], "undeliverable", "Your reply was saved on the Signoff, but its proposer is not active, "
                     "so nobody will receive it yet. It is kept here until the proposer is active again; reassign or open it in the "
                     "dashboard.")
        current = post and uow.repository(POSTS).get(post["id"])
        held = list(current["handoff_json"] or []) if current else []
        if current and all(entry["note_id"] != note_id for entry in held):
            held.append({"note_id": note_id, "message_id": message["id"], "signoff_id": row["id"], "binding": binding})
            store.change(uow, POSTS, current, handoff_json=held)
        return False

    @staticmethod
    def _can_receive(uow, row):
        agent_id = row["proposer_agent_id"]
        return bool(agent_id) and active_global(uow.connection, agent_id) is not None

    def _queue_input(self, uow, row, note_id, message, now, binding):
        """Under a binding that changed since, nothing is queued: the note and its inbox event already hold the reply."""
        agent_id = row["proposer_agent_id"]
        try:
            self.bridge.verify_frozen(uow, binding)
            current = True
        except DomainError as exc:
            if exc.code in store.MISMATCH_CODES:
                raise
            current = False
        if current and not _exists(uow, "SELECT 1 FROM telegram_owner_inputs WHERE correlation_id=? AND agent_id=?", note_id, agent_id):
            profile = (uow.repository("agent_profiles", project_id=None).get(agent_id)
                       or store.first(uow, "SELECT * FROM agent_profiles WHERE agent_id=?", agent_id))
            uow.repository("telegram_owner_inputs").insert({
                "id": new_id(), "purpose": "signoff_reply", "state": "queued", "message_id": message["id"], "correlation_id": note_id,
                "agent_id": agent_id, "signoff_id": row["id"], "target_fingerprint": store.target_fingerprint(profile),
                "owner_principal_id": binding["owner"], "config_generation": binding["generation"],
                "binding_fingerprint": binding["fingerprint"], "created_at": now, "updated_at": now})
        store.enqueue_cleanup(uow, message["id"], "signoff_reply_handed_off", now=now)

    def _release_held(self, uow, now):
        released = False
        for post in _posts(uow, "handoff_json IS NOT NULL ORDER BY updated_at, rowid LIMIT 50"):
            waiting = []
            for entry in post["handoff_json"]:
                row, message = self.signoff(uow, entry["signoff_id"]), store.message(uow, entry["message_id"])
                if row is None or message is None:
                    continue
                if self._can_receive(uow, row):
                    self._queue_input(uow, row, entry["note_id"], message, now, entry.get("binding") or self.bridge.check_binding(uow))
                else:
                    waiting.append(entry)
            if len(waiting) == len(post["handoff_json"]):
                continue
            released = True
            post = store.change(uow, POSTS, post, handoff_json=waiting or None)
            if not waiting and post["state"] == "retired":
                self._clean(uow, post, now)
            elif not waiting and post["state"] == "active":
                self.retire(uow, post, "replied", now)
        return released

    def execute_decisions(self):
        now = self.bridge.now()
        with self.bridge.read() as uow:
            posts = _posts(uow, "json_extract(decision_json,'$.state')='pending' "
                           "AND ifnull(json_extract(decision_json,'$.next_attempt_at'),'')<=? ORDER BY updated_at, rowid LIMIT 5", now)
        for post in posts:
            self._execute(post, post["decision_json"], now)
        return bool(posts)

    def _call(self, post, intent, row, ctx, text):
        reply, decision = intent["kind"] == "reply", intent["decision"]
        # A press stands for the reaction it replaces, so both have one key.
        key = f"telegram:{post['id']}:reply:{intent['update_id']}" if reply else f"telegram:{post['id']}:reaction"
        common = {"idempotency_key": key, **{name: post[name] for name in ("proposal_revision", "payload_hash", "expected_status_revision")}}
        if decision in ("approve", "reject"):
            return self.service.review(ctx, row["id"], decision=decision, feedback=intent.get("feedback"), **common)
        return self.service.respond(ctx, row["id"], notes=text if reply else "", selected_choices=[] if reply else [decision], **common)

    @staticmethod
    def _refusal(exc):
        """``(code, message)``; a mismatch of the pinned identity stops the whole pass instead."""
        if exc.code in store.MISMATCH_CODES:
            raise exc
        return exc.code, exc.message

    def _execute(self, post, intent, now):
        """Under the identity that the decision was accepted under, or not at all."""
        bridge, frozen, refusal = self.bridge, intent.get("binding"), None
        with bridge.read() as uow:
            row = self.signoff(uow, post["signoff_id"])
            reply = store.message(uow, intent["message_id"]) if intent.get("message_id") else None
            try:
                if frozen is None:
                    raise DomainError("binding_changed", "The decision has no frozen Telegram binding")
                bridge.verify_frozen(uow, frozen)
                ctx = self.context(uow, row["review_project_id"], owner=frozen["owner"]) if row else None
            except DomainError as exc:
                refusal = self._refusal(exc)
        if row is None:
            return self._finish(post, "failed", "unknown_signoff", now)
        if refusal is None:
            try:
                # Again right before the call, for a change since the read above.
                with bridge.read() as uow:
                    bridge.verify_frozen(uow, frozen)
                result = self._call(post, intent, row, ctx, reply["body"] if reply else "")
                if result.status not in ("ok", "accepted"):
                    error = result.error or {}
                    refusal = error.get("code", "operation_failed"), error.get("message", "")
            except DomainError as exc:
                refusal = self._refusal(exc)
        if refusal is None:
            return self._finish(post, "done", None, now)
        code, detail = refusal
        if code in RETRYABLE and intent.get("attempts", 0) + 1 < DECISION_ATTEMPTS:
            self._retry(post, intent, code, now)
        elif code in ("stale_signoff", "revision_conflict", "invalid_transition", "not_found"):
            self._finish(post, "stale", code, now)
        else:
            self._finish(post, "failed", code, now, detail=detail)

    @staticmethod
    def _still_pending(uow, post):
        current = uow.repository(POSTS).get(post["id"])
        return current if current and (current["decision_json"] or {}).get("state") == "pending" else None

    def _retry(self, post, intent, code, now):
        with self.bridge.write("signoffs.decision.retry") as uow:
            current = self._still_pending(uow, post)
            if current:
                attempts = current["decision_json"].get("attempts", 0) + 1
                store.change(uow, POSTS, current, decision_json={
                    **current["decision_json"], "attempts": attempts, "last_error": code,
                    "next_attempt_at": store.plus(now, self.bridge.backoff(attempts))})

    def _finish(self, post, outcome, code, now, *, detail=None):
        """``outcome`` is done, stale or failed. A failure keeps the card and the owner's reply on screen."""
        with self.bridge.write("signoffs.decision.finish") as uow:
            current = self._still_pending(uow, post)
            if current is None:
                return
            intent = {**current["decision_json"], "state": outcome, "code": code, "finished_at": now}
            row = self.signoff(uow, post["signoff_id"])
            reply = store.message(uow, intent["message_id"]) if intent.get("message_id") else None
            if reply and row and outcome != "failed":
                if outcome == "stale":
                    # It cannot decide any more, but the owner's words are still recorded.
                    note_id = (self._append_note(uow, row, reply["body"]) or {}).get("id")
                    if note_id is None:
                        outcome, code = "failed", "comment_failed"
                        intent.update(state=outcome, code=code)
                else:
                    note_id = (row["decision_json"] or {}).get("message_id")
                    if not note_id:
                        store.enqueue_cleanup(uow, reply["id"], "signoff_reply_handed_off", now=now)
                if note_id:
                    intent["note_id"] = note_id
                    self.handoff(uow, row, note_id, reply, now, post=post, binding=intent["binding"])
            # Read again: a handoff that is held changed the post.
            store.change(uow, POSTS, uow.repository(POSTS).get(post["id"]), decision_json=intent)
            self.retire(uow, post, {"done": "resolved", "stale": "stale"}.get(outcome, "decision_failed"), now, cleanup=outcome != "failed")
            if outcome == "stale" and reply is None and (row or {}).get("state") != "conflicted":
                said = (f"That Signoff changed before {'your tap' if intent['kind'] == 'button' else 'your reaction'} was applied, "
                        "so nothing was decided")
                self._notice(uow, intent["update_id"], "stale-result", self._stale_text(uow, row, said) if row else said + ".")
            elif outcome == "failed":
                self._notice(uow, intent["update_id"], "failed", f"Your response could not be applied ({code}). Open the Signoff in the "
                             "dashboard to decide it.")
        self.bridge.wake()

    def status_counts(self, uow):
        return {name: store.scalar(uow, f"SELECT count(*) FROM {POSTS} WHERE {where}") for name, where in (
            ("active_posts", "state='active' AND input_form!='status'"), ("queued_posts", "state='queued'"),
            ("pending_decisions", "json_extract(decision_json,'$.state')='pending'"), ("held_replies", "handoff_json IS NOT NULL"))}
