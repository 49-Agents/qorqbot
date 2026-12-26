_STANDING = (
    "Core Working Rules", "Shared Field Rules", "Universal Foundation", "Working Rules", "Response Style",
    "User Preferences", "Scope Operating Brief", "Role Brief", "Agentic Toolkit", "Agent inbox", "Work Orientation",
    "Engineering workspace and authority")
SECTION_ORDER = (*_STANDING, "Identity And Assignment", "Ecosystem Orientation", "Projects", "Selected Project",
                 "Context Home")
INSTRUCTION_SECTIONS = frozenset(_STANDING)
LEADING_ORIENTATION = ("software-ownership", "startup")
_GUIDANCE = {  # a text, and the operations that must all be available for it
    "operation-batches": {"operations_batch"},
    "task-overview": {"tasks_overview"},
    "files-link-guidance": {"files_link"},
    "team-queue": {"agents_list", "tasks_list"},
    "backlog": {"tasks_list", "tasks_update"},
    "private-owner-replies": {"owner_conversation_get", "owner_conversation_send"},
    "task-assignment": {"tasks_assign"},
    "task-relations": {"tasks_create", "tasks_update"},
    "signoff-evidence": {"signoffs_get", "signoffs_list"},
    "learning-review": {"learnings_review_get", "learnings_review_list"},
    "context-reads": {"context_expand", "context_find", "context_home", "context_object"},
}


def orientation_tail(available_operations, *, session=False):
    briefing = ("project-briefing",) if "project_briefing" in available_operations else ()
    if session:  # It asks only its manager, so one text stands for owner replies, owner Tasks and completion labels.
        return ("owner-decisions", "trusted-handoffs", *briefing, "session-report")
    return ("completion-report", "thread-replies", "owner-decisions", "trusted-handoffs", *briefing, "capability-handoffs")


def capability_guidance(available_operations):
    return tuple(text for text, needed in _GUIDANCE.items() if needed <= available_operations)


def assemble_sections(header, sections):
    """``sections`` are ``(title, body)`` pairs; ``header`` opens the part after the standing instructions."""
    bodies = dict(sections)
    if len(bodies) != len(sections) or not bodies.keys() <= set(SECTION_ORDER):
        raise ValueError("Unknown or duplicate mandatory instruction section")
    standing, context = ("\n\n".join(bodies[title] for title in SECTION_ORDER
                                     if title in bodies and (title in INSTRUCTION_SECTIONS) is wanted)
                         for wanted in (True, False))
    return "\n\n".join(filter(None, (standing, header + context)))


def split_sections(header, sections):
    parts = {True: [], False: []}
    for title, body in sections:
        parts[title in INSTRUCTION_SECTIONS].append((title, body))
    return assemble_sections("", parts[True]), assemble_sections(header, parts[False])
