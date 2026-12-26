"""The lists of Signoffs and the search in them. The caller of these functions has checked the context."""

import base64
import json
import re
from dataclasses import replace

from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash
from qorqut_operations.errors import require
from qorqut_operations.near_spelling import PLACES, near_spellings, stands
from qorqut_operations.records.locate import ScopeReach, marks
from qorqut_operations.storage.repositories import decode_row
from .inputs import ACKNOWLEDGE_SQL
from .ports import ABSENT

STATES = ("pending", "approved", "applied", "rejected", "conflicted", "failed", "answered", "cancelled")
SEARCHES = {"query", "target", "operation_name"}
# What a cursor is bound to.
FILTERS = ("states", "proposer_principal_id", "initiated_by_principal_id", "category", "execution_states", "responded", "include_managed",
           "operation_name", "target", "query", "order")
SETS = ("states", "execution_states")
ONE_VALUE_FILTERS = ("category", "operation_name", "proposer_principal_id", "initiated_by_principal_id", "responded")
TARGET = """(EXISTS (SELECT 1 FROM json_each(s.expected_targets_json) t WHERE json_extract(t.value,'$.resource.resource_id')=?)
OR EXISTS (SELECT 1 FROM json_tree(s.preview_json) f, json_tree(CASE WHEN f.type='object' THEN f.value ELSE '{}' END,'$.after') v
WHERE f.type='object' AND json_extract(f.value,'$.path') IN
('chat_id','conversation_id','recipient','recipient_id','target','target_id','to','cc','bcc') AND v.type='text' AND v.value=?))"""


class Condition:
    """An SQL condition on the Signoffs ``s``, made of fixed texts and their parameters. It is only ever narrowed."""

    def __init__(self, uow, sql, values):
        self.uow, self.sql, self.values = uow, sql, [*values]

    def also(self, sql, *values):
        self.sql += f" AND {sql}"
        self.values += values

    def select(self, columns, tail="", *values):
        return self.uow.connection.execute(f"SELECT {columns} FROM signoffs s WHERE {self.sql} {tail}", [*self.values, *values])


def make_cursor(kind, binding, position):
    return base64.urlsafe_b64encode(canonical_bytes({"kind": kind, "binding": binding, "position": position})).decode().rstrip("=")


def read_cursor(cursor, kind, binding):
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 4096:
            raise ValueError
        value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        position = value.pop("position")
        if value != {"kind": kind, "binding": binding}:
            raise ValueError
        return position
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise DomainError("validation_error", "Cursor does not match this caller, review project, or query") from exc


def _sequence(cursor, kind, binding, name):
    position = 0 if cursor in (0, "0") and kind == "updated" else read_cursor(cursor, kind, binding)
    require(type(position) is int and position >= 0, f"Invalid {name} cursor position")
    return position


def _joined(conditions):
    """``(sql, value, ...)`` tuples as one text that continues a condition, and their values."""
    return "".join(f" AND {sql}" for sql, *_ in conditions), [value for _, *values in conditions for value in values]


def _matching(args):
    conditions = [(TARGET, args["target"], args["target"])] if "target" in args else []
    # A word as it is written inside of a stored JSON text.
    return conditions + [("instr(qorqut_casefold(s.preview_json),?)>0", json.dumps(word, ensure_ascii=False)[1:-1].casefold())
                         for word in args.get("query", "").split()]


def _managed(service, context, args):
    """The SQL of what the list leaves out because it waits for the coordinator, or None."""
    management = service.ports.management
    hides = context.principal_kind == "human" and management is not ABSENT and not args.get("include_managed")
    return management.managed_input_sql if hides else None


