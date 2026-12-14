# Taski

A private, serverless task manager in a single static HTML page. Every project
and task is a plain Markdown file. No backend, no database, no account, no
dependencies. You, the browser UI and AI agents all edit the same files.

- **Static HTML** — `taski.html` plus plain JavaScript files. Host it on GitHub Pages,
  any static web server, or just open the downloaded file in your browser.
- **Readable** — nothing is minified. The downloadable single file is the same commented
  source, pasted in unchanged.
- **Serverless** — there is no Taski backend. Your browser talks directly to where your
  files live: your disk or your own Google Drive.
- **Privacy first** — no analytics, tracking or cookies, and no third-party scripts
  (Google's sign-in and Picker scripts load only if you choose Drive).
- **Offline** — with a local folder or `server.py`, nothing leaves your computer.

Try it:

- **Landing:** https://stan-kondrat.github.io/taski/
- **App (Google Drive or a local folder):** https://stan-kondrat.github.io/taski/app/
- **Demo (this repo's [`taski-demo/`](./taski-demo/) folder, read-only):** https://stan-kondrat.github.io/taski/demo/
- **Download:** https://stan-kondrat.github.io/taski/releases/

## How to use

1. **Public page** — open https://stan-kondrat.github.io/taski/app/. Nothing to install.
2. **Download and open** — get [`taski.html`](https://stan-kondrat.github.io/taski/releases/)
   (one file) or `taski.zip` (the source folder) and open the HTML file in your browser.
   It runs straight from disk.
3. **Python static server** — in the repo or unzipped folder:
   ```bash
   python3 -m http.server 8000
   ```
   then open http://localhost:8000/taski.html. It shows the `taski-demo/` folder next to it, read-only.
4. **Private server** — Taski's own server stores files on that machine and edits them from
   any browser:
   ```bash
   python3 server.py --root ~/Documents/taski
   ```
   then open http://127.0.0.1:8000/taski.html. Without `--root` it serves the sample workspace.

Where your files can live, for each way:

| Way to run | Folder on your computer | Google Drive | Files on the server | Web folder (read-only) | Offline | Setup |
|---|---|---|---|---|---|---|
| 1 · Public page | ✓ ᵃ | ✓ | – | ✓ ᵇ | – | none |
| 2 · Downloaded HTML, opened from disk | ✓ ᵃ | – ᶜ | – | ✓ ᵇ | ✓ | download |
| 3 · `python3 -m http.server` | ✓ ᵃ | ✓ ᵈ | read-only | ✓ ᵇ | ✓ | one command |
| 4 · `python3 server.py` | ✓ ᵃ | ✓ ᵈ | ✓ read & write | ✓ ᵇ | ✓ ᵉ | one command |

- ᵃ Read and write in Chrome, Edge, Arc, Brave and other Chromium browsers, on `https://`,
  `localhost` or a file opened from disk. Safari and Firefox can open a folder **read-only**
  (Taski reads a copy of the files you pick); to edit there, use way 4.
- ᵇ An `http(s)://` address whose server allows cross-origin reads (GitHub Pages does).
  Browsers never let a page opened from disk read other files on disk by address, so for
  local files use a local folder (ᵃ) or way 4.
- ᶜ Google signs in only on a web address, so a downloaded file links to the public page for Drive.
- ᵈ Needs your own OAuth client ID with this address as an allowed origin (see [Google Drive setup](#google-drive-setup)).
- ᵉ On your own computer. On a remote server, you only need a connection to that server.

**Private server safety:** `server.py` has no login. It listens only on `127.0.0.1`; reach a
remote one through an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 your-server`) or put it behind
a reverse proxy with HTTPS and a password.

### MCP for AI agents

`server.py` also speaks the [Model Context Protocol](https://modelcontextprotocol.io), so an
agent can read and edit the same workspace. The agent gets the same limits as the browser
(Markdown and text files only, nothing outside the root, atomic writes).

Projects and tasks are named by path, like the files: a project by its folder path (`homelab`,
`homelab/home-automation`; the workspace root is the empty path), a task by its project's path and its
file or folder name (`homelab/k3s-cluster`). Fields use the names of the [spec](https://stan-kondrat.github.io/taski/specs/).

| Tool | What it does |
|------|--------------|
| `read_project` | A project as the spec describes it: title, status, task setup (`task_statuses_open`, `task_statuses_closed`, `task_priorities`, `task_efforts` with points, `task_labels`), milestones and epics with notes and progress (in tasks and points; its parents' too, with `inherited_from`), motivation, files, notes, its sub-projects as a tree and its tasks, each with its dates. Without a path: the workspace root, with every project. `include` keeps only the parts asked for (`setup`, `milestones`, `epics`, `motivation`, `files`, `notes`, `projects`, `tasks`, `review`). `review: true` adds the [motivation engine](#goals-and-momentum)'s review: health, pace, each milestone's forecast (and for a late one the fix: the date the pace makes or the tasks to move out), the motivation factors and the lever, insights, and the suggested next tasks with reasons; at the root, a line per project (health, motivation and its factors, on-track, traction, the next milestone's forecast), the week's totals and the suggested tasks across projects. |
| `find_tasks` | Tasks across projects (one project and its sub-projects, or all) by kind, status, label, priority, milestone, epic, due before or after, created or finished since, and blocked; sorted by board, due date or finish date, with a limit. |
| `read_task` | A task: its fields, relations from both tasks' files (`blocked` while a blocker is unfinished), files, the checklist with each item's index and state, its notes and revision. |
| `create_project` | A project folder with its README, listed under `## Projects` of the nearest project above it (or the root). |
| `update_project` | Change a project's fields, each where the file keeps it. `milestones_set`/`milestones_remove` and `epics_set`/`epics_remove` change single items and keep the rest; `milestones` and `epics` replace the list, with a warning when tasks still use a dropped name. `projects` sets its sub-projects and takes them off the lists of the projects that listed them before. |
| `delete_project` | Move a project folder to `_trash/` and take it off the lists; refused while it has sub-projects. |
| `create_task` | A new task file, linked under `## Tasks` in the project README. |
| `update_task` | Change a task's fields, touching only those lines; `labels_add`/`labels_remove` change single labels, `notes` or `notes_append` its free text (the frontmatter, title and field sections stay), `checklist_set` and `checklist_add` set an item's state or add items. Relations must name existing tasks and cannot make a task block itself. |
| `delete_task` | Move a task file or folder to `_trash/` and take out its link, and say which tasks still name it. |
| `list_files` | Files and folders of a folder, or the whole tree with `recursive`. Each file has `size`, `updated_at` (UTC), `revision` and, with `hash`, `sha256`; `since` lists only files updated at or after a time. See [Catching up](#catching-up). |
| `read_file`, `write_file`, `make_folder`, `move_file`, `delete_file` | Plain file access for everything else. |

Deletes are soft: what an agent deletes goes to `_trash/<time>/<its old path>` at the workspace root, where you can
move it back. Taski never lists `_trash` as a project.

`create_task` and `update_task` check values against the project: a status must be one of its
statuses, a priority one of its `task_priorities`, a milestone one of its `milestones`, an epic one of its `epics`, an effort one of its `task_efforts`, a date a real `YYYY-MM-DD`. A status change also sets `started` (the first time the task
becomes active) and `finished` (when it is closed; removed when reopened), unless the call gives them. A refusal says
what is allowed, so the agent can correct itself. `write_file`, `update_task` and `update_project` refuse to
overwrite a file that changed since the agent read it (the `revision` from `read_file`, `read_task` or
`read_project`). Every create, update and delete takes `dry_run: true` to check a change and
show it without writing: `diffs` holds a unified diff for each file it would write, with the file's current
revision. An error comes as text and as `{"error": {"code", "message", "allowed"}}`: the code is `invalid`,
`unknown_value` (with the values that would be accepted in `allowed`), `not_found`, `conflict`,
`stale_revision`, `forbidden` or `too_large`. The `today` argument of a review computes as of another day. Every tool carries MCP annotations (read-only, destructive, idempotent) so
clients can skip approval prompts for the read-only ones, and results come as text and as
structured content.

Tools come in layers, so each agent can get only what its job needs: `read` (`read_project`, `find_tasks`, `read_task`), `write`
(the creates, updates and deletes) and `files`. Start the server with `--tools read` or connect to `/mcp?tools=read,files`;
without either, all layers are offered.

```bash
# stdio: the agent starts the server itself
claude mcp add taski -- python3 /path/to/server.py --mcp --root ~/Documents/taski

# HTTP: the running server also answers at http://127.0.0.1:8000/mcp
claude mcp add --transport http taski http://127.0.0.1:8000/mcp
```

Limit an agent to some projects (their folder paths, such as `website` or `homelab/home-automation`) with `--project`, repeated as needed:

```bash
python3 server.py --mcp --root ~/Documents/taski --project website --project app
```

`--root` can also be any project's folder: `--root ~/Documents/taski/homelab` makes Homelab the root, with its
own tasks (named by their name alone, `k3s-cluster`) and its sub-projects (`home-automation`). Nothing above or
beside it is reachable, so milestones and epics of its parents and relations to their tasks are left out. To keep
those, use `--root ~/Documents/taski --project homelab` instead.

With HTTP, `--project` limits `/mcp` and the browser app served by the same process, and
`/mcp/website` narrows one connection to a single project and its sub-projects (a nested one:
`/mcp/homelab/home-automation`), so one server can give each agent its own project. A project
limited this way reaches only its own folder and its sub-projects' folders: a sub-project cannot read its
parent's other files. Root files such as `AGENTS.md` stay readable (but read-only). To use the whole
workspace in the browser while an agent is limited, run a second server without `--project`
on another port. This keeps an agent out of other
projects; it is not a security boundary against anything else that can read your disk or
reach the server's port.

#### Events

When `create_task` or `update_task` changes a task, the server sends a `task.created` or
`task.updated` event (the task, plus `changed` for updates). You can receive events in two ways:

- **Event stream (server-sent events).** `GET /mcp` (or `/mcp/PROJECT`) with
  `Accept: text/event-stream` keeps the connection open and sends each event as a JSON-RPC
  notification `notifications/events/event`. Filter in the query with `event`, `project`,
  `status`, `priority` or `tag`. Every message has an `id`: reconnect with `Last-Event-ID`
  to get the recent events (up to 100) you missed.

  ```bash
  curl -N -H 'Accept: text/event-stream' 'http://127.0.0.1:8000/mcp?event=task.created&project=website'
  ```

- **Webhooks.** `events/subscribe` with a `webhook` (`url` and a `whsec_` secret) checks the
  URL with a challenge, then POSTs each event to it, signed with
  [Standard Webhooks](https://www.standardwebhooks.com) headers and retried with backoff.
  Webhook URLs must be public https unless the server runs with `--allow-private-webhooks`.

Streams and subscriptions live in memory and end when the server stops. A task changed by
`create_task`/`update_task`, saved from the browser app, or written with `write_file` sends an
event (events from plain saves carry `via`: `http-api` or `write_file`, and `changed` lists what
differs: task fields, `title`, `content`, `frontmatter`). Edits made directly on disk are not seen; [`list_files`](#catching-up) finds them.
The stdio transport has no event stream.

#### Catching up

Events only reach a client while it is connected, and edits made on disk send none. A client that
starts later (a cold start) or was away asks `list_files` what is there now:

```json
{"name": "list_files", "arguments": {"recursive": true, "hash": true}}
```

The reply lists every file the connection may see with `size`, `updated_at`, `revision` and
`sha256` (`null` for files over 5 MB), and also:

| Field | Meaning |
|---|---|
| `next_since` | Pass as `since` next time. It is two seconds before the listing, for coarse file timestamps, so expect some files you already know. |
| `event_seq` | The latest event number when the listing started. Events above it may be missing from the listing; older ones are in it. Open the event stream before listing and apply the events above `event_seq` afterwards. |
| `instance` | Changes when the server restarts (event numbers and the replay buffer belong to one process). |
| `workspace` | The same for the same root folder, so a client can tell it is looking at a different workspace. |
| `scope` | The projects this connection is limited to, or `null` for all: files outside it are hidden, not deleted. |
| `truncated` | `true` when the listing stopped at 20,000 entries; narrow `path`. |

Compare the hashes with an earlier listing to find added, changed, deleted and moved files: a
moved file keeps its hash, a `touch` changes `updated_at` but not `sha256`. `since` is cheaper but
lists only files updated since then, so it cannot show deletions. Hashes are cached while a file's
stat is unchanged, so repeated full listings read only files that changed.

## Goals and momentum

Taski reads the task history in your files (the `created`, `started` and `finished` dates it fills in when a
status changes) and shows, without any AI or server:

- **Next up**: the tasks to do next, across projects on the start page and on each project's Overview (its
  start page, with the README's description), each with why
  ("high priority · moves MVP (1 of 3) · due in 2 days"). Goal first: priority, milestones, due dates and
  blockers decide; a small win is lifted only when a project has stalled. The **Suggested** sort uses the same order.
- **Health** of each project (moving, slowing, stagnating, overdue milestone, possibly abandoned), a bar per
  week of finished tasks, and up to three **insights**, each with one thing to try.
- **Milestones as quests**: what is left in tasks and in effort points, its notes (the
  `## Milestones` list in the project README), and a burn-up chart of points done against the line needed
  to make its date, with where the current pace lands. A late milestone comes with its fix: the date the pace
  makes, or the tasks to move out (lowest priority first).
- **Motivation**: after Temporal Motivation Theory, M = (E × V) / (1 + Γ × D): expectancy (confidence, checked
  against the pace, which the panel also shows as its own 1 to 5 next to yours), value (the importance, and a written reward), delay (days until the next milestone lands) and Γ, which grows when
  many tasks are in progress. The weakest factor is the **lever**, with what pulling it means. Also **traction**
  (points this 14 days against the 14 before) and the streak of weeks with work done.

Set a project's **importance**, **confidence** and **reward** under Settings › Motivation, and give tasks an **effort**
(like story points; each project picks its sizes). Everything is optional: with none of it, Taski still
works from the dates alone. The rules and weights are in `taski_src/motivation.js`. The task score is goal first:
priority, due date, the next milestone (its pull grows from 10 to 30 as it nears the finish), tasks it unblocks and
small nudges, multiplied by 0.7 + 0.1 × the project's importance.

AI agents get the same results from the MCP tool `read_project` with `review: true`, and make changes with
`update_project` and `update_task`. An agent explains the numbers and acts on an insight
(splits a large task, asks whether the confidence still holds) instead of computing its own. `server.py` holds a Python twin of the engine;
keep the two in step (the same rules, weights and wording).

## URL parameters

Everything goes after the `#`, which browsers never send to the web server. The route
(`/p/PROJECT`, `/t/TASK`, `/f/FILE`) comes first, then the parameters:

```
taski.html#/p/jsbedded?storage=server&path=work&project=jsbedded&tab=files
```

| Parameter | Meaning |
|---|---|
| `storage` | `http`, `server`, `folder`, `files` or `drive` (see below) |
| `path` | depends on `storage`, see below |
| `project` | show only this project (its folder name). Without it, every project is shown. Opening the workspace goes straight to that project. |
| `tab` | tab of the open project (`tasks`, `files`, `settings`; without it, the project's overview) or task (`files`) |

| `storage` | `path` means | Default path | Opens |
|---|---|---|---|
| `http` | workspace URL, absolute or relative to the page | `./taski-demo/` | right away, read-only |
| `server` | folder inside `server.py --root` | the root | right away |
| `folder` | folder inside the folder you pick on this computer | the picked folder | after a click ¹ |
| `files` | same, read-only, for Safari and Firefox | the picked folder | after a click ¹ |
| `drive` | folder in My Drive | `taski` | after a click ² |

Examples:

```
taski.html#/?storage=http&path=https://example.com/notes/taski/
taski.html#/?storage=server&path=work
taski.html#/p/website?storage=server&project=website
taski.html#/?storage=folder&path=projects/2026
taski.html#/?storage=drive&path=Work/taski
```

Drag the edge of the left sidebar to resize it (arrow keys work on the handle, double-click resets);
the width is remembered in this browser.

In the sidebar, the small “enter” icon next to a project (shown on hover) sets `project=`; the “exit” icon
on the focused project removes it.

`project=` only chooses what the page shows. To keep an agent or a browser out of other
projects, start `server.py` with `--project`. `storage=server` is not available on a page
opened from disk (`file://`) and `storage=drive` needs a web address; the other storages
work from disk.

Links with `?storage=…&path=…` in the query, from earlier versions, still open; Taski moves
them after the `#`. If both are present, the `#` wins.

1. Browsers only open a local folder after a click. If you already allowed the remembered
   folder, Chromium may open it right away.
2. Google sign-in needs a click; the start screen opens with Drive first and the path filled in.

The start screen says how Taski was opened (from disk, from this computer, by `server.py`
or from a website) and shows only the options that work there. The rest are listed under
"Not available here" with the reason and what to do instead.

Without parameters, Taski uses `server.py` if that served the page, then a `taski-demo/`
folder next to `taski.html`, and otherwise shows the start screen.

Taski also writes these parameters after the `#` whenever a workspace opens and keeps them on
every link inside the page, so reloading or bookmarking brings you back to the same storage,
project and task. They hold only the storage type and the `path` you gave:
never a Drive client ID, and not the name of a folder you picked on this computer.

The part after `#` is not part of the page request, so the site hosting `taski.html` does not
see it. Anyone you send the link to does, so leave out a folder name you want to keep private.

## Privacy

Taski runs entirely in your browser and has no server of its own, so there is nowhere
your tasks could be collected.

- **Your files** are read and written directly between your browser and the storage you
  choose. In local folder and `server.py` modes they never leave your computer;
  `server.py` listens only on 127.0.0.1.
- **Google Drive** access goes straight from your browser to Google's API. The access
  token stays in the page's memory and is never saved. Signing in loads Google's sign-in
  script, and “Add from Drive” loads the Google Picker; no other third-party code is ever loaded.
- **Stored in your browser** (local storage, never sent anywhere): which storage you
  picked, the Drive client ID and folder name, and the web-folder URL. A chosen local
  folder is remembered in IndexedDB so you can reopen it.
- **No analytics, tracking, cookies or telemetry.**
- **Hosting:** whoever serves the static page (for example GitHub Pages) sees ordinary web
  requests for it, as with any website. Your task files are not part of those requests,
  except in read-only web-folder mode, where the files come from that web server.

## File format

The full format, field by field, is on the [Specs page](https://stan-kondrat.github.io/taski/specs/),
rendered from the JSON Schema in [schema/taski.schema.json](./schema/taski.schema.json).

```
taski/
├── README.md                 the workspace (a project too) — "## Projects" lists every project
├── AGENTS.md                 format rules for AI agents
└── homelab/
    ├── README.md             a project — "## Tasks" links every task
    └── tasks/
        ├── k3s-cluster/
        │   ├── README.md     a task with related files
        │   └── install-log.md
        └── tailscale.md      a task that is a single file
```

```markdown
---
status: doing
priority: high
due: 2026-11-09
labels: kubernetes, raspberry-pi
---

# Run a k3s cluster on the Pis

- [x] Join pi-2 and pi-3 as agents
- [/] Install Longhorn and test a volume failover
- [ ] Back up etcd every night

## Files

- [Install log](./install-log.md)
```

- Frontmatter is a strict subset of YAML: one `key: value` per line, no nesting. Every field is optional.
- `status`: `todo`, `doing`, `blocked`, `done`, `cancelled`, unless the project sets its own
  (below). `priority`: one of the project's priorities (below), or none. Dates: `YYYY-MM-DD`. `labels`: the
  task's labels. `milestone`: one of the project's milestones (below). `epic`: one of
  the project's epics (below). These and the dates live in the frontmatter.
- `blocked-by`, `blocks`, `related`: relations to other tasks, comma-separated, as in Linear. A
  name is a task's file or folder name (`fix-login`), or `project/name` for another project's
  task, with the project's folder path (`homelab/home-automation/zigbee-bridge`). Write a relation on either task and Taski shows it on both: `blocks: B` on A means the
  same as `blocked-by: A` on B. A task shows as blocked until its blockers are in a closed
  status. A task cannot block itself, directly or through other tasks. A relation may instead be a
  `## Blocked by`, `## Blocks` or `## Related` list, one task per item; the frontmatter wins when both are there.
- `title:` or else the first `# Heading` is the title. Unknown fields and all other text are kept as they are.
- Checklist items: `- [ ]` open, `- [/]` doing, `- [x]` done, `- [-]` cancelled (left out of progress),
  `- [?]` question.
- `## Files` (or a `files:` field) in a task or project README links its documents: relative paths or URLs.
  Taski lists them with previews, next to unlinked files it finds in the same folder.

### Project statuses, labels, priorities, milestones, epics and sub-projects

Each project can have its own workflow, set in its README frontmatter (or under
**Settings** on the project page):

```markdown
---
status: active
task-statuses-open: todo, doing, review
task-statuses-closed: done, cancelled
task-labels: bug, idea, research
task-priorities: urgent, high, medium, low
task-efforts: XS=1, S=2, M=3, L=5, XL=8
milestones: MVP (2026-12-01), Beta, 1.0
epics: Auth, Billing, Onboarding
motivation-importance: 4
motivation-confidence: 3
motivation-reward: 20 paying users, about $180 a month
---
```

- `task-statuses-open` are the statuses of unfinished tasks, in the order of the board columns and
  of the list (default `todo, doing, blocked`). New tasks start in the first; the ones after it are
  "in progress": shown first and under **Focus**. A status that waits on something (`blocked`, `waiting`,
  `on hold`) is never suggested as a next task nor counted as being worked on.
- `task-statuses-closed` are finished: hidden from open tasks (default `done` and `cancelled`).
- `task-labels` are suggested when labelling tasks; labels tasks already use are added.
- `task-efforts` are the effort sizes, smallest first, each with its points: whole numbers from 1 to 10.
- `motivation-importance`, `motivation-confidence` (1 to 5) and `motivation-reward` (one line) are the
  project's goal; they may instead be `### Importance`, `### Confidence` and `### Reward` under
  `## Motivation`.
- `task-priorities` are the project's priorities, highest first; the position is the rank (default
  `high, normal, low`). A task may also have none, which ranks last, and the priority picker
  numbers them like Linear's (0 none, 1 highest). Sort and filter by priority on the project
  page; **Settings** edits the list and offers an `urgent, high, medium, low` preset. A priority
  tasks hold but the list lacks is kept and offered under **Settings** to move.
- `milestones` are the project's milestones in order, each with an optional date in
  brackets, or a `## Milestones` list (`- MVP (2026-12-01): notes`); the notes after the colon count
  either way, and so do an epic's under `## Epics`. A task joins one with `milestone: MVP`. The project page shows each milestone's
  progress and filters by it; while a project is open, the left sidebar lists its milestones (own and
  inherited) as blocks with a progress bar in a **Milestones** section below the whole project list (the open
  project's own, a sub-project's when that is the one open), as the filter; every sidebar line shows three numbers, backlog / todo / in-progress
  tasks, when the project has those three statuses, else one number, its unfinished tasks; the overview shows each project's next unfinished
  milestone.
- `epics` are the project's epics, comma-separated, without dates. A task joins one with
  `epic: Auth`. A milestone says *when* (a delivery checkpoint, ordered, with a date); an epic
  says *what* (a theme or large feature, done when all its tasks are). A task has at most one of
  each, and an epic can span several milestones. While a project is open, the left sidebar lists its
  epics (own and inherited) as blocks with a progress bar, between the project list and the
  milestones, as the filter; the task page, list and board show an epic as a chip.
- **Sub-projects** are listed in the parent's README under `## Projects` (or in a `projects:` field),
  one list item each, with a link relative to the README (`- [Home automation](./home-automation/)`,
  `- [Mobile](../side-business-mobile/)`) or from the workspace root (`/homelab/home-automation/`).
  The folder can be anywhere; a folder inside a project is not a sub-project unless it is listed.
  A project is named by its folder path (`homelab/home-automation`). Each project should be listed
  by one project only; if two list it, it goes under the first of them, by folder.
  A sub-project is a full project: its own statuses, labels, priorities, milestones and epics,
  and its own tasks. It is listed under its parent in the sidebar, as a card with progress on the
  parent's project page, and with a `↳ parent` tag on the overview. Its address names the parents:
  `#/p/getpropertydone/product`, a task `#/t/getpropertydone/product/tasks/x.md`, and focusing it gives
  `project=getpropertydone/product`; the files stay in their folder `product/`, and older addresses
  with just `product/…` still open and are rewritten to this form. A sub-project whose folder is
  inside its parent's adds only the rest of its path (`#/p/homelab/home-automation`). Everything to add or change
  sub-projects is in the project's **Settings** tab: the **Parent project** picker, and a
  **Sub-projects** block to add a new one, attach an existing project or detach one; they edit the
  parents' `## Projects` lists. A list that would make a cycle is ignored and the project stays at
  the top level.
- A sub-project can use its parents' milestones and epics as well as its own: a task there may
  say `milestone: M1` when the parent lists `M1` (the nearest list wins, and the pickers and
  `update_task` accept both). The parent's progress for `M1` counts its own tasks plus the
  sub-projects' tasks that use it, each by its own project's statuses; the parent's project page
  also lists those tasks (see **Scope** below).
  `read_project` marks inherited names with `inherited_from` and counts the sub-projects' share as
  `from_sub_projects`.
- **Scope.** The page of a project with sub-projects lists its own tasks and its sub-projects' (each
  with its project's name), or only its own. The project's own row in the sidebar opens the first
  (the default, with the numbers of all of them); the row that starts its sub-project list, **Only
  root project**, opens the second. The choice is in the address as
  `scope=own` (`taski.html#/p/eclogite?scope=own`), so a link or a reload keeps it; the milestone
  and epic filters and the tabs keep it too. Filters, counts, the board and the graph follow it.
- `status: archived` (the **Archive** button on the project page) folds a project away under
  **Archived** in the sidebar and the overview and leaves its tasks out of Focus. Its files stay
  as they are; **Unarchive** makes it active again.
- New tasks start in the first open status.
- Plain web hosting can't list folders, so `## Projects` and `## Tasks` links are how
  projects and tasks are found there. Taski adds these links when it creates something.
  Drive, local folders and `server.py` also find unlinked tasks inside `tasks/`, and take a top-level
  folder the root does not list as a project when it has a `tasks/` folder.
- **The root is a project too** when it has tasks of its own (a `tasks/` folder, or a README that lists
  tasks): then it is the top-level projects' parent, and they can use its milestones and epics. So the
  workspace can be any project's folder.

The full rules for agents are in [taski-demo/AGENTS.md](./taski-demo/AGENTS.md).

## Google Drive setup

### Two levels of access
Which files Taski can see depends on whose Google client you sign in with:

| | Taski's client (published app) | Your own client ID |
|---|---|---|
| Scope | `drive.file` | `drive` (option on by default) |
| Who can sign in | anyone, once the app is published | you and up to 100 test users you add |
| Files added by agents or other apps | hidden until you use **Add from Drive** | ✅ visible on refresh |
| Google review | none: `drive.file` is non-sensitive | none, while the client stays in testing mode |

The full `drive` scope is restricted: to offer it to everyone, Google requires a
verification that can take weeks and may need a yearly security assessment. A client in
testing mode may use it for its own test users without that, so Taski's published client
uses `drive.file` and your own client can see everything. Google may ask testing-mode
users to sign in again after about a week. Taski has no server either way: the access
token stays in your browser's memory.

### What `drive.file` can see
With Taski's client, Google shows Taski just:

- files and folders **Taski created**, such as projects and tasks added in the app, even
  after you or an agent edit them elsewhere;
- existing files and folders **you add** with **Add from Drive** in the top bar, which
  opens the Google Picker in the workspace folder.

Anything else stays hidden, including Markdown files that agents, Drive for desktop or
another app add to the workspace later. To show them, use **Add from Drive** and select
them, and also the folders they are in, since Taski finds files by walking folders. Files
saved by deleting and recreating them get a new ID and must be added again. Taski finds
its workspace folder (default `taski`) the same way, so an existing folder of that name
that Taski didn't create is not used: Taski creates its own next to it. Add the existing
one's contents with **Add from Drive**, or pick another folder name. If you need agents
to drop files in, use your own client ID.

### Setting up Taski's client (published app)
The published app (https://stan-kondrat.github.io/taski/app/ and `/demo/`) comes with
Taski's Google OAuth client. The downloads and local copies don't include it. In
[Google Cloud Console](https://console.cloud.google.com/):

1. Enable the **Google Drive API** and the **Google Picker API**.
2. **Google Auth Platform → Clients:** a **Web application** client whose only authorized
   JavaScript origin is `https://stan-kondrat.github.io`, matching `DRIVE_ORIGINS` in
   [`taski_src/config.js`](./taski_src/config.js).
3. **Google Auth Platform → Data access:** only the scope `.../auth/drive.file`.
4. **APIs & Services → Credentials → Create credentials → API key**, for the Picker:
   - Application restrictions → **Websites**: `https://stan-kondrat.github.io/*` and
     `https://docs.google.com/*`. The Picker runs in a docs.google.com frame and fails
     with "API developer key is invalid" without it.
   - API restrictions: **Google Picker API** and **Google Drive API**.
5. **Google Auth Platform → Audience:** while the status is **Testing**, only test users
   can sign in. **Publish app** to let anyone sign in.
6. Add the client ID and the API key as the repository secrets `DRIVE_CLIENT_ID` and
   `DRIVE_API_KEY` (see below).

Taski needs only the client ID: sign-in runs entirely in the browser through Google
Identity Services' token client, with no redirect URI and no client secret. Don't put the
**client secret** (or the downloaded `client_secret_….json`) anywhere in the repository,
its secrets or the site; it is confidential, and `.gitignore` skips that file.

The API key is public by nature, like the client ID: it ends up in the page's JavaScript.
It only identifies the project for quota and gives no access to anyone's files; the
restrictions above stop other sites and other APIs from using it. Don't reuse it for
paid APIs.

### Using your own client
Anywhere else (a download served on `localhost`, `server.py`, your own domain), or to let
Taski see files that agents add, open **Use your own client ID** on the start screen. The
settings are remembered in that browser. For files on your own computer, a local folder
or `server.py` is usually simpler than Drive.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Google Drive API**.
2. **Google Auth Platform → Audience:** user type External, status **Testing**, and add
   your Google account as a test user. Keep it in testing mode.
3. **Clients:** create a **Web application** client. Add every address you open Taski on
   as an authorized JavaScript origin: scheme, host and port, no path, e.g. `http://localhost:8123`.
   No redirect URI is needed.
4. **Data access:** add the scope `.../auth/drive`.

On the start screen, leave **See every file in the folder** on. To use `drive.file`
instead (for example to publish your own copy), turn it off, add the `.../auth/drive.file`
scope, and for **Add from Drive** create an API key as in step 4 of the previous section,
with your own addresses, and paste it next to the client ID.

### How the client ID and API key get into builds
Neither is in the repository: `DRIVE_CLIENT_ID` and `DRIVE_API_KEY` in `config.js` are
empty. CI fills them in from the repository secrets **`DRIVE_CLIENT_ID`** and
**`DRIVE_API_KEY`** (Settings → Secrets and variables → Actions) when it builds the
published `/app/` and `/demo/`; see `scripts/build-dist.py`. Neither is really secret,
though: both end up readable in the published JavaScript, and what protects them is the
list of allowed origins and the key's restrictions. Running from a clone, set them yourself:

```bash
TASKI_DRIVE_CLIENT_ID=….apps.googleusercontent.com TASKI_DRIVE_API_KEY=AIza… scripts/build-site.sh
```

or paste them on the start screen.

## Repository layout

```
taski.html              the app (single entry page)
taski_src/              plain scripts + CSS; each file adds itself to window.Taski
  config.js             version, Drive client ID and API key, default folders
  app.js                startup, storage selection, routing
  markdown.js           frontmatter, sections, checklists, renderer
  projects.js, tasks.js workspace model, project statuses and labels
  files.js              attached documents (`## Files` links, notes)
  storage/              drive.js, http.js, filesystem.js, python.js, scoped.js (subfolder)
  ui/                   views
server.py               optional local read/write server (Python 3.9+, standard library)
taski-demo/             sample workspace, published as the demo
landing/                landing page (site root) and releases/ download page
tests/                  tests.html (browser) and test_server.py
scripts/
  build-dist.py         dist/taski.html (single file) and dist/taski.zip, files copied verbatim
  build-site.sh         the GitHub Pages site, including the downloads
  run-js-tests.sh       tests.html in headless Chrome
  check-single-file.sh  opens dist/taski.html from disk in headless Chrome
.github/workflows/      ci.yml: tests and Pages deploy; release.yml: GitHub Releases
```

## Tests

```bash
python3 -m unittest discover tests
```

For the JavaScript tests, run `python3 server.py` and open http://127.0.0.1:8000/tests/tests.html,
or run them headless if Chrome is installed:

```bash
scripts/run-js-tests.sh "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
```

## Deploying

`.github/workflows/ci.yml` runs the Python and JavaScript tests on every push and pull
request. On `main`, once the tests pass, it builds the site with `scripts/build-site.sh` and
publishes it to GitHub Pages. The published `/app/` and `/demo/` pages load their scripts
and stylesheet as `taski_src/…?v=<hash of the files>`, so browsers, which may cache each file
for 10 minutes, never mix files from two deploys.

One-time setup: in the repository settings, set **Pages → Build and deployment → Source**
to **GitHub Actions**.

To preview the published site locally:

```bash
scripts/build-site.sh && python3 -m http.server 8002 --directory _site
```

## Releasing

1. Set `VERSION` in [`taski_src/config.js`](./taski_src/config.js), commit and push to `main`.
2. Tag it and push the tag:
   ```bash
   git tag v0.1.0 && git push origin v0.1.0
   ```

`.github/workflows/release.yml` checks that the tag matches `VERSION`, runs the tests,
builds `taski.html` and `taski.zip` with `scripts/build-dist.py`, and publishes them as a
GitHub Release. The download page on the site always offers the build from `main`.

To build the downloads locally:

```bash
python3 scripts/build-dist.py
```

## License

[JSON License Plus](./LICENSE): the JSON License ("The Software shall be used for Good, not
Evil.") plus one condition: "The Software shall be used only for and by humans, defined as
biological entities of the species Homo sapiens as identified by deoxyribonucleic acid (DNA)."
