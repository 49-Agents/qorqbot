import os
import re


def _fit(labels, room):
    """The leading labels within ``room`` characters, two more for each separator, and the room left."""
    shown = []
    for label in labels:
        if len(label) + 2 > room:
            break
        shown.append(label)
        room -= len(label) + 2
    return shown, room


def bootstrap_environment_context(metadata=None, *, instructions, max_chars=2400):
    heading = "## Environment and credentials (names only)\n"
    guidance = instructions.render("environment-guidance")
    fallback = heading + instructions.render("environment-omitted")
    if max_chars < len(heading) + len(guidance) + 180:
        return fallback if len(fallback) <= max_chars else ""
    metadata = metadata if isinstance(metadata, dict) else {}
    lines = [heading.rstrip()]
    room = max_chars - len(heading) - len(guidance) - 180
    truncated = bool(metadata.get("has_more"))
    if metadata.get("status") == "ok":
        labels = []
        for item in metadata.get("items", []):
            name = item.get("name", "")
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", name):
                origin = item.get("origin") if item.get("origin") in {"global", "project"} else "unknown"
                labels.append(f"{name} ({origin}, {'configured' if item.get('configured') else 'empty'})")
        rows, room = _fit(labels, room)
        truncated = truncated or len(rows) < len(labels)
        lines.append("Settings: " + (", ".join(rows)
                                     or ("not listed" if truncated else "none in this authorized scope")))
    else:
        lines.append(instructions.render("environment-unavailable"))
    if truncated:
        lines.append(instructions.render("environment-truncated"))
    names = sorted(key for key in os.environ if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key))
    shown = _fit(names, room)[0]
    lines.append("Startup-process variables: " + (", ".join(shown) or ("not listed" if names else "none"))
                 + (" (truncated)" if len(shown) < len(names) else ""))
    lines.append(guidance)
    rendered = "\n".join(lines)
    return rendered if len(rendered) <= max_chars else fallback
