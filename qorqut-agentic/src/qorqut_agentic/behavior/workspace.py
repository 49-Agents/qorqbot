"""Prepared workspace instruction composition; host supplies authorized facts."""


def documents(instructions, *, display_name, agent_id, software_boundary, extension_orientations,
              ordubashy, code_roots, delegate_operations, inbox_available,
              guidance="", rules="", context="", skills="", work_loop="", session=False):
    """The two files a client loads from the agent's folder.

    ``AGENTS.md`` is the one start file for both clients. It holds, in this order: the workspace text (identity, orientation,
    delegation, software boundary, code roots and the connection ``guidance``), the managed ``rules``, the startup
    ``context``, the always-loaded ``skills`` and, last, the ``work_loop``. ``CLAUDE.md`` is Claude Code's own opening
    paragraph and the inbox guidance, and imports it. A ``session`` gets its own opening paragraphs: it has no work loop and
    no inbox guidance."""
    inbox_guidance = instructions.render('workspace-inbox') if inbox_available else ""
    orientation = instructions.render('workspace-identity', DISPLAY_NAME=display_name, AGENT_ID=agent_id)
    # Full work orientation already includes this policy. Preserve it for minimal preparations.
    policy = "" if software_boundary.strip() in rules else software_boundary + "\n"
    for text in extension_orientations:
        policy += text
    if ordubashy:
        policy += instructions.render('workspace-global-coordination')
    if code_roots:
        orientation += (instructions.render('workspace-code-roots') + "".join(f"- `{path}`\n" for path in code_roots))
    delegation = ""
    if ordubashy:
        delegation = ("\n## Operational delegation\n\n"
                      + instructions.render('workspace-team-delegation')
                      + instructions.render('workspace-team-unavailable')
                      + instructions.render('workspace-team-browser')
                      + instructions.render('workspace-delegation-summary'))
        if delegate_operations:
            delegation += instructions.render('workspace-native-subagents')
    workspace = instructions.render('workspace-agents-session' if session else 'workspace-agents') + delegation + '\n' + policy + '\n' + orientation + guidance
    return {
        'CLAUDE.md': (instructions.render('workspace-claude-session' if session else 'workspace-claude') + inbox_guidance).encode(),
        'AGENTS.md': "\n\n".join(filter(None, (workspace, rules, context, skills, work_loop))).encode(),
    }
