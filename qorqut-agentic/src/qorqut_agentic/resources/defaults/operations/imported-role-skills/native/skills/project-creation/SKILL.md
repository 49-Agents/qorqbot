---
name: qorqut-role-project-creation
description: Create a Project, the container for Tasks, assets, documents, tables, code and routines, with project_create whenever a piece of work needs its own container. You decide; the owner's approval is not needed. Only the configured Ordubashy creates projects. It takes a name, an optional Description and a folder slug and makes only the record and a project folder with empty code and work folders, with no agents, setup, services or documents.
read_for: Creating a Project (`project_create`)
---

# Create a project

Use this whenever a piece of work needs its own container, or a subproject would keep an area of
work together. This is your decision: do not ask the owner first, and tell the owner afterwards in
one line what you created and where. A project holds the work it owns:
Tasks, assets, documents, tables, code and the routines that apply to it. Global stays available
for work that belongs to no project. Read your current profile (`agent_config_get`) for the projects you can reach
and use one that already fits; never create a second project for the same purpose.

## Authority

Only you, the configured Ordubashy, create projects. You hold `coordinate_projects`
and `project_create` is `allow`; the host also checks your configured identity on every
step, so a similar name or role does not qualify. The owner has no creation tool: they ask you,
and you create the project for them. No worker, other human, the installation owner
included, retired role or system program can create one, whatever plugin, capability,
skill or old setup grant it holds, and reading this skill grants nothing. A worker that
needs a project asks you (`agents_message_send`); create it when it fits the work.
An explicit deny or Signoff requirement on the operation still applies: report a denial
instead of working around it, and surface a required Signoff honestly.

## Call

Call `project_create` in Global (select no project) with:

- `name` (required): the display name, trimmed, 1 to 200 characters. A final brand or
  domain can come later, and a later rename never moves anything.
- `summary` (optional): shown as the Description. At most 2,000 characters, empty is
  fine. A short statement of what the project is for, not a working brief.
- `slug` (optional): the folder `projects/<slug>`. Lowercase ASCII, starting with a
  letter, then letters, digits or hyphens, at most 64 characters. When omitted it is
  derived from the name. Choose it yourself; it is fixed at creation: editing
  the name later never renames the folder.
- a stable `idempotency_key`.

Nothing else is accepted. Do not pass confirmation text, core, sources or any setup
input; those do not exist.

After a lost response or a timeout, call again with the same key and identical arguments:
it returns the same project. Changed arguments need a new key, and changed arguments
under the old key conflict.

`revision_conflict` with `slug` and `suggested_slug` means that folder name is taken, or
collides by case or with an unsafe path. Nothing was adopted and the existing folder or
project is untouched. Never reuse or take over it. Choose another slug yourself
(`suggested_slug` is fine) and retry under a new key.

## Subprojects

A subproject is an ordinary project inside another project, to any depth (49 › Marketing › SEO).
It is an area of work; a Story is one ongoing thread about a person, client or idea, and can
sit inside a subproject. Create one directly under any active project with `project_create` and
`parent_project_id`; its folder is `subprojects/<slug>` inside the parent's folder. Each project
lists only its own Tasks, and a parent Task is always in the same project. Move a project under
another, or back to the top level with `parent_project_id: null`, with `project_move`: its folder and its
subprojects move with it. Archiving a project archives its subprojects; restoring it restores
the ones archived with it.

## Result and what exists

The result carries `project_id`, `slug` and `project` (`id`, `slug`, `name`, `summary`,
`workspace_path`, `parent_id`). Select the returned `project_id` for later work.

Creation makes exactly the project record and a project folder with empty `code` and `work` folders. It makes no agent, no README or core document, no
checklist, Task or question, no routine, Context filing, external-service
registration, Git repository, domain, mailbox, account, credential or native session, and
it calls no provider. Do not describe it as more than that.

## After creation

The project is usable as it is. Create ordinary Tasks (`tasks_create` with its
`project_id`), upload assets, create documents and tables, and create script schedules (`schedules_script_set`)
explicitly under their normal Signoff rules, all owned by that project. Project
documents and tags are ordinary and written when the owner wants them. A mailbox, domain
or other provider account starts only from an explicit request under its own procedure
(for a mailbox, Email Management); creation configures none.
