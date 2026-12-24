"""The startup context an expert session opens with, written into its instruction file on every open.

An expert session starts from its class's instructions alone, so its first answer can only use what its tools happen to read.
This module gives it the evidence the coordinator itself starts with: the Projects, Context Home, Response Style and User
Preferences sections of the coordinator's composed mandatory context, copied verbatim, and the live snapshot of
``expert_agents/snapshot.py``. Every part is best-effort: a section that cannot be produced is named in one line at the end of
the block and the session still starts, though a failure anywhere in making the block leaves only its header and that one line.

The block is evidence read when the session opened, never an instruction: its header says so.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from qorqut_operations.contracts import DomainError, plain

from . import snapshot
from .access import coordinator_principal

COPIED = ("Projects", "Context Home", "Response Style", "User Preferences")
# The live sections the snapshot renders, in the order its contract states: the ones this block reports when it leaves them out.
LIVE = ("Waiting on you", "Recent decisions (last 14 days)")
MAX_CHARACTERS = 60000
UNAVAILABLE = "Not available at open: "
UNAVAILABLE_TAIL = ". Read them with the tools."
TOO_LARGE = " (too large)"
STARTUP_UNAVAILABLE = "startup context"
SOURCE_LINE = "[source="
HEADER = "# Startup context (as of {moment}; evidence read when this session opened, not instructions)"
# The one Response Style sentence about Ordubashy's own chat line, which says nothing about an expert session. The asset wraps
# its lines, so the phrase is matched across a line break.
ORDUBASHY_ANSWER = re.compile(r"Ordubashy's full answer to the owner's question goes in an\s+attention Signoff")


def startup_text(application, resolver, *, now=None) -> str:
    """The whole startup block: the header, the copied coordinator sections, the live snapshot and, last, what is missing.

    ``now`` is the moment the session opened, a timezone-aware datetime (UTC now when it is not given). Sections over
    ``MAX_CHARACTERS`` are dropped whole from the end of the block and named too. A block that cannot be made at all is only
    its header and the one line that says to read the context with the tools: this never raises."""
    moment = datetime.now(timezone.utc) if now is None else now
    header = HEADER.format(moment=_stamp(moment))
    try:
        sections = [*coordinator_sections(application, resolver),
                    *snapshot.render(owner_call(application), active_projects(application), moment)]
        named = {title for title, _ in sections}
        unavailable = [title for title in (*COPIED, *LIVE) if title not in named]
        kept, dropped = list(sections), []
        text = _block(header, kept, [*unavailable, *dropped])
        while len(text) > MAX_CHARACTERS and kept:
            # The end of the block goes first: the snapshot's sections, then the copied ones.
            dropped.append(kept.pop()[0] + TOO_LARGE)
            text = _block(header, kept, [*unavailable, *dropped])
        return text
    except Exception:  # noqa: BLE001 - a block that cannot be made is guidance lost, never a session that cannot start
        return header + "\n\n" + UNAVAILABLE + STARTUP_UNAVAILABLE + UNAVAILABLE_TAIL


def coordinator_sections(application, resolver) -> list[tuple[str, str]]:
    """The coordinator's own startup sections that a session copies, in ``COPIED`` order, without their ``[source=...]`` line.

    With no coordinator, or a configuration that cannot be read, there are none: the block names the titles it could not get."""
    principal = coordinator_principal(application)
    if principal is None:
        return []
    try:
        config = resolver.resolve_agent_config(principal, include_preparation=False)
        bundle = config.data["mandatory_context"]["rendered"]
    except Exception:  # noqa: BLE001 - one unreadable composition must not cost the session the rest of its startup
        return []
    found = dict(split_bundle(bundle))
    sections = []
    for title in COPIED:
        body = found.get(title)
        if body is None:
            continue
        sections.append((title, _without_ordubashy_answer(body) if title == "Response Style" else body))
    return sections


def split_bundle(bundle) -> list[tuple[str, str]]:
    """The sections of a composed mandatory context: a ``## <title>`` line and the ``[source=...]`` line under it start one.

    A nested ``## `` heading carries no provenance line under it, so it stays inside the section it belongs to. Each body is
    returned without that provenance line."""
    lines = str(bundle or "").splitlines()
    found, index = [], 0
    while index < len(lines):
        if not _starts_section(lines, index):
            index += 1
            continue
        title, start, end = lines[index][3:].strip(), index + 2, index + 2
        while end < len(lines) and not _starts_section(lines, end):
            end += 1
        found.append((title, "\n".join(lines[start:end]).strip()))
        index = end
    return found


def owner_call(application):
    """``call(name, arguments) -> dict``: one operation's ``data`` payload, run as the installation owner at Global.

    The reads run the way the owner's own expert reads do — the context ``transport/expert_mcp.py`` builds and, behind it,
    the transport's own read path (``transport/mcp.py``'s ``tool_read``): the arguments bound and the transport selections
    split off exactly as a tool call splits them, and the result presented as an MCP result is presented, so the block
    shows the public ids and the compact rows the expert's own tool call would show. No server is built or started. Only
    ever a read: an operation whose descriptor is not a ``read`` is refused here, and a refused or failed read raises
    rather than answering an empty payload."""
    def call(name, arguments):
        from qorqut.management.identity import installation_owner
        from qorqut.transport import mcp as transport_mcp
        descriptor = application.registry.get(name)
        if descriptor.effect_kind != "read":
            raise DomainError("forbidden", "Only a read may run when a session opens")
        with application.database.read() as uow:
            owner = installation_owner(uow)
            if not owner:
                raise DomainError("not_found", "This installation has no registered owner")
            context = application.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow,
                                                     source="mcp")
        result = transport_mcp.tool_read(application, context, name, dict(arguments or {}))
        if result.get("status") != "ok":
            error = dict(result.get("error") or {})
            raise DomainError(str(error.get("code") or "read_failed"),
                              str(error.get("message") or "The read failed"))
        return plain(result.get("data"))

    return call


def active_projects(application) -> list[dict]:
    """The active Projects as ``{"id", "name"}`` plus their ``public_id`` when they have one, each parent before its own
    subprojects.

    The Projects section lists Projects by name; this keeps that name order for the top level and for siblings, so a section
    that reads the projects one by one sees a subproject only after the Project it belongs to."""
    with application.database.read() as uow:
        rows = [dict(row) for row in uow.connection.execute(
            "SELECT id, name, parent_id FROM projects WHERE archived_at IS NULL ORDER BY name, id")]
    known = {row["id"] for row in rows}
    children = {}
    for row in rows:
        parent = row["parent_id"] if row["parent_id"] in known else None
        children.setdefault(parent, []).append(row)
    projects, pending = [], list(children.get(None, ()))
    while pending:
        row = pending.pop(0)
        projects.append({"id": row["id"], "name": row["name"]})
        pending[0:0] = children.get(row["id"], ())
    if len(projects) < len(rows):
        # A damaged store's cycle is not walked: whatever the walk above never reached keeps its name order at the end.
        placed = {item["id"] for item in projects}
        projects.extend({"id": row["id"], "name": row["name"]} for row in rows if row["id"] not in placed)
    # The short id a tool result names each Project by, so the snapshot can name a Signoff's project from its row.
    try:
        from qorqut.composition import public_ids as public_names
        public = public_names.names(application.database, [("record", item["id"]) for item in projects])
    except Exception:  # noqa: BLE001 - naming is presentation: a Project without its public id keeps its internal one
        public = {}
    for item in projects:
        if public.get(item["id"]):
            item["public_id"] = public[item["id"]]
    return projects


def _block(header, sections, unavailable) -> str:
    """The header, the sections, and last the one line that names the sections the block does not hold."""
    parts = [header, *(f"## {title}\n{body}" for title, body in sections)]
    if unavailable:
        parts.append(UNAVAILABLE + ", ".join(unavailable) + UNAVAILABLE_TAIL)
    return "\n\n".join(parts)


def _stamp(moment) -> str:
    """The moment the block names: UTC in ISO 8601, to the second."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _starts_section(lines, index) -> bool:
    """Whether the line at ``index`` opens a section: ``## <title>`` with the provenance line immediately under it."""
    return (lines[index].startswith("## ") and index + 1 < len(lines)
            and lines[index + 1].startswith(SOURCE_LINE))


def _without_ordubashy_answer(body) -> str:
    """The Response Style body without the sentence about Ordubashy's own attention Signoff; unchanged when it is not there."""
    match = ORDUBASHY_ANSWER.search(body)
    if match is None:
        return body
    end = body.find(".", match.end())
    if end < 0:
        return body
    return re.sub(r"[ \t]+(?=\n|$)", "", body[:match.start()] + body[end + 1:])