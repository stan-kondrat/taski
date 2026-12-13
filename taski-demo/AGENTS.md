# Rules for agents editing this workspace

Layout:

- `<project>/README.md` — project overview. Frontmatter `type: project`. Its `## Tasks`
  section links every task.
- `<project>/tasks/<task>/README.md` — a task with related files next to it, or
  `<project>/tasks/<task>.md` — a task that is a single file.
- `<project>/AGENTS.md` — optional project-specific instructions.

Frontmatter is a strict subset of YAML: one `key: value` per line between `---` lines,
no nesting, no multi-line values, no duplicate keys.

| key        | values                                        |
|------------|-----------------------------------------------|
| `type`     | `workspace`, `project`, `task`                |
| `status`   | task: `todo` `doing` `blocked` `done` `cancelled`; project: `active` `paused` `archived` |
| `priority` | task: one of the project's `priorities`, or none |
| `due`      | `YYYY-MM-DD`                                  |
| `created`  | `YYYY-MM-DD`                                  |
| `started`  | task: `YYYY-MM-DD` work started (see below)   |
| `finished` | task: `YYYY-MM-DD` it was closed (see below)  |
| `effort`   | task: one of the project's `efforts`, or none |
| `tags`     | task labels, comma-separated                  |
| `milestone`| task: one of the project's `milestones`       |
| `epic`     | task: one of the project's `epics`             |
| `blocked-by` | task: tasks that must finish first, comma-separated |
| `blocks`   | task: tasks that wait for this one, comma-separated |
| `related`  | task: tasks that are related, comma-separated |

A project README may set its own task statuses, labels, priorities, milestones and epics, and name a parent project:

| key               | meaning                                                         |
|-------------------|-----------------------------------------------------------------|
| `statuses`        | the project's task statuses, in board order                     |
| `active-statuses` | statuses that mean "in progress" (default `doing`)              |
| `closed-statuses` | statuses that mean finished (default `done`, `cancelled`, else the last one) |
| `labels`          | suggested task labels, comma-separated                          |
| `priorities`      | the project's priorities, highest first (default `high, normal, low`) |
| `milestones`      | the project's milestones in order, each with an optional `(YYYY-MM-DD)` date |
| `epics`           | the project's epics, comma-separated, no dates                  |
| `parent`          | folder path of the project this one is a sub-project of (optional: a parent's `## Sub-projects` list says the same) |
| `efforts`         | the project's effort sizes, smallest first, each `name=points` (default `S=1, M=3, L=5`) |
| `value`           | how much the result matters, `1` to `5`                         |
| `confidence`      | how sure you are to reach it, `1` to `5`                        |
| `reward`          | what finishing the project gives you, one line                  |

```
statuses: backlog, todo, doing, review, done, cancelled
active-statuses: doing, review
labels: bug, idea, research
priorities: urgent, high, medium, low
milestones: MVP (2026-12-01), Beta, 1.0
epics: Auth, Billing
efforts: XS=1, S=2, M=3, L=5, XL=8
value: 4
confidence: 3
reward: 20 paying users, about $180 a month
```

Effort is a relative size, like story points: progress can be counted in points, not only in
tasks. `efforts` may also be plain numbers (`1, 2, 3, 5, 8`), each its own points.

Dates of a task: `created` when it is made, `started` the first time it moves to an active status,
`finished` when it moves to a closed status (removed when it is reopened; kept when it moves
between closed statuses). Taski's app and `update_task` fill these in; when you change `status`
with `write_file`, update them the same way. A date you set by hand is kept.

A milestone's reward (what reaching it gives) goes in the project README's `## Milestones`
section, one list item per milestone: `- MVP: waitlist open, first signups`.

The project README's `## Goal log` records how the goal moved, oldest first, one dated line per change:
`- 2026-12-05 confidence: 3 → 2 — why`, `- 2026-12-20 MVP due: 2026-12-14 → 2027-01-16 — why`, or a
check-in `- 2026-12-05 check-in — note`. Prefer the MCP tools `set_goal` and `plan_milestone`, which
change the field and write the line together; when you change `value`, `confidence`, `reward` or a
milestone date with `write_file`, add the line yourself. Never rewrite or remove old lines.

Without `statuses` a project uses `todo doing blocked done cancelled`. Use only the
project's statuses in its tasks. New tasks start in the first status that is neither
active nor closed. A task's `milestone` must be one of the project's `milestones`; to
add a milestone, add it to the project README first. The same goes for `epic` and `epics`, and
for `priority` and `priorities`; a task may also have no priority, which ranks after all of them.

A milestone says when (a delivery checkpoint), an epic says what (a theme or feature); a task has
at most one of each. A sub-project is a normal project folder that its parent's README lists under
`## Sub-projects` (or `## Projects`), one list item each, linked relative to the README (preferred)
or from the workspace root with a leading `/`:

```
## Sub-projects

- [Home automation](./home-automation/)
- [Mobile app](../side-business-mobile/)
```

Its folder can be anywhere: inside the parent's folder, next to it, or deeper. A folder is not a
sub-project just because it sits inside a project folder; only the list makes it one. A project
is named by its folder path from the workspace root (`homelab/home-automation`). A README may
also say `parent: <folder path>`, which wins over the list. A sub-project keeps its own statuses,
milestones and epics, and its tasks may also use the milestones and epics of its parent projects
(the project's own lists are checked first, then each parent's). A project's own tasks are only
those in its own `tasks/` folder, never a sub-project's.

The first `# Heading` is the title. Everything else is free Markdown. Checklists use
`- [ ]` and `- [x]`.

Task relations (`blocked-by`, `blocks`, `related`) name tasks by their file or folder name
(`fix-login` for `tasks/fix-login.md` or `tasks/fix-login/README.md`), or `project/name` for
a task in another project, with the project's folder path (`homelab/k3s-cluster`,
`homelab/home-automation/zigbee-bridge`). Write a relation on one task only: Taski shows it on both, so
`A: blocks: B` and `B: blocked-by: A` mean the same. A task is blocked while any task that
blocks it is not in a closed status. Do not add a task as its own blocker or create cycles.

Attached documents: a task's or project's `## Files` section links related files with
relative paths, or full URLs for outside documents. Put a folder task's files in its
folder; for a single-file task use `<project>/files/<task>/`. Project documents can live
anywhere in the project folder outside `tasks/`. Add a link for every file you add.

When editing:

- Change only the lines you need. Keep unknown frontmatter keys, notes and checklists.
- When you create a task, add a link to it under `## Tasks` in the project README.
  When you create a project, add it under `## Projects` in the workspace README.
  Plain web hosting can only find files through these links.
- Use relative links only.
