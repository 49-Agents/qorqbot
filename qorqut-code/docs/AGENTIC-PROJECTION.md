# Managed instruction projection

`qorqut.agentic.view.HostAgenticView` reads an opened layer and verified inventory.
The host resolver composes the canonical role and managed guidance with its own
native profile and authorization. The defaults contain Ordubashy, global worker
and learning applier; role definitions and native implementations are not editable
through agentic authoring. Catalogue selection, discovery and manifest metadata
never grant tools, credentials or plugin authority.

Each role receives the complete `user-preferences/preferences` skill from
`user-preferences/SKILL.md`. Relevant eligible plugin guidance is discoverable.
Per-skill preferences live in `user-preferences/scoped/skills/<key>.md`: role and plugin
keys are `<kind>/<canonical-package-id>/<native-skill-id>`, extension keys are
`extension/<extension-id>/<entry-id>`, and cleanup uses
`core/cleanup-workflow/qorqut-cleanup`. Each UTF-8 rule file is at most 2048 bytes;
at most 320 KB of valid rule files is applied globally in sorted key order. Invalid,
oversized, unknown-skill and over-limit files are skipped and reported by
`preferences_list`, which also lists known skill keys.
An applied rule appears under `Owner preferences` at the end of the skill. The agent is told which skills have rules at startup and which
rules changed on a later prompt, and must open the skill before acting in its area.
The existing bootstrap hooks and revision checks refresh the managed projection
and relevant catalogue at the next normal prompt or resume, without restarting
a session, waking a paused agent or injecting changes mid-turn. Native managed
skills use the existing projection. Discovering a custom plugin does not inject
or read every plugin body; agents locate and read relevant procedural entries. A delayed refresh
remains pending instead of returning stale instructions. A successful save does not establish refresh or delivery, publication or inbox
delivery. A delivery receipt records delivery, not model compliance; timings under particular test conditions are not
an arbitrary-load guarantee.

Managed skill refresh checks revisions and file integrity. Native orientation
drift (`native_guidance_changed`), foreign edits or incompatible projection drift
may require explicit preparation. See [host integration](AGENTIC-HOST-INTEGRATION.md)
for management and the separate authored/runtime roots. The API write boundary is
not an OS sandbox. Email guidance is under
`plugins/imported-email-management/guidance/email/`, with no second active seed.
