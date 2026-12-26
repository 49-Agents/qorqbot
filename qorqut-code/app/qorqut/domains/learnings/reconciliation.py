from copy import deepcopy
from datetime import datetime, timezone


PROMPT = """
RECONCILIATION EXTENSION (overrides the comparison restrictions above):
Compare fresh items with EACH OTHER as well as existing items. Also compare
unreviewed open existing items with each other to clear older pending findings.
The later ID may be an existing UNREVIEWED OPEN item for these resolutions.
Never change an accepted/rejected item or use a rejected answer as replacement.
Use source_at,
source/resource identifiers, quotes, dates and entity names to distinguish events.
The same day's explicit answer should replace its unanswered question in the
review queue. A later explicit correction can replace an earlier statement.
Newer alone does NOT mean truer: a partial refund does not settle the full refund,
and a recommendation is not a decision. Different entities or conditions are
not duplicates. Preserve tentative wording, exceptions and historical dates.

In addition to merges/duplicates/contradicts, return:
"resolutions": [{"earlier":"<fresh or existing id>", "later":"<fresh or unresolved existing id>",
  "kind":"answered|updated|duplicate", "reason":"Explain the evidence connecting these statements",
  "same_subject":true, "complete":true, "explicit":true, "earlier_uncertain":false,
  "replacement_state":"resolved|partial|pending|uncertain",
  "earlier_quote":"exact supporting substring of earlier owner_quote",
  "later_quote":"exact supporting substring of later owner_quote"}].
Judge each boolean independently; do not default them to true. same_subject means
the SAME person, project, contract/obligation, time period and conditions, not
just matching names. complete means no unresolved part of the older claim remains.
explicit means directly stated resolution or replacement, not your inference.
earlier_uncertain is true only for an unresolved question or stated uncertainty.
An uncertainty can be labelled fact, e.g. 'We do not know whether the invoice was
paid'. Later confirmed full payment can resolve it across days or weeks. Use
source_at, NEVER extraction/creation date, to determine which evidence is newer.
Partial payment, a promise to pay, a different invoice, and an unconfirmed agent
assertion do not resolve uncertainty about full payment of the original invoice.
Assess replacement_state independently of whether the newer text is informative:
partial means the obligation is only partly settled; pending means a promised or
anticipated resolution; uncertain means the new status is still unknown. Only
resolved means a definitive full resolution or explicit complete replacement.
For partial payments use partial even if the payment status is now better known.
Do not label such a pair updated to bypass this restriction. Keep unresolved
obligations available for owner review; being more informative is insufficient
for automatic rejection. A complete replacement of a plan can be resolved even
when execution of the new plan is future work.
answered: a later explicit fact/decision fully answers the earlier question.
updated: a later explicit statement replaces the earlier plan/fact; not merely
related commentary, an inference, partial progress, or an unanswered follow-up.
duplicate: the kept later item contains the FULL meaning of the earlier item;
The kept item may contain additional supported facts, but must retain every
claim in the earlier one. Never treat an unanswered question as a duplicate fact.
Use merges for ordinary same-tag duplicates; equivalent ideas may merge across
context/delta classification. Never turn a suggestion into a decided instruction.
Each earlier ID may appear in only one resolution. No cycles or chains of
resolutions; choose the final complete answer and point all earlier items to it.
Never discard a question unless it is actually answered, or an old fact unless
its replacement is explicit. When uncertain report a conflict or no relationship.
contradicts now accepts a fresh OR existing id in its 'existing' field. Report
fresh-versus-fresh disagreements too. Do not also merge/resolve a conflict pair.
Existing owner-reviewed items must remain unchanged; resolutions against them
are proposed updates for review. Do not rewrite candidate text in this response.
"""
STATEMENTS = ("fact", "decision", "rule")


def _event_time(item):
    evidence = item.get("evidence") or {}
    stamp = evidence.get("source_at") or (evidence.get("source") or {}).get("at")
    try:
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def _elapsed(old, new):
    """Seconds from ``old`` to ``new``; 0 when a time is unknown or ``new`` is not later."""
    before, after = _event_time(old), _event_time(new)
    return max(0, (after - before).total_seconds()) if before and after else 0


def _same(key, old, new):
    return old.get(key) == new.get(key)


def _untouched(item):
    return not item.get("reviewed") and item.get("state", "open") == "open"


