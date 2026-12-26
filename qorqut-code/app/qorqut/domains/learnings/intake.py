from xml.sax.saxutils import escape, quoteattr

from qorqut_operations.contracts import DomainError, canonical_hash


def snapshot(item):
    """``(text, hash)`` of an accepted learning as the Context filer receives it."""
    project, note = item["project_id"], (item.get("decision") or {}).get("note") or ""
    origin = 'scope="global"' if project is None else f"project-id={quoteattr(project)}"
    text = (f'<learning format="1" tag={quoteattr(item["tag"])}>\n<text>{escape(item["text"])}</text>\n'
            f'<owner-note>{escape(note)}</owner-note>\n<source {origin} learning-id={quoteattr(item["id"])} />\n</learning>\n')
    if len(text) > 80000:
        raise DomainError("validation_error", "Learning snapshot exceeds the filer's 80,000 character limit")
    return text, canonical_hash(text)
