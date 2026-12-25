# Agent-browser backend

The prepared browser launcher now uses Vercel `agent-browser` 0.38.1 instead of
Playwright CLI. It attaches to the existing configured CDP endpoint; it does not
provision a replacement Chrome profile. The target file keeps its shape; its one
optional entry, `"shared": true`, marks the installation's Shared browser (see
BROWSER-MANAGEMENT.md). Projects have no browsers. The backend's model/chat
features are not exposed: the calling Luna or role agent remains the sole model.

The exact tools/browser lockfile needs Node >=24 and npm >=11, which the package
declares as engines. A runtime built by `tools/browser/build_runtime.py` bundles the
pinned Node 24.21.0/npm 11.19.0 privately (`tools/browser/node/`) and ships the
`run-agent-browser` wrapper; the launcher selects that wrapper and never a host Node
(see BROWSER-CONTROL.md). Older runtime directories without the wrapper are selected
as before. Node 22 is not a supported recipe.
No `agent-browser install` is needed for the existing external Chrome.

The adapter translates the prepared commands to native backend commands. It
removes ambient AGENT_BROWSER/PLAYWRIGHT/AI_GATEWAY settings, supplies an explicit
empty configuration, binds session identity to workspace/target, and disallows
caller-supplied target/lifecycle flags. `detach` maps to backend `close` only in
external CDP mode, which disconnects without closing Chrome. No close-all command
is exposed. Browser control remains a workflow boundary, not an OS sandbox.

`observe` retains budgeted, paginated, immutable evidence using backend snapshots.
`snapshot` supports compact, interactive, selector, depth and delta options. Plain
snapshots may still be large; prefer observe for bounded reads. Ref-based actions
accept eN or @eN. Playwright run-code, old mouse/key subcommands, and request-level
inspection are explicitly unsupported; use ordinary controls or scoped page eval.
Do not load the upstream unrestricted skill as a replacement for the role skill.
The command vocabulary, `read` and the refusals are in BROWSER-CONTROL.md.

Each session has a background helper process of its own. The adapter passes
`--idle-timeout 30m` with every command, so a helper ends after 30 minutes without
one. The backend's default limit does not apply to a Chrome it did not start, so
without the flag helpers would stay until the host restarts. When a helper ends, its
tab, the page and typed text stay, and the next command starts a helper on the same
tab. Refs from before are unknown to it (`Unknown ref`): take a new `snapshot`. The
time is that of unloading an idle tab (`idle_tabs.IDLE_LIMIT`).

For a Shared target the adapter adds `--pin-tab`, so each session keeps to its own
tab. When that tab is gone the backend's `tab_gone` report is kept, but its advice
(which names `agent-browser` commands and offers another open tab) is replaced by
"Open a new tab with tab-new <url> and continue there." When `frame` answers
"Frame not found", the reply adds how to reach a frame's fields: by ref from
`snapshot`, a CSS selector only for a frame of the same site, and an `eval` that
removes `role=presentation` from payment frames (Stripe) so `snapshot` shows them.

Ordubashy commands still require --consumer-id for activity attribution. Native
callers use their own configured browser lease-free, without the queue or action
intents (see BROWSER-COMMAND-RECOVERY.md), and may send up to 10 commands in one
call (`commands`, see BROWSER-HANDLES.md). Durable workers use the canonical
browser-turn queue: acquire
or read compact state, interact through the pinned command adapter, checkpoint
the tab/step/outcome/next action, then release. A queued durable turn persists a
browser wake condition, releases execution capacity and is resumed by the
dispatcher after release; Astra/model polling is not required. Browser commands
persist an action intent before execution and return structured output; failed
or uncertain actions are never silently marked completed and must be reconciled.
Durable workers cannot use shell, arbitrary HTTP, generic search, OS automation,
or the unrestricted upstream skill. Browser command output is evidence, not a
claim that a form submission succeeded; uncertain outcomes must be checkpointed
and reconciled before retrying.

## Validation and release

Focused queue, command/ambient configuration, and disposable-Chrome checks pass;
no live model provider was used. Existing accepted suites were not rerun as a
release gate. The browser-access integration fixtures require the assembled
delegation runtime/package map and are not evidence of live Luna behavior.
Full source checks are not proof of savings or live readiness.

Fresh local preparation and manual startup are the supported path; this source supplies no automatic host
deployment, upgrade or numbered migration for the browser backend (see [Release worker](release/README.md)).