def list_signoffs(service, context, args, uow, window):
    """``window`` is how many of the newest cards a search reads first; it goes on to the older ones only when it finds nothing."""
    require(not {"cursor", "updated_after"} <= args.keys(), "Browsing and outcome cursors are mutually exclusive")
    cards, execution = Condition(uow, *service._visibility(context, uow)), service.ports.execution.execution_sql("s")
    if managed := _managed(service, context, args):
        cards.also(f"NOT ({managed})")
    if "responded" in args:
        cards.also(f"s.decision_json IS {'NOT NULL' if args['responded'] else 'NULL'}")
    if "category" in args:
        cards.also("s.category=?", args["category"])
    if chosen := args.get("execution_states"):
        cards.also(f"{execution} IN {marks(chosen)}", *chosen)
    counts = dict.fromkeys(STATES, 0)
    executions = [dict(row) for row in cards.select(f"s.state, {execution} execution_state, COUNT(*) n", "GROUP BY 1, 2")]
    for group in executions:
        counts[group["state"]] += group["n"]
    to_read = cards.select("COUNT(*)", f"AND s.state='pending' AND s.superseded_by_id IS NULL AND {ACKNOWLEDGE_SQL}").fetchone()[0]

    filters = {name: args[name] for name in FILTERS if name in args}
    if "states" in filters:
        filters["states"] = sorted(filters["states"])
    if chosen := filters.get("states"):
        cards.also(f"s.state IN {marks(chosen)}", *chosen)
    for name in ("proposer_principal_id", "initiated_by_principal_id", "operation_name"):
        if name in filters:
            cards.also(f"s.{name}=?", filters[name])
    binding = canonical_hash({"principal": context.principal_id, "project": context.project_id, "filters": filters})
    searching, newest = bool(SEARCHES & args.keys()), args.get("order") == "updated_desc"
    require(searching or "search_cursor" not in args, "search_cursor requires a search filter")
    limit = args.get("limit", 10 if searching else 50)
    reached = uow.connection.execute("SELECT value FROM change_sequences WHERE name='signoffs'").fetchone()[0]

    page = []  # what only the asked page is limited by
    if syncing := "updated_after" in args:
        reached, order = _sequence(args["updated_after"], "updated", binding, "outcome"), "s.updated_sequence, s.id"
        cards.also("s.updated_sequence>?", reached)
    elif newest:
        order = "s.updated_sequence DESC, s.id DESC"
        if args.get("cursor"):
            page = [("s.updated_sequence<?", _sequence(args["cursor"], "browse", binding, "browsing"))]
    else:
        order = "CASE WHEN s.state='pending' THEN 0 ELSE 1 END, s.created_at, s.id"
        if args.get("cursor"):
            after = read_cursor(args["cursor"], "browse", binding)
            require(isinstance(after, list) and [type(value) for value in after] == [int, str, str] and after[0] in (0, 1),
                    "Invalid browsing cursor position")
            page = [(f"({order})>(?,?,?)", *after)]

    def read(*bounds):
        more, values = _joined([*bounds, *page])
        return [decode_row(row) for row in cards.select("s.*", f"{more} ORDER BY {order} LIMIT ?", *values, limit + 1)]

    found, oldest = {}, None
    if searching:
        if args.get("search_cursor"):
            cards.also("s.updated_sequence<?", _sequence(args["search_cursor"], "search", binding, "search"))
        if sum(counts.values()) >= window:
            oldest = cards.select("s.updated_sequence", "ORDER BY s.updated_sequence DESC LIMIT 1 OFFSET ?", window - 1).fetchone()
        for condition in _matching(args):
            cards.also(*condition)
        found = {"search_capped": False, "search_cursor": None}
    rows = read(*([("s.updated_sequence>=?", oldest[0])] if oldest else []))
    if oldest and rows:
        found = {"search_capped": True, "search_cursor": make_cursor("search", binding, oldest[0])}
    elif oldest:
        rows = read(("s.updated_sequence<?", oldest[0]))
    has_more, rows, following = len(rows) > limit, rows[:limit], None
    if syncing and rows:
        reached = rows[-1]["updated_sequence"]
    elif has_more and rows:
        last = rows[-1]
        following = make_cursor("browse", binding, last["updated_sequence"] if newest else
                                [int(last["state"] != "pending"), last["created_at"], last["id"]])
    # A later page, or a sync of what changed, does not ask whether something exists.
    if searching and not {"cursor", "search_cursor", "updated_after"} & args.keys():
        found |= _hints(service, context, args, rows, uow, execution)
    sources = service._sources([row["id"] for row in rows], uow)
    return {"review_scope": {"kind": "project", "project_id": context.project_id} if context.project_id else {"kind": "global"},
            "review_project_id": context.project_id,
            "items": [{**service._dto(row, uow, detail=False, ctx=context), "sources": sources.get(row["id"], [])} for row in rows],
            "counts": counts, "execution_counts": executions, "to_read": to_read, "next_cursor": following,
            "updated_cursor": make_cursor("updated", binding, reached), "has_more": has_more, **found}


def list_pending(service, context, proposer, uow):
    """All pending cards of ``proposer`` that the caller may read, in the list's order (oldest first), with only what one line about
    a card says. One query for any number of cards."""
    cards = Condition(uow, *service._visibility(context, uow))
    cards.also("s.state='pending' AND s.proposer_principal_id=?", proposer)
    columns = ("s.id, s.review_project_id, s.category, json_extract(s.preview_json,'$.title') title, "
               f"{service.ports.execution.execution_sql('s')} execution_state, (SELECT json_object('urgent',a.urgent,"
               "'blocking',a.blocking,'notify',a.notify) FROM signoff_attention a WHERE a.signoff_id=s.id) attention")
    found = [dict(row) for row in cards.select(columns, "ORDER BY s.created_at, s.id")]
    for card in found:
        card["attention"] = {name: bool(value) for name, value in json.loads(card["attention"] or "{}").items()}
        # As ``signoffs_list`` says it: nothing can be done with a platform action whose domain is not installed.
        card["actionable"] = card.pop("category") != "platform_action" or service.ports.platform is not ABSENT
    return found


def _texts(value):
    """Every text in a stored preview, without its keys."""
    if isinstance(value, dict):
        value = [*value.values()]
    if isinstance(value, list):
        return [text for item in value for text in _texts(item)]
    return [value] if isinstance(value, str) else []


