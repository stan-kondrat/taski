// Workspace and project discovery. Manifest links (`## Projects`, `## Tasks`)
// are always followed; adapters that can list folders add what they find.

(function (Taski) {
'use strict';

const { appendToSection, getTitle, parseFrontmatter, removeSectionItems, sectionItems, sectionLinks, setField, slugify } = Taski.markdown;
const { basename, dirname, join, normalize, relativeLink, resolveRelative } = Taski.path;
const { ForbiddenError, NotFoundError } = Taski.storage;
const { linkRelations, loadTask, epicsFrom, goalLog, goalLogLine, milestoneRewards, milestonesFrom, splitList, taskComparator, today, workflowFrom } = Taski.tasks;

/**
 * @typedef {Object} FileText
 * @property {string} text
 * @property {string} rev
 */

/**
 * @typedef {Object} Project
 * @property {string} path         Project folder.
 * @property {string} readmePath   Its README (may not exist yet).
 * @property {FileText | null} readme
 * @property {string} title
 * @property {string} status
 * @property {import('./tasks.js').Workflow} workflow  Task statuses, from `statuses` and friends.
 * @property {string[]} labels    Labels from the README's `labels` field, then the ones tasks use.
 * @property {import('./tasks.js').Milestone[]} milestones  From the README's `milestones` field, then the ones tasks use.
 * @property {import('./tasks.js').Epic[]} epics  From the README's `epics` field, then the ones tasks use.
 * @property {string} parent       Folder of the parent project: README `parent`, else the project whose README lists
 *   this one under `## Sub-projects` (or `## Projects`); empty for a top-level project.
 * @property {string[]} [listedBy]  Projects whose README lists this one as a sub-project; set by `loadWorkspace`.
 * @property {number} value        How much the result matters, 1 to 5 (README `value`), or 0 when not set.
 * @property {number} confidence   How sure you are to reach it, 1 to 5 (README `confidence`), or 0 when not set.
 * @property {string} reward       What finishing gives you (README `reward`), or empty.
 * @property {import('./tasks.js').GoalLogEntry[]} goalLog  The README's `## Goal log`, oldest first.
 * @property {{milestones: (import('./tasks.js').Milestone & {from: string})[], epics: (import('./tasks.js').Epic & {from: string})[]}} [inherited]
 *   Milestones and epics of ancestor projects this project does not declare itself (`from` is the declaring project); set by `linkInheritance`.
 * @property {{milestone: Map<string, SubTask[]>, epic: Map<string, SubTask[]>}} [sub]
 *   Tasks of sub-projects, by milestone or epic name, whose name resolves to a list of this project or one of its sub-projects.
 * @property {import('./tasks.js').RelatedFile[]} files  The README's `## Files` links.
 * @property {import('./tasks.js').Task[]} tasks
 * @property {string[]} warnings
 */

/**
 * A task of a sub-project, with the project it lives in (its statuses decide whether it is open).
 * @typedef {Object} SubTask
 * @property {import('./tasks.js').Task} task
 * @property {Project} project
 */

/**
 * @typedef {Object} Workspace
 * @property {FileText | null} readme   Root README.md with the `## Projects` manifest.
 * @property {string} title
 * @property {Project[]} projects
 * @property {string[]} warnings
 */

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} path
 * @returns {Promise<FileText | null>}
 */
async function tryRead(storage, path) {
  try {
    return await storage.read(path);
  } catch (e) {
    if (e instanceof NotFoundError) return null;
    throw e;
  }
}

/**
 * Read `dir/README.md`, falling back to `dir/readme.md`.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} dir
 * @param {import('./storage/storage.js').Entry[]} [listing]  Folder listing, when known.
 * @returns {Promise<{path: string, file: FileText | null}>}
 */
async function readReadme(storage, dir, listing) {
  const names = listing ? listing.filter((e) => e.kind === 'file' && /^readme\.md$/i.test(e.name)).map((e) => e.name) : ['README.md', 'readme.md'];
  for (const name of names.sort()) {
    const file = await tryRead(storage, join(dir, name));
    if (file) return { path: join(dir, name), file };
  }
  return { path: join(dir, 'README.md'), file: null };
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} path
 */
async function tryList(storage, path) {
  if (!storage.canList) return null;
  try {
    return await storage.list(path);
  } catch (e) {
    if (e instanceof NotFoundError) return null;
    throw e;
  }
}

/**
 * Turn a manifest link into a folder: `./proj/` and `./proj/README.md` both mean `proj`. A link starting
 * with `/` is from the workspace root (`/workshop/cnc/`).
 * @param {string} fromFile
 * @param {string} href
 */
function linkedFolder(fromFile, href) {
  let p = null;
  if (/^\/(?!\/)/.test(href)) {
    try {
      p = normalize(decodeURIComponent(href.split('#')[0].split('?')[0]));
    } catch {
      return null;
    }
  } else {
    p = resolveRelative(fromFile, href);
  }
  if (p === null) return null;
  return (/\.md$/i.test(p) ? dirname(p) : p) || null;
}

/** The headings a project README lists its sub-projects under. */
const SUB_PROJECT_HEADINGS = ['Sub-projects', 'Projects'];

/**
 * The folders a project README lists as its sub-projects: the first link of each list item under
 * `## Sub-projects` or `## Projects`, relative to the README or (`/…`) to the workspace root, in any folder.
 * Links into a `tasks/` folder are left out. The Python twin is sub_project_links and project_parents in server.py.
 * @param {Project} project
 * @returns {string[]}
 */
function subProjectFolders(project) {
  if (!project.readme) return [];
  const out = [];
  for (const heading of SUB_PROJECT_HEADINGS) {
    for (const item of sectionItems(project.readme.text, heading)) {
      const m = /\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(item);
      const folder = m ? linkedFolder(project.readmePath, m[1]) : null;
      if (folder && folder !== project.path && !folder.split('/').includes('tasks') && !out.includes(folder)) out.push(folder);
    }
  }
  return out;
}

/** A 1 to 5 rating from the frontmatter, or 0 for none or anything else. @param {string | undefined} value */
function scale(value) {
  const n = Number((value || '').trim());
  return Number.isInteger(n) && n >= 1 && n <= 5 ? n : 0;
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @param {string} path
 * @returns {Promise<Project>}
 */
async function loadProject(storage, path) {
  const listing = await tryList(storage, path);
  const { path: readmePath, file: readme } = await readReadme(storage, path, listing || undefined);
  const fm = readme ? parseFrontmatter(readme.text) : null;
  const warnings = [];

  /** @type {Set<string>} */
  const entries = new Set();
  if (readme) {
    for (const link of sectionLinks(readme.text, 'Tasks')) {
      const p = resolveRelative(readmePath, link.href);
      if (p === null) continue;
      entries.add(/\.md$/i.test(p) ? p : join(p, 'README.md'));
    }
  }
  const taskDir = await tryList(storage, join(path, 'tasks'));
  for (const e of taskDir || []) {
    if (e.name.startsWith('.') || e.name.startsWith('_')) continue;
    if (e.kind === 'file' && /\.md$/i.test(e.name)) entries.add(e.path);
    if (e.kind === 'dir') {
      const inner = await tryList(storage, e.path);
      const readmeName = inner?.find((f) => f.kind === 'file' && /^readme\.md$/i.test(f.name))?.name;
      if (readmeName) entries.add(join(e.path, readmeName));
    }
  }

  // The same task may be linked as README.md and found as readme.md; keep one.
  const seen = new Set();
  const unique = [...entries].filter((p) => {
    const key = p.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });

  const loaded = await Promise.all(
    unique.map(async (p) => {
      try {
        return await loadTask(storage, p);
      } catch (e) {
        warnings.push(e instanceof NotFoundError ? `Linked task not found: ${p}` : `Could not read ${p}: ${/** @type {Error} */ (e).message}`);
        return null;
      }
    }),
  );

  const workflow = workflowFrom(fm?.fields);
  const tasks = /** @type {import('./tasks.js').Task[]} */ (loaded.filter(Boolean));
  for (const t of tasks) if (!t.fields.get('status')) t.status = workflow.initial;
  const strays = [...new Set(tasks.map((t) => t.status).filter((s) => !workflow.statuses.includes(s)))];
  if (strays.length) warnings.push(`Tasks use statuses this project does not list: ${strays.join(', ')}. Move them under Settings.`);
  const strayPriorities = [...new Set(tasks.map((t) => t.priority).filter((x) => x && !workflow.priorities.includes(x)))];
  if (strayPriorities.length) warnings.push(`Tasks use priorities this project does not list: ${strayPriorities.join(', ')}. Move them under Settings.`);
  const labels = [...new Set([...splitList(fm?.fields.get('labels')), ...tasks.flatMap((t) => t.tags).sort()])];
  const milestones = milestonesFrom(fm?.fields);
  const rewards = readme ? milestoneRewards(readme.text) : new Map();
  for (const m of milestones) if (rewards.has(m.name)) m.reward = rewards.get(m.name);
  for (const name of [...new Set(tasks.map((t) => t.milestone).filter(Boolean))].sort()) {
    if (!milestones.some((m) => m.name === name)) milestones.push({ name, due: '', listed: false });
  }

  const epics = epicsFrom(fm?.fields);
  for (const name of [...new Set(tasks.map((t) => t.epic).filter(Boolean))].sort()) {
    if (!epics.some((e) => e.name === name)) epics.push({ name, listed: false });
  }

  const project = {
    path,
    readmePath,
    readme,
    title: (fm && getTitle(fm.body)) || basename(path) || 'Workspace',
    status: fm?.fields.get('status') || 'active',
    workflow,
    labels,
    milestones,
    epics,
    parent: (fm?.fields.get('parent') || '').trim().replace(/^\/+|\/+$/g, ''),
    value: scale(fm?.fields.get('value')),
    confidence: scale(fm?.fields.get('confidence')),
    reward: (fm?.fields.get('reward') || '').trim(),
    goalLog: readme ? goalLog(readme.text) : [],
    files: readme ? sectionLinks(readme.text, 'Files').map((l) => ({ text: l.text, href: l.href, path: resolveRelative(readmePath, l.href) })) : [],
    tasks: tasks.sort(taskComparator(workflow)),
    warnings,
  };
  linkRelations([project]);
  return project;
}

/**
 * @param {import('./storage/storage.js').Storage} storage
 * @returns {Promise<Workspace>}
 */
async function loadWorkspace(storage) {
  const rootListing = await tryList(storage, '');
  const { file: readme } = await readReadme(storage, '', rootListing || undefined);
  const warnings = [];
  /** @type {Set<string>} */
  const folders = new Set();

  if (readme) {
    for (const link of sectionLinks(readme.text, 'Projects')) {
      const f = linkedFolder('README.md', link.href);
      if (f) folders.add(f);
    }
  } else if (!storage.canList) {
    warnings.push('No README.md with a “## Projects” list at the workspace root, so no projects can be found over plain HTTP.');
  }

  for (const e of rootListing || []) {
    if (e.kind !== 'dir' || e.name.startsWith('.') || e.name.startsWith('_') || folders.has(e.path)) continue;
    const inner = await tryList(storage, e.path);
    const hasTasks = inner?.some((f) => f.kind === 'dir' && f.name === 'tasks');
    let isProject = !!hasTasks;
    if (!isProject && inner?.some((f) => /^readme\.md$/i.test(f.name))) {
      const r = await readReadme(storage, e.path, inner);
      isProject = !!r.file && parseFrontmatter(r.file.text).fields.get('type') === 'project';
    }
    if (isProject) folders.add(e.path);
  }

  // A server started with --project refuses the other projects the root README links to: leave them out.
  const load = (/** @type {string[]} */ paths) => Promise.all(
    paths.map((f) =>
      loadProject(storage, f).catch((e) => {
        if (e instanceof ForbiddenError) return null;
        throw e;
      }),
    ),
  );
  /** @type {Project[]} */
  const projects = [];
  /** @type {Map<string, string[]>} */
  const listers = new Map();
  // Sub-projects a project README lists, wherever their folders are, at any depth.
  for (let batch = [...folders]; batch.length;) {
    const loaded = /** @type {Project[]} */ ((await load(batch)).filter(Boolean));
    projects.push(...loaded);
    batch = [];
    for (const p of loaded) {
      for (const f of subProjectFolders(p)) {
        if (!listers.has(f)) listers.set(f, []);
        /** @type {string[]} */ (listers.get(f)).push(p.path);
        if (!folders.has(f)) {
          folders.add(f);
          batch.push(f);
        }
      }
    }
  }
  // Parent: the README's `parent`, else the first project listing it that does not sit below it.
  const parents = new Map(projects.filter((p) => p.parent).map((p) => [p.path, p.parent]));
  for (const p of projects) {
    p.listedBy = (listers.get(p.path) || []).slice().sort();
    if (p.parent) continue;
    for (const lister of p.listedBy) {
      const seen = new Set([p.path]);
      let up = lister;
      while (up && !seen.has(up)) {
        seen.add(up);
        up = parents.get(up) || '';
      }
      if (up !== p.path) {
        p.parent = lister;
        parents.set(p.path, lister);
        break;
      }
    }
  }
  for (const p of projects) {
    if (!p.readme && !p.tasks.length) warnings.push(`Linked project has no README.md or tasks: ${p.path}`);
  }
  linkRelations(projects);
  linkInheritance(projects);
  projects.sort((a, b) => Number(a.status === 'archived') - Number(b.status === 'archived') || a.title.localeCompare(b.title));
  return {
    readme,
    title: (readme && getTitle(parseFrontmatter(readme.text).body)) || 'Taski',
    projects,
    warnings,
  };
}

/**
 * Create a project folder with a README and an empty `tasks/` folder, and link it from the
 * workspace README, or for a sub-project from its parent's README (`## Sub-projects`).
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Workspace} workspace
 * @param {string} title
 * @param {string} [parent]  Folder of the project this one is a sub-project of.
 */
async function createProject(storage, workspace, title, parent = '') {
  const base = slugify(title);
  let slug = base;
  const taken = new Set(workspace.projects.map((p) => p.path));
  for (let n = 2; taken.has(slug) || (await tryRead(storage, join(slug, 'README.md'))); n++) slug = `${base}-${n}`;
  await storage.mkdir(join(slug, 'tasks'));
  const readmePath = join(slug, 'README.md');
  const text = ['---', 'type: project', 'status: active', '---', '', `# ${title}`, '', '## Tasks', '', ''].join('\n');
  await storage.write(readmePath, text, { create: true });
  const owner = parent ? workspace.projects.find((p) => p.path === parent) : null;
  if (owner) {
    await listSubProject(storage, owner, slug, title);
    return slug;
  }

  const link = `- [${title.replace(/[[\]]/g, '')}](${relativeLink('README.md', slug)}/)`;
  if (workspace.readme) {
    await storage.write('README.md', appendToSection(workspace.readme.text, 'Projects', link), { rev: workspace.readme.rev });
  } else {
    await storage.write('README.md', ['---', 'type: workspace', '---', '', '# Taski', '', '## Projects', '', link, ''].join('\n'), { create: true });
  }
  return slug;
}

/**
 * Goal log lines for a change of README fields: a line per changed value, confidence, reward or milestone date
 * (`MVP due: 2026-12-14 → 2027-01-16`), all with the same note. A check-in with nothing changed is one
 * `check-in` line naming the goal fields it confirmed. The Python twin is McpServer.tool_set_goal.
 * @param {Map<string, string>} before  README frontmatter now.
 * @param {Record<string, string>} fields  The new values (only the keys being set).
 * @param {{note?: string, checkIn?: boolean, day?: string}} [opts]
 */
function goalLogLines(before, fields, { note = '', checkIn = false, day = today() } = {}) {
  const lines = [];
  const confirmed = [];
  for (const key of ['value', 'confidence', 'reward']) {
    if (!(key in fields)) continue;
    const norm = (/** @type {string | undefined} */ v) => (key === 'reward' ? (v || '').trim() : String(scale(v) || ''));
    const from = norm(before.get(key));
    const to = norm(fields[key]);
    if (from === to) confirmed.push(`${key} ${to || 'unset'}`);
    else lines.push(goalLogLine({ date: day, field: key, from, to, note }));
  }
  if ('milestones' in fields) {
    const was = new Map(milestonesFrom(before).map((m) => [m.name, m.due]));
    for (const m of milestonesFrom(new Map([['milestones', fields.milestones]]))) {
      if (was.has(m.name) && was.get(m.name) !== m.due) lines.push(goalLogLine({ date: day, field: `${m.name} due`, from: was.get(m.name), to: m.due, note }));
    }
  }
  if (!lines.length && checkIn) {
    const check = [confirmed.length ? `confirmed ${confirmed.join(', ')}` : '', note.trim()].filter(Boolean).join('; ');
    lines.push(goalLogLine({ date: day, field: 'check-in', note: check }));
  }
  return lines;
}

/**
 * Add a link to `folder` to a project README's sub-project list: its `## Projects` section when it
 * has one, else `## Sub-projects`. The link is relative to the README.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Project} owner
 * @param {string} folder
 * @param {string} title
 */
async function listSubProject(storage, owner, folder, title) {
  const text = owner.readme
    ? owner.readme.text
    : ['---', 'type: project', 'status: active', '---', '', `# ${owner.title}`, ''].join('\n');
  const heading = owner.readme && sectionLinks(owner.readme.text, 'Projects').length ? 'Projects' : 'Sub-projects';
  const link = `- [${title.replace(/[[\]]/g, '')}](${relativeLink(owner.readmePath, folder)}/)`;
  await storage.write(owner.readmePath, appendToSection(text, heading, link), owner.readme ? { rev: owner.readme.rev } : { create: true });
}

/**
 * Move a project under another one, or (`parent` empty) to the top: drop it from the sub-project lists
 * of the projects that list it, and add it to the new parent's. A project in a nested folder that ends up
 * at the top is linked from the workspace README, so it is still found. Its own README is not touched.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Workspace} workspace
 * @param {Project} project
 * @param {string} parent
 */
async function relinkSubProject(storage, workspace, project, parent) {
  const listedBy = project.listedBy || [];
  for (const owner of workspace.projects.filter((p) => listedBy.includes(p.path) && p.path !== parent)) {
    if (!owner.readme) continue;
    const picks = (/** @type {string} */ item) => {
      const m = /\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(item);
      return !!m && linkedFolder(owner.readmePath, m[1]) === project.path;
    };
    let text = owner.readme.text;
    for (const heading of SUB_PROJECT_HEADINGS) text = removeSectionItems(text, heading, picks);
    if (text !== owner.readme.text) await storage.write(owner.readmePath, text, { rev: owner.readme.rev });
  }
  const target = parent ? workspace.projects.find((p) => p.path === parent) : null;
  if (target && !listedBy.includes(parent)) await listSubProject(storage, target, project.path, project.title);
  if (!parent && project.path.includes('/')) {
    const root = workspace.readme;
    const linked = root && sectionLinks(root.text, 'Projects').some((l) => linkedFolder('README.md', l.href) === project.path);
    const link = `- [${project.title.replace(/[[\]]/g, '')}](${relativeLink('README.md', project.path)}/)`;
    if (root && !linked) await storage.write('README.md', appendToSection(root.text, 'Projects', link), { rev: root.rev });
    if (!root) await storage.write('README.md', ['---', 'type: workspace', '---', '', '# Taski', '', '## Projects', '', link, ''].join('\n'), { create: true });
  }
}

/**
 * Set fields in the project README (an empty value removes the field),
 * creating the README if the project has none yet. One write for all fields.
 * Changes to the goal (value, confidence, reward, milestone dates) are also written to its
 * `## Goal log`, with `note`; `checkIn` logs a check-in even when nothing changed.
 * With `workspace`, a new `parent` also moves the project in the sub-project lists (see relinkSubProject);
 * the README's own `parent` field is then only kept in step where it already has one.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Project} project
 * @param {Record<string, string>} fields
 * @param {{note?: string, checkIn?: boolean, workspace?: Workspace}} [opts]
 */
async function setProjectFields(storage, project, fields, opts = {}) {
  const { workspace } = opts;
  if (workspace && 'parent' in fields) {
    const { parent: wanted, ...rest } = fields;
    const parent = wanted.trim().replace(/^\/+|\/+$/g, '');
    const hasField = !!project.readme && parseFrontmatter(project.readme.text).fields.has('parent');
    if (parent === project.parent) {
      await setProjectFields(storage, project, rest, { ...opts, workspace: undefined });
      return;
    }
    await setProjectFields(storage, project, hasField ? { ...rest, parent } : rest, { ...opts, workspace: undefined });
    await relinkSubProject(storage, workspace, project, parent);
    return;
  }
  let text = project.readme
    ? project.readme.text
    : ['---', 'type: project', 'status: active', '---', '', `# ${project.title}`, '', '## Tasks', ''].join('\n');
  const before = parseFrontmatter(text).fields;
  for (const [key, value] of Object.entries(fields)) text = setField(text, key, value.trim() ? value.trim() : null);
  for (const line of goalLogLines(before, fields, opts)) text = appendToSection(text, 'Goal log', line);
  if (project.readme && text === project.readme.text) return;
  await storage.write(project.readmePath, text, project.readme ? { rev: project.readme.rev } : { create: true });
}

/**
 * Sub-projects: projects whose README names this one in `parent`. A parent that
 * is missing, is the project itself or would make a cycle is ignored, so every
 * project still shows up somewhere.
 * @param {Project[]} projects
 * @returns {{roots: Project[], children: (p: Project) => Project[], parentOf: (p: Project) => Project | null}}
 */
function projectTree(projects) {
  const byPath = new Map(projects.map((p) => [p.path, p]));
  /** @type {Map<Project, Project | null>} */
  const parents = new Map();
  for (const p of projects) {
    let parent = p.parent && p.parent !== p.path ? byPath.get(p.parent) || null : null;
    for (let up = parent, steps = 0; up; up = parents.get(up) ?? byPath.get(up.parent) ?? null, steps++) {
      if (up === p || steps > projects.length) { parent = null; break; }
    }
    parents.set(p, parent);
  }
  return {
    roots: projects.filter((p) => !parents.get(p)),
    children: (p) => projects.filter((c) => parents.get(c) === p),
    parentOf: (p) => parents.get(p) || null,
  };
}

/**
 * Milestones and epics reach down the project tree: a task in a sub-project may use a name its
 * own project does not list when an ancestor does (nearest list wins). Fills `inherited` on every
 * project, and `sub` on the ancestors: the sub-project tasks whose name resolves to them.
 * @param {Project[]} projects
 */
function linkInheritance(projects) {
  const tree = projectTree(projects);
  const KEYS = /** @type {const} */ (['milestone', 'epic']);
  /** @type {Map<Project, {milestone: Set<string>, epic: Set<string>}>} */
  const declared = new Map();
  for (const p of projects) {
    declared.set(p, { milestone: new Set(p.milestones.filter((m) => m.listed).map((m) => m.name)), epic: new Set(p.epics.filter((e) => e.listed).map((e) => e.name)) });
    p.inherited = { milestones: [], epics: [] };
    p.sub = { milestone: new Map(), epic: new Map() };
  }
  for (const p of projects) {
    const have = { milestone: new Set(declared.get(p)?.milestone), epic: new Set(declared.get(p)?.epic) };
    for (let a = tree.parentOf(p); a; a = tree.parentOf(a)) {
      for (const m of a.milestones) if (m.listed && !have.milestone.has(m.name)) { have.milestone.add(m.name); p.inherited.milestones.push({ ...m, from: a.path }); }
      for (const e of a.epics) if (e.listed && !have.epic.has(e.name)) { have.epic.add(e.name); p.inherited.epics.push({ ...e, from: a.path }); }
    }
    // A name tasks use that an ancestor lists is not "used but not listed".
    p.milestones = p.milestones.filter((m) => m.listed || !have.milestone.has(m.name));
    p.epics = p.epics.filter((e) => e.listed || !have.epic.has(e.name));
  }
  for (const d of projects) {
    for (const task of d.tasks) {
      for (const key of KEYS) {
        const name = task[key];
        if (!name) continue;
        /** @type {Project[]} */
        const chain = [];
        let owner = null;
        for (let q = /** @type {Project | null} */ (d); q; q = tree.parentOf(q)) {
          if (declared.get(q)?.[key].has(name)) { owner = q; break; }
          chain.push(q);
        }
        if (!owner || owner === d) continue;
        // The declaring project and every project between it and the task's own.
        for (const q of [...chain.slice(1), owner]) {
          const map = /** @type {NonNullable<Project['sub']>} */ (q.sub)[key];
          if (!map.has(name)) map.set(name, []);
          /** @type {SubTask[]} */ (map.get(name)).push({ task, project: d });
        }
      }
    }
  }
}

/** A project's own milestones, then the ones it inherits. @param {Project} p */
const milestonesOf = (p) => [...p.milestones, ...(p.inherited?.milestones || [])];
/** A project's own epics, then the ones it inherits. @param {Project} p */
const epicsOf = (p) => [...p.epics, ...(p.inherited?.epics || [])];

/**
 * The tasks of a milestone or epic as the project sees them: its own, then the sub-projects'
 * whose name resolves here. Each comes with the project it lives in.
 * @param {Project} project
 * @param {'milestone' | 'epic'} key
 * @param {string} name
 * @returns {SubTask[]}
 */
function groupTasks(project, key, name) {
  return [
    ...project.tasks.filter((t) => t[key] === name).map((task) => ({ task, project })),
    ...(project.sub?.[key].get(name) || []),
  ];
}

Taski.projects = { loadProject, loadWorkspace, createProject, setProjectFields, subProjectFolders, linkedFolder, goalLogLines, projectTree, linkInheritance, milestonesOf, epicsOf, groupTasks };
})(window.Taski = window.Taski || {});
