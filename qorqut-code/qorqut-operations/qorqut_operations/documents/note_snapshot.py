"""A note as text for filing. In a note's body LF separates the blocks, U+2028 breaks a line within one, and a block can start with
its marks between two U+2063, where ``b`` is bold."""

import re
from xml.sax.saxutils import escape, quoteattr

from qorqut_operations.contracts import canonical_hash
from qorqut_operations.errors import require

SOFT_BREAK = "\u2028"
STATUSES = {"todo", "white", "in_progress", "done", "blocked", "cancelled"}
FILED_LIMIT = 80000


def _block(line, statuses):
    if line.strip() == "⸻":
        return "<divider />"
    indent, bullet, marks, text = re.fullmatch("(?:([ \t]*)(-)[ \t]?)?(?:\u2063([^\u2063]*)\u2063 ?)?(.*)", line, re.DOTALL).groups()
    text = ((indent or "") + text).replace(SOFT_BREAK, "\n")
    bold = ' bold="true"' if marks and "b" in marks.split(",") else ""
    if not bullet:
        return f"<text{bold}>{escape(text)}</text>"
    status = statuses.get(text.strip(), "todo")
    return f"<item{bold} status={quoteattr(status if status in STATUSES else 'todo')}>{escape(text)}</item>"


def snapshot(body, metadata):
    date, statuses = metadata.get("date"), metadata.get("statuses", {})
    dated = f" date={quoteattr(date)}" if isinstance(date, str) and date else ""
    blocks = "\n".join(_block(line, statuses) for line in body.split("\n"))
    return f'<note format="1" title={quoteattr(str(metadata.get("title") or "Untitled"))}{dated}>\n{blocks}\n</note>'


def snapshot_hash(body, metadata):
    return canonical_hash(snapshot(body, metadata))


def filing_snapshot(body, metadata):
    require(body.replace(SOFT_BREAK, "").strip(), "Write something before adding this note to Context")
    result = snapshot(body, metadata)
    require(len(result) <= FILED_LIMIT, "This note is too large to file (80,000 characters including formatting)")
    return result
