"""Names-only inventory of this local hook's inherited process environment."""
import os
import re


def bootstrap_environment_context(metadata=None, *, instructions, max_chars=2400):
    """Separate Settings availability from the local hook's inherited variables."""
    heading = "## Environment and credentials (names only)\n"
    guidance = (
        instructions.render("environment-guidance")
    )
    fallback = heading + instructions.render("environment-omitted")
    if max_chars < len(heading) + len(guidance) + 180:
        return fallback if len(fallback) <= max_chars else ""
    metadata = metadata if isinstance(metadata, dict) else {}
    lines = [heading.rstrip()]
    remaining = max_chars - len(heading) - len(guidance) - 180
    truncated = bool(metadata.get("has_more"))
    if metadata.get("status") == "ok":
        rows = []
        for item in metadata.get("items", []):
            name = item.get("name", "")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", name):
                continue
            origin = item.get("origin") if item.get("origin") in {"global", "project"} else "unknown"
            label = f"{name} ({origin}, {'configured' if item.get('configured') else 'empty'})"
            if len(label) + 2 > remaining:
                truncated = True
                break
            rows.append(label)
            remaining -= len(label) + 2
        lines.append("Settings: " + (", ".join(rows) or ("not listed" if truncated else "none in this authorized scope")))
    else:
        lines.append(instructions.render("environment-unavailable"))
    if truncated:
        lines.append(instructions.render("environment-truncated"))
    names = sorted(k for k in os.environ if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", k))
    shown = []
    for name in names:
        if len(name) + 2 > remaining:
            break
        shown.append(name)
        remaining -= len(name) + 2
    lines.append("Startup-process variables: " + (", ".join(shown) or ("not listed" if names else "none"))
                 + (" (truncated)" if len(shown) < len(names) else ""))
    lines.append(guidance)
    rendered = "\n".join(lines)
    return rendered if len(rendered) <= max_chars else fallback