def supersession_supported(old, new, assessment, kind):
    """The structural evidence a proposed supersession needs; whether the texts mean it stays the model's judgement."""
    if not (_elapsed(old, new) and _same("bucket", old, new) and _same("scope", old, new)
            and new.get("said_by") in ("owner", "owner_selected")) or old.get("contradicts") or new.get("contradicts"):
        return False
    if (scope := old.get("scope")) in ("agent", "agent_kind"):
        observed = old.get("observed", {}).get(scope)
        if not observed or observed != new.get("observed", {}).get(scope):
            return False
    if (any(assessment.get(field) is not True for field in ("same_subject", "complete", "explicit"))
            or assessment.get("replacement_state") != "resolved"):
        return False
    for item, field in ((old, "earlier_quote"), (new, "later_quote")):
        quote, evidence = assessment.get(field), item.get("evidence", {}).get("owner_quote")
        if not (isinstance(quote, str) and quote.strip() and isinstance(evidence, str) and quote in evidence):
            return False
    was, now = old.get("tag"), new.get("tag")
    if kind == "answered":
        return (was in ("question", "fact") and assessment.get("earlier_uncertain") is True
                and now in ("fact", "decision") and old.get("bucket") == "context")
    return kind == "updated" and was in STATEMENTS and now in STATEMENTS


def _plausible(kind, old, new, proposal, supersession_mode):
    was, now = old.get("tag"), new.get("tag")
    if kind == "duplicate":
        return was == now and (_same("bucket", old, new) or was == "idea")
    if not _elapsed(old, new) or new.get("said_by") not in ("owner", "owner_selected", "human") or not _same("bucket", old, new):
        return False
    if kind == "updated":
        return was in STATEMENTS and now in STATEMENTS
    uncertain = supersession_mode and was == "fact" and proposal.get("earlier_uncertain") is True
    return (was == "question" or uncertain) and now in ("fact", "decision") and old.get("bucket") == "context"


def apply_resolutions(items, existing, proposals, aliases, conflicts, run_id, stats, *, supersession_mode=None):
    """-> (items still standing, evidence lines). Mutates ``items`` and ``stats``; ``existing`` is only copied.

    Duplicates and same-day replacements apply by themselves, everything else becomes a proposal for the owner."""
    known = {item["id"]: deepcopy(item) for item in existing}
    fresh = {item["id"]: item for item in items}
    everything = {**known, **fresh}

    def canonical(identity):
        seen = set()
        while isinstance(identity, str) and identity in aliases and identity not in seen:
            seen.add(identity)
            identity = aliases[identity]
        return identity if isinstance(identity, str) else None

    proposed = {}
    for proposal in proposals:
        if isinstance(proposal, dict):
            earlier, later = canonical(proposal.get("earlier")), canonical(proposal.get("later"))
            old, new = everything.get(earlier), everything.get(later)
            kind, reason = proposal.get("kind"), proposal.get("reason")
            if (old and new and earlier != later and kind in ("answered", "updated", "duplicate")
                    and isinstance(reason, str) and reason.strip() and len(reason) <= 2000 and _same("scope", old, new)
                    and frozenset((earlier, later)) not in conflicts
                    and _plausible(kind, old, new, proposal, supersession_mode)):
                proposed[earlier, later, kind] = reason, proposal
                continue
        stats["ignored"] += 1

    earlier_ids, later_ids = [key[0] for key in proposed], {key[1] for key in proposed}
    gone, lines = set(), []
    for (earlier, later, kind), (reason, assessment) in list(proposed.items())[:100]:
        old, new = everything[earlier], everything[later]
        supersession = bool(supersession_mode and earlier in known and kind != "duplicate")
        # Fan-out, chains and cycles are ambiguous, and a reviewed item never replaces another.
        if (earlier_ids.count(earlier) != 1 or later in earlier_ids or earlier in later_ids
                or supersession and not _untouched(new)):
            stats["ignored"] += 1
            continue
        automatic = _untouched(old) and not old.get("reconciliation_reviewed")
        if supersession:
            eligible = automatic and supersession_supported(old, new, assessment, kind)
            automatic = supersession_mode == "apply" and eligible
        else:
            automatic = automatic and (kind == "duplicate" or 0 < _elapsed(old, new) <= 86400)
        automatic = automatic and not any(earlier in pair for pair in conflicts)
        relation = {"kind": kind, "reason": reason, "earlier": deepcopy(old), "automatic": automatic}
        if supersession:
            relation.update(supersession=True, eligible=eligible, assessment=deepcopy(assessment))
            if any(made.get("supersession") and made.get("kind") == kind and made.get("automatic") == automatic
                   and made.get("earlier", {}).get("id") == earlier
                   and _same("revision", made.get("earlier", {}), old) for made in new.get("reconciliations", [])):
                continue
        new.setdefault("reconciliations", []).append(relation)
        if later in known:
            lines.append({"kind": "related", "of": later, "revision": new.get("revision"), "reconciliations": [relation]})
        counted = "resolved" if automatic else "proposed_updates"
        stats[counted] = stats.get(counted, 0) + 1
        if automatic:
            if supersession:
                stats["superseded"] = stats.get("superseded", 0) + 1
            if earlier in fresh:
                gone.add(earlier)
            else:
                lines.append({"kind": "superseded" if supersession else "reconciled", "of": earlier, "into": later,
                              "run": run_id, "revision": old.get("revision")})
    return [item for item in items if item["id"] not in gone], lines
