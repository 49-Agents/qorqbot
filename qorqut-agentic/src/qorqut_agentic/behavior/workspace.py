def documents(instructions, *, display_name, agent_id, software_boundary, extension_orientations,
              ordubashy, code_roots, delegate_operations, inbox_available,
              guidance="", rules="", context="", skills="", work_loop="", session=False, paths_listed=False):
    """The bytes of both start files; ``CLAUDE.md`` imports ``AGENTS.md``. ``paths_listed``: the client shows ``code_roots``
    itself, as its additional working directories, so they are not printed here."""
    def texts(*keys):
        return "".join(instructions.render("workspace-" + key) for key in keys)

    kind = "-session" if session else ""
    workspace = texts("agents" + kind)
    if ordubashy:
        workspace += "\n## Operational delegation\n\n" + texts(
            "team-delegation", "team-unavailable", "team-browser", "delegation-summary",
            *(["native-subagents"] if delegate_operations else []))
    workspace += "\n"
    if software_boundary.strip() not in rules:
        workspace += software_boundary + "\n"
    workspace += "".join(extension_orientations)
    if ordubashy:
        workspace += texts("global-coordination")
    workspace += "\n" + instructions.render("workspace-identity", DISPLAY_NAME=display_name, AGENT_ID=agent_id)
    if code_roots:
        try:
            listed = texts("code-roots-listed") if paths_listed else ""
        except KeyError:  # A runtime-instructions snapshot from before this message existed keeps the list.
            listed = ""
        workspace += listed or texts("code-roots") + "".join(f"- `{path}`\n" for path in code_roots)
    return {
        "CLAUDE.md": texts("claude" + kind, *(["inbox"] if inbox_available else [])).encode(),
        "AGENTS.md": "\n\n".join(filter(None, (workspace + guidance, rules, context, skills, work_loop))).encode(),
    }
