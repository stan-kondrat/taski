// Tasks: loading one task entry file and editing it in place.

(function (Taski) {
'use strict';

const { checklist, checklistProgress, getTitle, parseFrontmatter, setCheckbox, setField, sectionItems, sectionLinks, setSectionItems, slugify, appendToSection } = Taski.markdown;
const { basename, dirname, join, relativeLink, resolveRelative } = Taski.path;
const { NotFoundError } = Taski.storage;

/** Open statuses of a project that lists none, in board order; the first is where new tasks start. */
const OPEN_STATUSES = ['todo', 'doing', 'blocked'];
/** Closed statuses of a project that lists none. */
const CLOSED_STATUSES = ['done', 'cancelled'];
const STATUSES = [...OPEN_STATUSES, ...CLOSED_STATUSES];
/** Effort points: whole numbers from 1 to 10 (the spec's Scale). */
const MIN_POINTS = 1;
const MAX_POINTS = 10;

/** Priorities of a project that lists none, highest first. */
const DEFAULT_PRIORITIES = ['high', 'normal', 'low'];
/** The "Linear-style" preset offered in a project's Settings. */
const LINEAR_PRIORITIES = ['urgent', 'high', 'medium', 'low'];
/** Effort sizes of a project that lists none, with their points: `efforts: S=1, M=3, L=5`. */
const DEFAULT_EFFORTS = 'S=1, M=3, L=5';
/** A project's `value` and `confidence`: 1 (low) to 5 (high). */
const SCALE = ['1', '2', '3', '4', '5'];
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

/**
 * A project's task statuses, from its README frontmatter: `task-statuses-open` (in board order; a task
 * is in progress, "active", in any open status after the first) and `task-statuses-closed` (finished).
 * @typedef {Object} Workflow
 * @property {string[]} statuses
 * @property {Set<string>} active
 * @property {Set<string>} closed
 * @property {string} initial   Status of new tasks: the first open one.
 * @property {string[]} priorities  The project's `priorities`, highest first; a task may also have none.
 * @property {Effort[]} efforts  The project's effort sizes, smallest first; a task may also have none.
 */

/**
 * An effort size, like a story-point value: a name and the points it counts for.
 * @typedef {Object} Effort
 * @property {string} name
 * @property {number} points
 */

/**
 * Effort sizes from a project's `task-efforts` field, in order. Each item is a name with its points
 * (`S=1, M=3, L=5`) or a bare number that is its own points (`1, 2, 3, 5, 8`). A name without
 * points counts as its position (1, 2, 3...). Points are whole numbers from 1 to 10: others are
 * rounded and kept in that range, with a note in `problems`.
 * @param {string | undefined} value
 * @param {string[]} [problems]
 * @returns {Effort[]}
 */
function effortsFrom(value, problems = []) {
  /** @type {Effort[]} */
  const out = [];
  splitList(value || DEFAULT_EFFORTS).forEach((item, i) => {
    const m = /^(.+?)\s*=\s*(\d+(?:\.\d+)?)$/.exec(item);
    const name = m ? m[1] : item;
    const given = m ? Number(m[2]) : /^\d+(\.\d+)?$/.test(item) ? Number(item) : i + 1;
    const points = Math.min(MAX_POINTS, Math.max(MIN_POINTS, Math.round(given)));
    if (points !== given) problems.push(`${name} counts as ${points} (effort points are whole numbers from ${MIN_POINTS} to ${MAX_POINTS})`);
    if (!out.some((e) => e.name === name)) out.push({ name, points });
  });
  return out;
}

/**
 * Points of a task's effort in its project, or 0 when it has none or one the project does not list.
 * @param {Workflow} wf
 * @param {string} effort
 */
function effortPoints(wf, effort) {
  return wf.efforts.find((e) => e.name === effort)?.points || 0;
}

/** @param {string | undefined} value */
function splitList(value) {
  return [...new Set((value || '').split(',').map((s) => s.trim()).filter(Boolean))];
}

/**
 * @param {Map<string, string>} [fields]  Project README frontmatter.
 * @returns {Workflow}
 */
function workflowFrom(fields = new Map()) {
  const priorities = splitList(fields.get('task-priorities'));
  const given = splitList(fields.get('task-statuses-open'));
  const closedGiven = splitList(fields.get('task-statuses-closed'));
  const open = given.length ? given : OPEN_STATUSES.filter((s) => !closedGiven.includes(s));
  const closed = (closedGiven.length ? closedGiven : CLOSED_STATUSES).filter((s) => !open.includes(s));
  const statuses = [...(open.length ? open : ['todo']), ...closed];
  return {
    statuses, active: new Set(open.slice(1)), closed: new Set(closed), initial: statuses[0],
    priorities: priorities.length ? priorities : DEFAULT_PRIORITIES, efforts: effortsFrom(fields.get('task-efforts')),
  };
}

const DEFAULT_WORKFLOW = workflowFrom();

/**
 * Rank of a priority: 0 for none, 1 for the highest, up to the list length. A value the
 * list does not have ranks after all listed ones, but before none.
 * @param {Workflow} wf
 * @param {string} priority
 */
function priorityRank(wf, priority) {
  if (!priority) return 0;
  const i = wf.priorities.indexOf(priority);
  return i < 0 ? wf.priorities.length + 1 : i + 1;
}

/**
 * Sort key of a priority, highest first: the ranked ones in order, then unlisted values, then none.
 * @param {Workflow} wf
 * @param {string} priority
 */
function priorityOrder(wf, priority) {
  const rank = priorityRank(wf, priority);
  return rank === 0 ? wf.priorities.length + 2 : rank;
}

/**
 * A project milestone: a name tasks refer to in their `milestone` field.
 * @typedef {Object} Milestone
 * @property {string} name
 * @property {string} due     `YYYY-MM-DD`, or empty.
 * @property {boolean} listed  In the project README's `milestones`, not only used by tasks.
 * @property {string} [reward]  Its notes: what it is about or what reaching it gives, from the README's `## Milestones` item.
 */

/**
 * One item of a `## Milestones` or `## Epics` list: `- MVP (2026-12-01): notes`, `- Billing: notes`, `- Beta`.
 * @param {string} item
 * @returns {{name: string, due: string, notes: string} | null}
 */
function listEntry(item) {
  const m = /^([^:(]+?)\s*(?:\((\d{4}-\d{2}-\d{2})\))?\s*(?::\s*(.*))?$/.exec(item.trim());
  return m ? { name: m[1].trim(), due: m[2] || '', notes: (m[3] || '').trim() } : null;
}

/**
 * Notes of milestones (or, with `heading`, of epics) from a project README's section, one per list item:
 * `- MVP: waitlist open, first signups`.
 * @param {string} text  Project README.
 * @param {string} [heading]
 * @returns {Map<string, string>}
 */
function milestoneRewards(text, heading = 'Milestones') {
  /** @type {Map<string, string>} */
  const out = new Map();
  for (const item of sectionItems(text, heading)) {
    const e = listEntry(item);
    if (e && e.notes && !out.has(e.name)) out.set(e.name, e.notes);
  }
  return out;
}

/**
 * Milestones from the project README's `milestones` field, in order. Each item
 * is a name, optionally followed by a due date in brackets: `MVP (2026-11-30), 1.0`.
 * Without that field, the README's `## Milestones` list: `- MVP (2026-11-30): notes`.
 * Notes come from that list either way.
 * @param {Map<string, string>} [fields]  Project README frontmatter.
 * @param {string} [text]  The README, for its `## Milestones` section.
 * @returns {Milestone[]}
 */
function milestonesFrom(fields = new Map(), text = '') {
  /** @type {Map<string, Milestone>} */
  const out = new Map();
  if (fields.has('milestones') || !text) {
    for (const item of splitList(fields.get('milestones'))) {
      const m = /^(.*?)\s*\((\d{4}-\d{2}-\d{2})\)$/.exec(item);
      const name = m ? m[1] : item;
      if (name && !out.has(name)) out.set(name, { name, due: m ? m[2] : '', listed: true });
    }
  } else {
    for (const item of sectionItems(text, 'Milestones')) {
      const e = listEntry(item);
      if (e && !out.has(e.name)) out.set(e.name, { name: e.name, due: e.due, listed: true });
    }
  }
  const notes = text ? milestoneRewards(text) : new Map();
  for (const m of out.values()) if (notes.has(m.name)) m.reward = notes.get(m.name);
  return [...out.values()];
}

/**
 * A project epic: a theme or feature tasks refer to in their `epic` field. Unlike a
 * milestone (when), it has no date: it is done when all of its tasks are.
 * @typedef {Object} Epic
 * @property {string} name
 * @property {boolean} listed  In the project README's `epics`, not only used by tasks.
 * @property {string} [notes]  What it covers, from the README's `## Epics` item.
 */

/**
 * Epics from the project README's `epics` field, in order: `Auth, Billing`. Without that field, the
 * README's `## Epics` list: `- Billing: notes`. Notes come from that list either way.
 * @param {Map<string, string>} [fields]  Project README frontmatter.
 * @param {string} [text]  The README, for its `## Epics` section.
 * @returns {Epic[]}
 */
function epicsFrom(fields = new Map(), text = '') {
  const names = fields.has('epics') || !text
    ? splitList(fields.get('epics'))
    : sectionItems(text, 'Epics').map((i) => listEntry(i)?.name || '').filter(Boolean);
  const notes = text ? milestoneRewards(text, 'Epics') : new Map();
  return [...new Set(names)].map((name) => Object.assign({ name, listed: true }, notes.has(name) ? { notes: notes.get(name) } : {}));
}

/**
 * The `milestones` field value for a list of milestones.
 * @param {{name: string, due?: string}[]} milestones
 */
function formatMilestones(milestones) {
  return milestones.map((m) => (m.due ? `${m.name} (${m.due})` : m.name)).join(', ');
}

/**
 * 'active', 'open' or 'closed'.
 * @param {Workflow} wf
 * @param {string} status
 */
function statusKind(wf, status) {
  return wf.closed.has(status) ? 'closed' : wf.active.has(status) ? 'active' : 'open';
}

/**
 * @typedef {Object} RelatedFile
 * @property {string} text
 * @property {string | null} path   Workspace path, or null for external links.
 * @property {string} href
 */

/**
 * @typedef {Object} Task
 * @property {string} path        Entry file, e.g. `proj/tasks/login/README.md` or `proj/tasks/fix.md`.
 * @property {string} slug        Folder or file name without `.md`.
 * @property {string} text
 * @property {string} rev
 * @property {number} updated     When the file last changed, ms since the epoch; 0 when unknown.
 * @property {Map<string, string>} fields
 * @property {string} title
 * @property {string} status
 * @property {string} priority
 * @property {string} due
 * @property {string} created     `YYYY-MM-DD` the task was created, or empty.
 * @property {string} started     `YYYY-MM-DD` it first moved to an active status, or empty.
 * @property {string} finished    `YYYY-MM-DD` it moved to a closed status, or empty while open.
 * @property {string} effort      One of the project's `task-efforts` (like `M` or `3`), or empty.
 * @property {string} milestone   Name of the project milestone, or empty.
 * @property {string} epic        Name of the project epic, or empty.
 * @property {string[]} tags        The task's `labels`.
 * @property {{done: number, total: number}} progress  Checklist items done, of the ones not cancelled.
 * @property {RelatedFile[]} files
 * @property {string[]} blockedBy   Tasks named in this task's own `blocked-by` field (or `## Blocked by` list), as written.
 * @property {string[]} blocks      Tasks named in its `blocks` field (or `## Blocks` list).
 * @property {string[]} related     Tasks named in its `related` field (or `## Related` list).
 * @property {Relations} relations  Both directions, resolved by `linkRelations` once the workspace is loaded.
 */

/**
 * A task as seen from another task's relations.
 * @typedef {Object} TaskRef
 * @property {string} path     Entry file of the task.
 * @property {string} slug
 * @property {string} title
 * @property {string} status
 * @property {string} project  Path of the task's project.
 * @property {boolean} closed  In a closed status of its own project.
 * @property {boolean} here    Written in this task's own fields, not only in the other task's.
 */

/**
 * @typedef {Object} Relations
 * @property {TaskRef[]} blockedBy
 * @property {TaskRef[]} blocks
 * @property {TaskRef[]} related
 * @property {string[]} missing  Names in the task's own fields that match no task.
 */

/** A `YYYY-MM-DD` value, or empty for anything else. @param {string | undefined} value */
function dateField(value) {
  const v = (value || '').trim();
  return DATE_RE.test(v) ? v : '';
}


/**
 * The date fields a status change sets or clears, so a task keeps its own history:
 * - `started` is set the first time it moves to an active status (kept after that);
 * - `finished` is set when it moves from an open or active status to a closed one,
 *   and cleared when it is reopened. Moving between closed statuses keeps it.
 * Dates the user typed are kept: `started` is never overwritten.
 * @param {Workflow} wf
 * @param {Task} task
 * @param {string} status  The new status.
 * @param {string} [day]   `YYYY-MM-DD`, today by default.
 * @returns {[string, string | null][]}  Field and new value, or null to remove it.
 */
function statusDates(wf, task, status, day = today()) {
  /** @type {[string, string | null][]} */
  const out = [];
  const from = statusKind(wf, task.status);
  const to = statusKind(wf, status);
  if (to === 'active' && !task.started) out.push(['started', day]);
  if (to === 'closed' && (from !== 'closed' || !task.finished)) out.push(['finished', day]);
  if (to !== 'closed' && task.fields.has('finished')) out.push(['finished', null]);
  return out;
}

/**
 * @param {string} path
 * @param {string} text
 * @param {string} rev
 * @param {number} [updated]
 * @returns {Task}
 */
function parseTask(path, text, rev, updated = 0) {
  const fm = parseFrontmatter(text);
  const name = basename(path);
  const slug = /^readme\.md$/i.test(name) ? basename(dirname(path)) : name.replace(/\.md$/i, '');
  const items = checklist(text);
  const relation = (/** @type {string} */ key) => (fm.fields.has(key) ? splitList(fm.fields.get(key)) : relationItems(text, key));
  return {
    path,
    slug,
    text,
    rev,
    updated,
    fields: fm.fields,
    title: (fm.fields.get('title') || '').trim() || getTitle(fm.body) || slug,
    status: fm.fields.get('status') || 'todo',
    priority: fm.fields.get('priority') || '',
    due: fm.fields.get('due') || '',
    created: dateField(fm.fields.get('created')),
    started: dateField(fm.fields.get('started')),
    finished: dateField(fm.fields.get('finished')),
    effort: (fm.fields.get('effort') || '').trim(),
    milestone: fm.fields.get('milestone') || '',
    epic: fm.fields.get('epic') || '',
    tags: splitList(fm.fields.get('labels')),
    progress: checklistProgress(items),
    blockedBy: relation('blocked-by'),
    blocks: relation('blocks'),
    related: relation('related'),
    relations: { blockedBy: [], blocks: [], related: [], missing: [] },
    files: fileLinks(fm.fields, text).map((l) => ({ text: l.text, href: l.href, path: resolveRelative(path, l.href) })),
  };
}

/** The `## Heading` a list field may be written under instead: `blocked-by` → `Blocked by`. @param {string} key */
function sectionHeading(key) {
  return (key.charAt(0).toUpperCase() + key.slice(1)).replace(/-/g, ' ');
}

/**
 * Task names in a relation section (`## Blocked by`, `## Blocks`, `## Related`), one per list item.
 * An item may be a plain name (`other-task`, `project/other-task`) or a link to the task.
 * @param {string} text
 * @param {string} key  `blocked-by`, `blocks` or `related`.
 */
function relationItems(text, key) {
  return [...new Set(sectionItems(text, sectionHeading(key)).map((item) => {
    const link = /\[[^\]]*\]\(([^)\s]+)\)/.exec(item);
    if (!link) return item.trim();
    const parts = link[1].replace(/[#?].*$/, '').replace(/\/+$/, '').split('/').filter((p) => p && p !== '.' && p !== '..');
    if (/^readme\.md$/i.test(parts[parts.length - 1] || '')) parts.pop();
    return (parts[parts.length - 1] || '').replace(/\.md$/i, '');
  }).filter(Boolean))];
}

/**
 * Links a file lists in its `files` frontmatter field (comma-separated paths or URLs), else in its `## Files` section.
 * @param {Map<string, string>} fields
 * @param {string} text
 * @returns {{text: string, href: string}[]}
 */
function fileLinks(fields, text) {
  if (fields.has('files')) return splitList(fields.get('files')).map((href) => ({ text: '', href }));
  return sectionLinks(text, 'Files');
}

/**
 * Links a README lists under `key` in its frontmatter (`projects: ./a/, ./b/`), else in its `## Heading` section.
 * @param {Map<string, string>} fields
 * @param {string} text
 * @param {string} key      `projects`, `tasks` or `files`.
 * @param {string} heading  `Projects`, `Tasks` or `Files`.
 * @returns {{text: string, href: string}[]}
 */
function listLinks(fields, text, key, heading) {
  if (fields.has(key)) return splitList(fields.get(key)).map((href) => ({ text: '', href }));
  return sectionLinks(text, heading);
}

/**
 * Add a link to a README's list: to its frontmatter field when the file keeps the list there, else as
 * `- [title](href)` at the end of its `## Heading` section (created when missing).
 * @param {string} text
 * @param {string} key
 * @param {string} heading
 * @param {string} href
 * @param {string} title
 */
function addListLink(text, key, heading, href, title) {
  const fields = parseFrontmatter(text).fields;
  if (fields.has(key)) return setField(text, key, [...splitList(fields.get(key)), href].join(', '));
  return appendToSection(text, heading, `- [${title.replace(/[[\]]/g, '')}](${href})`);
}

/**
 * Write a task field where the file keeps it: a relation (`blocked-by`, `blocks`, `related`) written as a
 * section stays in its section, anything else goes to the frontmatter (the task's `tags` are its `labels`).
 * An empty value removes it.
 * @param {string} text
 * @param {string} key
 * @param {string} value
 */
function writeTaskField(text, key, value) {
  if (key === 'tags') key = 'labels';
  const v = value.trim();
  const fields = parseFrontmatter(text).fields;
  if (key in RELATION_KEYS && !fields.has(key) && sectionItems(text, sectionHeading(key)).length) {
    return setSectionItems(text, sectionHeading(key), splitList(v));
  }
  return setField(text, key, v ? v : null);
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} path
 */
async function loadTask(storage, path) {
  const { text, rev, updated } = await storage.read(path);
  return parseTask(path, text, rev, updated || 0);
}

/** Frontmatter field of each relation. */
const RELATION_FIELDS = { blockedBy: 'blocked-by', blocks: 'blocks', related: 'related' };
const RELATION_KEYS = { 'blocked-by': true, blocks: true, related: true };
const RELATION_INVERSE = { blockedBy: 'blocks', blocks: 'blockedBy', related: 'related' };

/**
 * Resolve the `blocked-by`, `blocks` and `related` fields of every task into
 * `task.relations`. A name is a task's folder or file name in the same project,
 * or `project/name` for a task in another one. Either task may record a
 * relation: it shows on both, so `A: blocks: B` equals `B: blocked-by: A`.
 * @param {{path: string, workflow: Workflow, tasks: Task[]}[]} projects
 */
function linkRelations(projects) {
  /** @type {Map<string, {task: Task, project: (typeof projects)[number]}>} */
  const index = new Map();
  for (const project of projects) {
    for (const task of project.tasks) {
      task.relations = { blockedBy: [], blocks: [], related: [], missing: [] };
      index.set(join(project.path, task.slug), { task, project });
    }
  }
  const refTo = (/** @type {{task: Task, project: (typeof projects)[number]}} */ { task, project }, /** @type {boolean} */ here) => ({
    path: task.path, slug: task.slug, title: task.title, status: task.status, project: project.path,
    closed: statusKind(project.workflow, task.status) === 'closed', here,
  });
  const add = (/** @type {Task} */ task, /** @type {'blockedBy' | 'blocks' | 'related'} */ kind, /** @type {TaskRef} */ ref) => {
    const found = task.relations[kind].find((r) => r.path === ref.path);
    if (found) found.here = found.here || ref.here;
    else task.relations[kind].push(ref);
  };
  for (const project of projects) {
    for (const task of project.tasks) {
      for (const kind of /** @type {('blockedBy' | 'blocks' | 'related')[]} */ (Object.keys(RELATION_FIELDS))) {
        for (const name of task[kind]) {
          const target = index.get(name.includes('/') ? join(name) : join(project.path, name));
          if (!target) task.relations.missing.push(name);
          else if (target.task !== task) {
            add(task, kind, refTo(target, true));
            add(target.task, RELATION_INVERSE[kind], refTo({ task, project }, false));
          }
        }
      }
    }
  }
}

/** Whether a task has an unfinished blocker. @param {Task} task */
function isBlocked(task) {
  return task.relations.blockedBy.some((r) => !r.closed);
}

/**
 * Write new text for a task, guarded by the revision it was loaded with.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Task} task
 * @param {string} text
 */
async function saveTask(storage, task, text) {
  const { rev } = await storage.write(task.path, text, { rev: task.rev });
  return parseTask(task.path, text, rev, Date.now());
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Task} task
 * @param {string} key
 * @param {string} value  Empty string removes the field.
 */
function setTaskField(storage, task, key, value) {
  return saveTask(storage, task, writeTaskField(task.text, key, value));
}

/**
 * Change a task's status, with the `started` and `finished` dates that go with it (see `statusDates`).
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Task} task
 * @param {Workflow} wf  The task's project workflow.
 * @param {string} status
 */
function setTaskStatus(storage, task, wf, status) {
  let text = setField(task.text, 'status', status);
  if (status !== task.status) for (const [key, value] of statusDates(wf, task, status)) text = setField(text, key, value);
  return saveTask(storage, task, text);
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Task} task
 * @param {number} n
 * @param {boolean | import('./markdown.js').CheckState} done
 */
function setTaskCheck(storage, task, n, done) {
  return saveTask(storage, task, setCheckbox(task.text, n, done));
}

const KIND_ORDER = { active: 0, open: 1, closed: 2 };

/**
 * Sort key of a status: active ones first, then open, then closed, each in
 * the project's order. Unknown statuses go after the known open ones.
 * @param {Workflow} wf
 * @param {string} status
 */
function statusRank(wf, status) {
  const i = wf.statuses.indexOf(status);
  return KIND_ORDER[statusKind(wf, status)] * 1000 + (i < 0 ? 999 : i);
}

/**
 * Comparator for one project's tasks.
 * @param {Workflow} [wf]
 * @returns {(a: Task, b: Task) => number}
 */
function taskComparator(wf = DEFAULT_WORKFLOW) {
  return (a, b) => compareTasks(a, b, wf);
}

/** @param {Task} a @param {Task} b @param {Workflow} [wf] */
function compareTasks(a, b, wf = DEFAULT_WORKFLOW) {
  return (
    statusRank(wf, a.status) - statusRank(wf, b.status) ||
    priorityOrder(wf, a.priority) - priorityOrder(wf, b.priority) ||
    (a.due || '9999').localeCompare(b.due || '9999') ||
    a.title.localeCompare(b.title)
  );
}

/** @param {Date} [d] */
function today(d = new Date()) {
  const pad = (/** @type {number} */ n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} path
 */
async function exists(storage, path) {
  try {
    await storage.read(path);
    return true;
  } catch (e) {
    if (e instanceof NotFoundError) return false;
    throw e;
  }
}

/**
 * Create a task and link it from the project README's `## Tasks` section.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {import('./projects.js').Project} project
 * @param {{title: string, singleFile?: boolean, status?: string, priority?: string, due?: string, effort?: string, milestone?: string, epic?: string, tags?: string[], description?: string}} input
 * @returns {Promise<Task>}
 */
async function createTask(storage, project, { title, singleFile = false, status = '', priority = undefined, due = '', effort = '', milestone = '', epic = '', tags = [], description = '' }) {
  status = status || (project.workflow || DEFAULT_WORKFLOW).initial;
  const base = slugify(title);
  let slug = base;
  const pathFor = (/** @type {string} */ s) => (singleFile ? join(project.path, 'tasks', `${s}.md`) : join(project.path, 'tasks', s, 'README.md'));
  for (let n = 2; await exists(storage, pathFor(slug)); n++) slug = `${base}-${n}`;
  const path = pathFor(slug);
  // Without a choice, new tasks start as "normal" when the project lists it, else with no priority.
  const wf = project.workflow || DEFAULT_WORKFLOW;
  if (priority === undefined) priority = wf.priorities.includes('normal') ? 'normal' : '';
  const front = [`status: ${status}`];
  if (priority) front.push(`priority: ${priority}`);
  if (due) front.push(`due: ${due}`);
  front.push(`created: ${today()}`);
  const kind = statusKind(wf, status);
  if (kind === 'active') front.push(`started: ${today()}`);
  if (kind === 'closed') front.push(`finished: ${today()}`);
  if (effort) front.push(`effort: ${effort}`);
  if (tags.length) front.push(`labels: ${tags.join(', ')}`);
  if (milestone) front.push(`milestone: ${milestone}`);
  if (epic) front.push(`epic: ${epic}`);
  const text = ['---', ...front, '---', '', `# ${title}`, '', ...(description.trim() ? [description.trim(), ''] : []), ''].join('\n');
  // Always: a single-file task still needs tasks/, which a new project lacks.
  await storage.mkdir(dirname(path));
  const { rev } = await storage.write(path, text, { create: true });

  const readme = project.readmePath;
  const href = relativeLink(readme, path);
  if (project.readme) {
    await storage.write(readme, addListLink(project.readme.text, 'tasks', 'Tasks', href, title), { rev: project.readme.rev });
  } else {
    const fresh = [`# ${project.title}`, '', '## Tasks', '', `- [${title.replace(/[[\]]/g, '')}](${href})`, ''].join('\n');
    await storage.write(readme, fresh, { create: true });
  }
  return parseTask(path, text, rev, Date.now());
}

Taski.tasks = {
  STATUSES, OPEN_STATUSES, CLOSED_STATUSES, MIN_POINTS, MAX_POINTS,
  DEFAULT_PRIORITIES, LINEAR_PRIORITIES, DEFAULT_EFFORTS, SCALE, priorityRank, effortsFrom, effortPoints, milestoneRewards, listEntry, statusDates, setTaskStatus, dateField, DEFAULT_WORKFLOW, splitList, workflowFrom, milestonesFrom, formatMilestones, epicsFrom, statusKind, statusRank,
  RELATION_FIELDS, linkRelations, isBlocked, parseTask, loadTask, saveTask, writeTaskField, setTaskField, setTaskCheck, compareTasks, taskComparator, today, exists, createTask,
  listLinks, addListLink, fileLinks, relationItems, sectionHeading,
};
})(window.Taski = window.Taski || {});
