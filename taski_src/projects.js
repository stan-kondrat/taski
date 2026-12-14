// Workspace and project discovery. Manifest links (`## Projects`, `## Tasks`)
// are always followed; adapters that can list folders add what they find.

(function (Taski) {
'use strict';

const { getTitle, parseFrontmatter, removeSectionItems, sectionItems, setField, setSubsectionValue, slugify, subsectionValue } = Taski.markdown;
const { basename, dirname, join, normalize, relativeLink, resolveRelative } = Taski.path;
const { ForbiddenError, NotFoundError } = Taski.storage;
const { addListLink, effortsFrom, linkRelations, listLinks, loadTask, epicsFrom, milestonesFrom, splitList, taskComparator, workflowFrom } = Taski.tasks;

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
 * @property {import('./tasks.js').Workflow} workflow  Task statuses, from `task-statuses-open` and `task-statuses-closed`.
 * @property {string[]} labels    Labels from the README's `task-labels` field, then the ones tasks use.
 * @property {import('./tasks.js').Milestone[]} milestones  From the README's `milestones` field or `## Milestones` list, then the ones tasks use.
 * @property {import('./tasks.js').Epic[]} epics  From the README's `epics` field or `## Epics` list, then the ones tasks use.
 * @property {string} parent       Folder of the parent project: the first project whose README lists this one under
 *   `## Projects` (or its `projects` field); empty for a top-level project.
 * @property {string[]} [listedBy]  Projects whose README lists this one as a sub-project; set by `loadWorkspace`.
 * @property {number} value        How much the result matters, 1 to 5 (README `motivation-importance`), or 0 when not set.
 * @property {number} confidence   How sure you are to reach it, 1 to 5 (README `motivation-confidence`), or 0 when not set.
 * @property {string} reward       What finishing gives you (README `motivation-reward`), or empty.
 * @property {{milestones: (import('./tasks.js').Milestone & {from: string})[], epics: (import('./tasks.js').Epic & {from: string})[]}} [inherited]
 *   Milestones and epics of ancestor projects this project does not declare itself (`from` is the declaring project); set by `linkInheritance`.
 * @property {{milestone: Map<string, SubTask[]>, epic: Map<string, SubTask[]>}} [sub]
 *   Tasks of sub-projects, by milestone or epic name, whose name resolves to a list of this project or one of its sub-projects.
 * @property {import('./tasks.js').RelatedFile[]} files  The README's `files` field or `## Files` links.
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

/**
 * The folders a project README lists as its sub-projects: its `projects` field, else the first link of each
 * list item under `## Projects`, relative to the README or (`/…`) to the workspace root,
 * in any folder. Links into a `tasks/` folder are left out. The Python twin is project_links and project_parents in server.py.
 * @param {Project} project
 * @returns {string[]}
 */
function subProjectFolders(project) {
  if (!project.readme) return [];
  const out = [];
  const fields = parseFrontmatter(project.readme.text).fields;
  if (fields.has('projects')) {
    for (const href of splitList(fields.get('projects'))) {
      const folder = linkedFolder(project.readmePath, href);
      if (folder && folder !== project.path && !folder.split('/').includes('tasks') && !out.includes(folder)) out.push(folder);
    }
    return out;
  }
  for (const item of sectionItems(project.readme.text, 'Projects')) {
    const m = /\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(item);
    const folder = m ? linkedFolder(project.readmePath, m[1]) : null;
    if (folder && folder !== project.path && !folder.split('/').includes('tasks') && !out.includes(folder)) out.push(folder);
  }
  return out;
}

/** A 1 to 5 rating from the frontmatter, or 0 for none or anything else. @param {string | undefined} value */
function scale(value) {
  const n = Number((value || '').trim());
  return Number.isInteger(n) && n >= 1 && n <= 5 ? n : 0;
}

/** The motivation fields: frontmatter key, and the `### Heading` under `## Motivation`. */
const MOTIVATION = { value: ['motivation-importance', 'Importance'], confidence: ['motivation-confidence', 'Confidence'], reward: ['motivation-reward', 'Reward'] };

/**
 * A README's motivation: `motivation-importance`, `motivation-confidence` and `motivation-reward` in the
 * frontmatter, else under `### Importance`, `### Confidence`
 * and `### Reward` in its `## Motivation` section. The frontmatter wins.
 * @param {string} text
 * @returns {{value: number, confidence: number, reward: string}}
 */
function motivationFrom(text) {
  const fields = parseFrontmatter(text).fields;
  const raw = (/** @type {keyof typeof MOTIVATION} */ k) => fields.get(MOTIVATION[k][0]) ?? subsectionValue(text, 'Motivation', MOTIVATION[k][1]);
  return { value: scale(raw('value')), confidence: scale(raw('confidence')), reward: (raw('reward') || '').trim() };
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
  if (readme && fm) {
    for (const link of listLinks(fm.fields, readme.text, 'tasks', 'Tasks')) {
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
  const effortNotes = /** @type {string[]} */ ([]);
  if (fm?.fields.has('task-efforts')) effortsFrom(fm.fields.get('task-efforts'), effortNotes);
  if (effortNotes.length) warnings.push(`Effort sizes: ${effortNotes.join('; ')}. Change them under Settings.`);
  const tasks = /** @type {import('./tasks.js').Task[]} */ (loaded.filter(Boolean));
  for (const t of tasks) if (!t.fields.get('status')) t.status = workflow.initial;
  const strays = [...new Set(tasks.map((t) => t.status).filter((s) => !workflow.statuses.includes(s)))];
  if (strays.length) warnings.push(`Tasks use statuses this project does not list: ${strays.join(', ')}. Move them under Settings.`);
  const strayPriorities = [...new Set(tasks.map((t) => t.priority).filter((x) => x && !workflow.priorities.includes(x)))];
  if (strayPriorities.length) warnings.push(`Tasks use priorities this project does not list: ${strayPriorities.join(', ')}. Move them under Settings.`);
  const labels = [...new Set([...splitList(fm?.fields.get('task-labels')), ...tasks.flatMap((t) => t.tags).sort()])];
  const milestones = milestonesFrom(fm?.fields, readme?.text || '');
  for (const name of [...new Set(tasks.map((t) => t.milestone).filter(Boolean))].sort()) {
    if (!milestones.some((m) => m.name === name)) milestones.push({ name, due: '', listed: false });
  }

  const epics = epicsFrom(fm?.fields, readme?.text || '');
  const motivation = readme ? motivationFrom(readme.text) : { value: 0, confidence: 0, reward: '' };
  for (const name of [...new Set(tasks.map((t) => t.epic).filter(Boolean))].sort()) {
    if (!epics.some((e) => e.name === name)) epics.push({ name, listed: false });
  }

  const project = {
    path,
    readmePath,
    readme,
    title: (fm && ((fm.fields.get('title') || '').trim() || getTitle(fm.body))) || basename(path) || 'Taski',
    status: fm?.fields.get('status') || 'active',
    workflow,
    labels,
    milestones,
    epics,
    parent: '',
    ...motivation,
    files: readme && fm ? listLinks(fm.fields, readme.text, 'files', 'Files').map((l) => ({ text: l.text, href: l.href, path: resolveRelative(readmePath, l.href) })) : [],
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
    for (const link of listLinks(parseFrontmatter(readme.text).fields, readme.text, 'projects', 'Projects')) {
      const f = linkedFolder('README.md', link.href);
      if (f) folders.add(f);
    }
  } else if (!storage.canList) {
    warnings.push('No README.md with a “## Projects” list at the workspace root, so no projects can be found over plain HTTP.');
  }

  // The root is a project too when it has tasks of its own: a tasks/ folder, or a README that lists tasks. Then the
  // workspace can be any project's folder (`--root` of server.py at a sub-project), and the root is the top-level
  // projects' parent. The Python twin is Workspace.root_is_project.
  const rootIsProject = !!rootListing?.some((e) => e.kind === 'dir' && e.name === 'tasks')
    || (!!readme && listLinks(parseFrontmatter(readme.text).fields, readme.text, 'tasks', 'Tasks').length > 0);
  if (rootIsProject) folders.add('');

  for (const e of rootListing || []) {
    if (e.kind !== 'dir' || e.name.startsWith('.') || e.name.startsWith('_') || e.name === 'tasks' || folders.has(e.path)) continue;
    const inner = await tryList(storage, e.path);
    const hasTasks = inner?.some((f) => f.kind === 'dir' && f.name === 'tasks');
    if (hasTasks) folders.add(e.path);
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
  // Parent: the first project listing it (by folder) that does not sit below it.
  /** @type {Map<string, string>} */
  const parents = new Map();
  for (const p of projects) {
    p.listedBy = (listers.get(p.path) || []).slice().sort();
    if (!p.path) continue; // the root project has no parent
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
 * workspace README, or for a sub-project from its parent's README (`## Projects`).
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
  const text = [`# ${title}`, '', '## Tasks', '', ''].join('\n');
  await storage.write(readmePath, text, { create: true });
  const owner = parent ? workspace.projects.find((p) => p.path === parent) : null;
  if (owner) {
    await listSubProject(storage, owner, slug, title);
    return slug;
  }

  const href = `${relativeLink('README.md', slug)}/`;
  if (workspace.readme) {
    await storage.write('README.md', addListLink(workspace.readme.text, 'projects', 'Projects', href, title), { rev: workspace.readme.rev });
  } else {
    await storage.write('README.md', ['# Taski', '', '## Projects', '', `- [${title.replace(/[[\]]/g, '')}](${href})`, ''].join('\n'), { create: true });
  }
  return slug;
}

/**
 * Add a link to `folder` to a project README's sub-project list: its `projects` field when it has one, else its
 * `## Projects` section. The link is relative to the README.
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Project} owner
 * @param {string} folder
 * @param {string} title
 */
async function listSubProject(storage, owner, folder, title) {
  const text = owner.readme ? owner.readme.text : [`# ${owner.title}`, ''].join('\n');
  const href = `${relativeLink(owner.readmePath, folder)}/`;
  await storage.write(owner.readmePath, addListLink(text, 'projects', 'Projects', href, title), owner.readme ? { rev: owner.readme.rev } : { create: true });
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
    text = removeSectionItems(text, 'Projects', picks);
    const listed = parseFrontmatter(text).fields;
    if (listed.has('projects')) {
      const keep = splitList(listed.get('projects')).filter((href) => linkedFolder(owner.readmePath, href) !== project.path);
      text = setField(text, 'projects', keep.length ? keep.join(', ') : null);
    }
    if (text !== owner.readme.text) await storage.write(owner.readmePath, text, { rev: owner.readme.rev });
  }
  const target = parent ? workspace.projects.find((p) => p.path === parent) : null;
  if (target && !listedBy.includes(parent)) await listSubProject(storage, target, project.path, project.title);
  if (!parent && project.path.includes('/')) {
    const root = workspace.readme;
    const linked = root && listLinks(parseFrontmatter(root.text).fields, root.text, 'projects', 'Projects').some((l) => linkedFolder('README.md', l.href) === project.path);
    const href = `${relativeLink('README.md', project.path)}/`;
    if (root && !linked) await storage.write('README.md', addListLink(root.text, 'projects', 'Projects', href, project.title), { rev: root.rev });
    if (!root) await storage.write('README.md', ['# Taski', '', '## Projects', '', `- [${project.title.replace(/[[\]]/g, '')}](${href})`, ''].join('\n'), { create: true });
  }
}

/**
 * Set fields in the project README (an empty value removes the field),
 * creating the README if the project has none yet. One write for all fields.
 * Keys are README keys (`task-labels`, `motivation-importance`, …). A motivation field the file keeps under
 * `## Motivation` stays there.
 * `parent` (with `workspace`) moves the project in the sub-project lists instead (see relinkSubProject).
 * @param {import('./storage/storage.js').Storage} storage
 * @param {Project} project
 * @param {Record<string, string>} fields
 * @param {{workspace?: Workspace}} [opts]
 */
async function setProjectFields(storage, project, fields, opts = {}) {
  const { workspace } = opts;
  if ('parent' in fields) {
    const { parent: wanted, ...rest } = fields;
    const parent = wanted.trim().replace(/^\/+|\/+$/g, '');
    if (Object.keys(rest).length) await setProjectFields(storage, project, rest, { ...opts, workspace: undefined });
    if (workspace && parent !== project.parent) await relinkSubProject(storage, workspace, project, parent);
    return;
  }
  let text = project.readme ? project.readme.text : [`# ${project.title}`, '', '## Tasks', ''].join('\n');
  for (const [key, raw] of Object.entries(fields)) {
    const value = raw.trim() ? raw.trim() : null;
    const sub = Object.values(MOTIVATION).find(([k]) => k === key)?.[1];
    const inSection = sub && !parseFrontmatter(text).fields.has(key) ? setSubsectionValue(text, 'Motivation', sub, value) : null;
    text = inSection ?? setField(text, key, value);
  }
  if (project.readme && text === project.readme.text) return;
  await storage.write(project.readmePath, text, project.readme ? { rev: project.readme.rev } : { create: true });
}

/**
 * Sub-projects: projects whose `parent` (worked out by loadWorkspace) is this one. A parent that
 * is missing, is the project itself or would make a cycle is ignored, so every
 * project still shows up somewhere.
 * @param {Project[]} projects
 * @returns {{roots: Project[], children: (p: Project) => Project[], parentOf: (p: Project) => Project | null}}
 */
function projectTree(projects) {
  const byPath = new Map(projects.map((p) => [p.path, p]));
  /** @type {Map<Project, Project | null>} */
  const parents = new Map();
  // A project's parent as written: the project that lists it; for a top-level one the root project, when the
  // root is one (its path is ''); the root itself has none.
  const listedParent = (/** @type {Project} */ q) => (!q.path ? null : byPath.get(q.parent && q.parent !== q.path ? q.parent : '') || null);
  for (const p of projects) {
    let parent = listedParent(p);
    for (let up = parent, steps = 0; up; up = parents.get(up) ?? listedParent(up), steps++) {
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

Taski.projects = { loadProject, loadWorkspace, createProject, setProjectFields, subProjectFolders, linkedFolder, motivationFrom, projectTree, linkInheritance, milestonesOf, epicsOf, groupTasks };
})(window.Taski = window.Taski || {});
