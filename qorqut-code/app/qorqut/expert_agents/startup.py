from __future__ import annotations

from datetime import datetime, timezone
import re

from qorqut_operations.contracts import DomainError, plain

from . import snapshot
from .access import coordinator_principal
from .common import attempt

COPIED = ("Projects", "Context Home", "Response Style")
LIVE = ("Waiting on you", "Decisions that hold now")
MAX_CHARACTERS = 60000
# The one Response Style sentence about Ordubashy's own chat line; the asset wraps its lines.
ORDUBASHY_ANSWER = re.compile(r"Ordubashy's full answer to the owner's question goes in an\s+attention Signoff[^.]*\.")


def startup_text(application, resolver, *, now=None) -> str:
    """Never raises: sections that cannot be read, or that ``MAX_CHARACTERS`` leaves out from the end, are named."""
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    header = f"# Startup context (as of {stamp}; evidence read when this session opened, not instructions)"

    def block(sections, unavailable):
        parts = [header, *(f"## {title}\n{body}" for title, body in sections)]
        if unavailable:
            parts.append(f"Not available at open: {', '.join(unavailable)}. Read them with the tools.")
        return "\n\n".join(parts)

    try:
        sections = [*coordinator_sections(application, resolver),
                    *snapshot.render(owner_call(application), active_projects(application))]
        titles = [title for title, _ in sections]
        absent = [title for title in COPIED + LIVE if title not in titles]
        text = block(sections, absent)
        while len(text) > MAX_CHARACTERS and sections:
            absent.append(sections.pop()[0] + " (too large)")
            text = block(sections, absent)
        return text
    except Exception:  # noqa: BLE001 - a block that cannot be made never stops a session from starting
        return block((), ["startup context"])


def coordinator_sections(application, resolver) -> list[tuple[str, str]]:
    """The coordinator's own startup sections that a session copies; none without a readable coordinator."""
    principal = coordinator_principal(application)
    if principal is None:
        return []
    found = dict(split_bundle(attempt("", lambda: resolver.resolve_agent_config(
        principal, include_preparation=False).data["mandatory_context"]["rendered"])))
    if "Response Style" in found:
        found["Response Style"] = _without_ordubashy_answer(found["Response Style"])
    return [(title, found[title]) for title in COPIED if title in found]


def split_bundle(bundle) -> list[tuple[str, str]]:
    """Only a ``## `` line with a ``[source=`` line right under it opens a section; a nested heading does not."""
    lines = str(bundle or "").splitlines()
    starts = [index for index, (line, below) in enumerate(zip(lines, lines[1:]))
              if line.startswith("## ") and below.startswith("[source=")]
    return [(lines[start][3:].strip(), "\n".join(lines[start + 2:end]).strip())
            for start, end in zip(starts, [*starts[1:], len(lines)])]


def _without_ordubashy_answer(body):
    found = ORDUBASHY_ANSWER.search(body)
    return re.sub(r"[ \t]+(?=\n|$)", "", body[:found.start()] + body[found.end():]) if found else body


def owner_call(application):
    """``call(name, arguments)`` answers one read's ``data`` as the owner's own expert's tool call would, or raises."""
    def call(name, arguments):
        from qorqut.management.identity import installation_owner
        from qorqut.transport import mcp
        if application.registry.get(name).effect_kind != "read":
            raise DomainError("forbidden", "Only a read may run when a session opens")
        with application.database.read() as uow:
            owner = installation_owner(uow)
            if not owner:
                raise DomainError("not_found", "This installation has no registered owner")
            context = application.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow,
                                                     source="mcp")
        result = mcp.tool_read(application, context, name, dict(arguments or {}))
        if result.get("status") != "ok":
            error = result.get("error") or {}
            raise DomainError(str(error.get("code") or "read_failed"), str(error.get("message") or "The read failed"))
        return plain(result.get("data"))

    return call


def active_projects(application) -> list[dict]:
    """``{id, name, public_id?}`` of the projects not archived, by name, each before its own subprojects."""
    with application.database.read() as uow:
        rows = [dict(row) for row in uow.connection.execute(
            "SELECT id, name, parent_id FROM projects WHERE archived_at IS NULL ORDER BY name, id")]
    known, children = {row["id"] for row in rows}, {}
    for row in rows:
        children.setdefault(row["parent_id"] if row["parent_id"] in known else None, []).append(row)
    ordered, waiting = {}, children.get(None, [])[::-1]
    while waiting:
        row = waiting.pop()
        ordered[row["id"]] = row["name"]
        waiting += children.get(row["id"], [])[::-1]
    for row in rows:    # the rows of a damaged store's parent cycle, which the walk never reaches
        ordered.setdefault(row["id"], row["name"])

    def names():
        from qorqut.composition import public_ids
        return public_ids.names(application.database, [("record", identity) for identity in ordered])
    public = attempt({}, names)
    return [{"id": identity, "name": name, **({"public_id": public[identity]} if public.get(identity) else {})}
            for identity, name in ordered.items()]
