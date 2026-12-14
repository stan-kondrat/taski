# Rules for agents editing this workspace

The full format, field by field, is at https://stan-kondrat.github.io/taski/specs/ (JSON Schema:
`specs/taski.schema.json`). In short:

Layout:

- `README.md` at the root — the workspace. Its `## Projects` section lists the top-level projects.
  It is a project too when it has tasks of its own (`tasks/` and `## Tasks`, like any project).
- `<project>/README.md` — a project. Its `## Tasks` section links every task; its `## Projects`
  section lists its sub-projects.
- `<project>/tasks/<task>/README.md` — a task with related files next to it, or
  `<project>/tasks/<task>.md` — a task that is a single file.
- `<project>/AGENTS.md` — optional project-specific instructions.

Frontmatter is a strict subset of YAML: one `key: value` per line between `---` lines, lists
comma-separated, no nesting, no multi-line values, no duplicate keys. Every field is optional.

A task's fields, all in the frontmatter:

| key        | values                                        |
|------------|-----------------------------------------------|
| `title`    | the title; else the first `# Heading`         |
| `status`   | one of the project's statuses (open or closed) |
| `priority` | one of the project's `task-priorities`, or none |
| `effort`   | one of the project's `task-efforts`, or none  |
| `labels`   | task labels, comma-separated                  |
| `milestone`| one of the project's `milestones` (or a parent project's) |
| `epic`     | one of the project's `epics` (or a parent project's) |
| `due`      | `YYYY-MM-DD`                                  |
| `created`, `started`, `finished` | `YYYY-MM-DD` (see below)  |
| `blocked-by` | tasks that must finish first, comma-separated |
| `blocks`   | tasks that wait for this one, comma-separated |
| `related`  | related tasks, comma-separated                |
| `files`    | attached files, comma-separated links         |

Relations and files may instead be a section, one list item each: `## Blocked by`, `## Blocks`,
`## Related`, `## Files`. When a file has both, the frontmatter wins. A section runs until the
next heading.

A project README's settings for its tasks, in the frontmatter:

| key                    | meaning                                                         |
|------------------------|-----------------------------------------------------------------|
| `status`               | the project's own status: `active` (default), `paused`, `archived` |
| `task-statuses-open`   | statuses of unfinished tasks, in board order (default `todo, doing, blocked`). New tasks start in the first; any after it counts as in progress, except one that waits (`blocked`, `waiting`, `on hold`) |
| `task-statuses-closed` | statuses of finished tasks (default `done, cancelled`)          |
| `task-priorities`      | priorities, highest first (default `high, normal, low`)         |
| `task-efforts`         | effort sizes, smallest first, each `name=points`; points are whole numbers from 1 to 10 (default `S=1, M=3, L=5`) |
| `task-labels`          | suggested task labels                                           |
| `milestones`           | milestones in order, each with an optional `(YYYY-MM-DD)` date  |
| `epics`                | epics, no dates                                                 |
| `motivation-importance`| how much the result matters, `1` to `5`                         |
| `motivation-confidence`| how sure you are to reach it, `1` to `5`                        |
| `motivation-reward`    | what finishing the project gives you, one line                  |
| `projects`, `tasks`, `files` | its sub-projects, tasks and attached files, comma-separated links |

```
task-statuses-open: todo, doing, review
task-statuses-closed: done, cancelled
task-priorities: urgent, high, medium, low
task-efforts: XS=1, S=2, M=3, L=5, XL=8
task-labels: bug, idea, research
milestones: MVP (2026-12-01), Beta, 1.0
epics: Auth, Billing
motivation-importance: 4
motivation-confidence: 3
motivation-reward: 20 paying users, about $180 a month
```

Milestones, epics, motivation and the lists may instead be sections:

```
## Milestones

- MVP (2026-12-01): waitlist open, first signups
- Beta

## Epics

- Billing: checkout, invoices and refunds

## Motivation

### Importance

4

### Confidence

3

### Reward

20 paying users, about $180 a month
```

The text after the colon is the milestone's or epic's notes; it counts even when the frontmatter
lists the names.

Effort is a relative size, like story points: progress can be counted in points, not only in
tasks. `task-efforts` may also be plain numbers (`1, 2, 3, 5, 8`), each its own points.

Dates of a task: `created` when it is made, `started` the first time it moves from the first open
status to another open one, `finished` when it moves to a closed status (removed when it is
reopened; kept when it moves between closed statuses). Taski's app and `update_task` fill these in;
when you change `status` with `write_file`, update them the same way. A date you set by hand is kept.

Deleting through Taski's MCP tools moves files to `_trash/` at the workspace root; do not delete files any
other way. Folders starting with `_` are not projects.

Use only the project's statuses in its tasks. A task's `milestone` must be one of the project's
`milestones`; to add a milestone, add it to the project README first. The same goes for `epic` and
`epics`, and for `priority` and `task-priorities`; a task may also have no priority, which ranks
after all of them.

A milestone says when (a delivery checkpoint), an epic says what (a theme or feature); a task has
at most one of each. A sub-project is a normal project folder that its parent's README lists under
`## Projects`, one list item each, linked relative to the README (preferred) or from the workspace
root with a leading `/`:

```
## Projects

- [Home automation](./home-automation/)
- [Mobile app](../side-business-mobile/)
```

Its folder can be anywhere: inside the parent's folder, next to it, or deeper. A folder is not a
sub-project just because it sits inside a project folder; only the list makes it one. Each project
should be listed by one project only; if two list it, it goes under the first of them, by folder.
A project is named by its folder path from the workspace root (`homelab/home-automation`). A
sub-project keeps its own statuses, milestones and epics, and its tasks may also use the milestones
and epics of its parent projects (the project's own lists are checked first, then each parent's).
A project's own tasks are only those in its own `tasks/` folder, never a sub-project's.

Everything else in a file is free Markdown. Checklist items: `- [ ]` open, `- [/]` doing,
`- [x]` done, `- [-]` cancelled (not counted in progress), `- [?]` question.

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
  When you create a project, add it under `## Projects` in the workspace README (or, for a
  sub-project, in its parent's README). Plain web hosting can only find files through these links.
- Use relative links only.