def _known_by(preview):
    """What a reader knows a card by: its title and how each field that it shows begins."""
    shown = [field.get("after") for change in preview.get("changes") or () for field in change.get("fields") or ()]
    values = [value for after in shown for value in (after if isinstance(after, list) else [after])]
    return "\n".join([preview.get("title") or "", *(value[:200] for value in values if isinstance(value, str))])


def _hints(service, context, args, rows, uow, execution):
    """For a search that found nothing, or a word only inside of other words: ``near_spellings`` of it, and ``left_out``, the matches that
    its scope and its filters hide. Both look at every card that the caller may list, its own scope first."""
    def holds(word, preview):
        return any(stands(word, text) for text in _texts(preview))

    asked = [word for word in re.findall(r"[^\W_]+", args.get("query", "")) if word.isalpha()]
    words = [word for word in asked if not any(holds(word, row["preview_json"]) for row in rows)]
    if rows and not words:
        return {}
    # By filter, the values that it lets through.
    passes = {name: args[name] if name in SETS else [args[name]] for name in (*SETS, *ONE_VALUE_FILTERS) if args.get(name) not in (None, [])}

    def in_global(ctx, uow):
        return service._context(replace(ctx, project_id=None, review_project_id=None), uow)

    reach, reader = ScopeReach(service.app, context, uow, "signoffs_list", in_global), context
    if (context.project_id is not None and context.owner_session_project_id is None and "review_project_id" not in args
            and reach.can_read(None)):
        reader, passes["scope"] = in_global(context, uow), [context.project_id]
    where, values = service._visibility(reader, uow)
    if "operation_name" in passes and not {"query", "target"} & args.keys():
        # Then the operation is what is looked for and no filter on it.
        where, values = f"{where} AND s.operation_name=?", [*values, *passes.pop("operation_name")]
    managed = _managed(service, context, args)
    if managed:
        passes["include_managed"] = [0]
    matching, sought = _joined(_matching(args) if passes else [])
    # By whether another filter than the scope hides a card: the names to compare, and the words that no card holds.
    named, absent, hidden = ([], []), [words, words], {}
    for card in uow.connection.execute(
            "SELECT s.id, s.preview_json, s.review_project_id AS scope, s.state AS states, s.category, s.operation_name, "
            "s.proposer_principal_id, s.initiated_by_principal_id, s.decision_json IS NOT NULL AS responded, "
            f"{execution} AS execution_states, ({managed or 0}) AS include_managed, (1{matching}) AS matches FROM signoffs s WHERE {where} "
            "ORDER BY coalesce(s.review_project_id=?,0) DESC, s.updated_sequence DESC", [*sought, *values, context.project_id]):
        missed = [name for name, allowed in passes.items() if card[name] not in allowed]
        left_out = missed and card["matches"]
        if not words and not left_out:
            continue
        preview, scope = json.loads(card["preview_json"]), card["scope"]
        place = {"id": card["id"], "title": preview.get("title"), "project_id": scope,
                 "project_name": reach.names.get(scope) if scope else "Global"}
        if left_out:
            inside_words = not all(holds(word, preview) for word in asked)
            if not (rows and inside_words):
                group = tuple(card[name] for name in ONE_VALUE_FILTERS if name in passes)
                hidden.setdefault(group, []).append((inside_words, {name: card[name] for name in passes}, place))
        if words:
            folded, side = card["preview_json"].casefold(), missed not in ([], ["scope"])
            named[side].append((place, _known_by(preview)))
            absent[side] = [word for word in absent[side] if word.casefold() not in folded or not holds(word, preview)]
    unheld = absent[False]
    near = unheld and (near_spellings(" ".join(unheld), named[False])
                       or near_spellings(" ".join(word for word in absent[True] if word in unheld), named[True]))
    listed = [_left_out(passes, group) for group in sorted(hidden.values(), key=len, reverse=True)]
    return {**({"near_spellings": near} if near else {}), **({"left_out": listed} if listed else {})}


def _left_out(passes, cards):
    """How to list the hidden ``cards``, which share the value of each one-value filter: ``with`` other arguments and ``without`` some."""
    show = {}
    for name, allowed in passes.items():
        held = {values[name] for _, values, _ in cards}
        if held <= {*allowed}:
            continue
        value = sorted(held) if name in SETS else next(iter(held))
        show[name] = {"scope": "global", "include_managed": True, "responded": bool(value)}.get(name, value)
    change = {name: value for name, value in show.items() if value is not None}
    # No argument asks for a card without an initiator.
    drop = [name for name in show if name not in change]
    return {"why": "hidden by " + " and ".join("project_id" if name == "scope" else name for name in show), "matches": len(cards),
            **({"with": change} if change else {}), **({"without": drop} if drop else {}),
            "in": [place for *_, place in sorted(cards, key=lambda card: card[0])[:PLACES]]}
