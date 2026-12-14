// Entry point: choose storage, load the workspace, route by URL hash.

(function (Taski) {
'use strict';

const { DRIVE_CLIENT_ID, DRIVE_API_KEY, DRIVE_ORIGINS, DRIVE_ROOT, LOCAL_WORKSPACE, DEMO_WORKSPACE, VERSION } = Taski.config;
const { createProject, loadWorkspace, setProjectFields } = Taski.projects;
const { attach, attachPath, canPreview, createNote, fileKind } = Taski.files;
const { driveStorage } = Taski.drive;
const { ensurePermission, filesystemStorage, filesystemSupported, hasPermission, pickFolder, rememberedFolder } = Taski.filesystem;
const { httpStorage } = Taski.http;
const { normalize } = Taski.path;
const { detectPythonServer, pythonStorage } = Taski.python;
const { scopedStorage } = Taski.scoped;
const { supported: pickedSupported, pickedStorage, chooseFolderFiles } = Taski.picked;
const { ConflictError } = Taski.storage;
const { createTask, linkRelations, loadTask, saveTask, setTaskCheck, setTaskField, setTaskStatus, DEFAULT_WORKFLOW } = Taski.tasks;
const { h, applyFolds, initSidebarResize, toggleFold } = Taski.dom;
const hashLink = Taski.hashlink;
const { NO_MILESTONE, fileHref, fileView, isOpen, milestoneProgress, overviewView, projectFromUrl, projectHref, projectView, setUrlProjects, taskHref, taskView, urlPrefix } = Taski.views;

const main = /** @type {HTMLElement} */ (document.getElementById('main'));
const sidebar = /** @type {HTMLElement} */ (document.getElementById('sidebar'));
const sourceLabel = /** @type {HTMLElement} */ (document.getElementById('source'));
const toast = /** @type {HTMLElement} */ (document.getElementById('toast'));

/** Opened as a downloaded file: no server to probe, and Google sign-in is unavailable. */
const fromDisk = location.protocol === 'file:';
const ONLINE_APP = 'https://stan-kondrat.github.io/taski/app/';

/** @type {import('./storage/storage.js').Storage | null} */
let storage = null;
/** @type {import('./projects.js').Workspace | null} */
let workspace = null;
let editing = false;
/** Open the next page in the editor, e.g. a note that was just created. */
let editNext = false;
/** @type {Map<string, import('./ui/views.js').ListUi>} */
const listUi = new Map();
/** @param {string} path */
function uiFor(path) {
  if (!listUi.has(path)) listUi.set(path, { filter: 'open', query: '', labels: [], milestone: '', layout: 'list' });
  return /** @type {import('./ui/views.js').ListUi} */ (listUi.get(path));
}

// ---- settings kept in this browser only ----

const PREFS_KEY = 'taski.source';
/** @returns {{kind?: string, url?: string, clientId?: string, apiKey?: string, fullAccess?: boolean, root?: string}} */
function prefs() {
  try {
    return JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
  } catch {
    return {};
  }
}
/** @param {object} p */
function savePrefs(p) {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify({ ...prefs(), ...p }));
  } catch {
    // private mode: nothing remembered
  }
}

// ---- feedback ----

let toastTimer = 0;
/**
 * @param {string} message
 * @param {'info' | 'error'} [kind]
 */
function notify(message, kind = 'info') {
  toast.textContent = message;
  toast.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => (toast.className = 'toast'), kind === 'error' ? 6000 : 2500);
}

/** @param {unknown} e */
function showError(e) {
  console.error(e);
  const err = /** @type {Error} */ (e);
  if (err instanceof ConflictError) {
    notify(editing ? `${err.message} Copy your edits before refreshing.` : err.message, 'error');
    if (!editing) refresh();
  } else {
    notify(err.message || String(e), 'error');
  }
}

// ---- storage selection ----

/**
 * Where the open workspace came from, as URL parameters (see STORAGE_PARAM below).
 * @typedef {Object} Link
 * @property {'http' | 'server' | 'folder' | 'files' | 'drive'} storage
 * @property {string} [path]   Left out when it is the default.
 */

/**
 * Put storage=…&path=…&project=… after the #/route, so reloading or bookmarking the
 * page reopens the same storage. Only the hash is used: it is never sent to the web
 * server. Older links with ?storage=…&path=… in the query are moved there.
 * @param {Link} link
 */
function setUrlParams(link) {
  session = { storage: link.storage, path: link.path || '', project: focusProject ? urlPrefix(focusProject) : '' };
  const params = new URLSearchParams(location.search);
  for (const k of hashLink.SESSION_KEYS) params.delete(k);
  const query = params.toString();
  const hash = hashLink.apply(location.hash, session);
  try {
    history.replaceState(null, '', `${location.pathname}${query ? `?${query}` : ''}${hash}`);
  } catch {
    // Some browsers refuse to rewrite file:// addresses; the URL just stays as it was.
  }
}

/**
 * The open workspace as hash parameters; null until one is connected.
 * @type {Record<string, string> | null}
 */
let session = null;
/** Show only this project (`project=` in the address); '' shows all. */
let focusProject = '';

/**
 * @param {import('./storage/storage.js').Storage} s
 * @param {Link} link  How to reopen it; written to the URL.
 */
async function connect(s, link) {
  storage = s;
  setUrlParams(link);
  sourceLabel.textContent = `${s.label}${s.canWrite ? '' : ' · read-only'}`;
  document.body.classList.add('connected');
  document.body.classList.toggle('can-grant', !!s.grantAccess);
  await refresh();
}

/**
 * Address parameters, after the #: `taski.html#/?storage=server&path=work&project=app&tab=files`
 * (`?storage=…` in the query still works):
 *
 *   storage  path
 *   http     workspace URL, absolute or relative to this page (default ./taski-demo/)
 *   server   folder inside server.py's --root (default: the root)
 *   folder   folder inside the folder you pick on this computer (default: that folder)
 *   files    same, read-only, for browsers that can't edit folders (Safari, Firefox)
 *   drive    folder in My Drive (default: taski)
 *
 *   project  show only this project, e.g. `jsbedded` (a sub-project with its parents: `getpropertydone/product`); without it, all projects
 *   tab      tab of the open project or task (tasks, files, settings, about)
 *   scope    `own`: a project with sub-projects lists only its own tasks (default: its sub-projects' too)
 *
 * `http` and `server` open right away. `folder`, `files` and `drive` need a click, so the
 * start screen opens with that choice first and the path filled in; a folder
 * that already has permission opens right away.
 */
const STORAGE_PARAM = /** @type {Record<string, 'http' | 'python' | 'filesystem' | 'picked' | 'drive'>} */ ({
  http: 'http', web: 'http',
  server: 'python', python: 'python',
  folder: 'filesystem', filesystem: 'filesystem',
  files: 'picked', picked: 'picked',
  drive: 'drive',
});

/**
 * @typedef {Object} StartRequest
 * @property {'http' | 'python' | 'filesystem' | 'picked' | 'drive' | null} kind
 * @property {string} path
 * @property {string} project
 */

/** @returns {StartRequest} The hash wins over the query. */
function startRequest() {
  const fromHash = hashLink.parse(location.hash).params;
  const fromQuery = new URLSearchParams(location.search);
  const get = (/** @type {string} */ key) => (fromHash.get(key) ?? fromQuery.get(key) ?? '').trim();
  const name = get('storage').toLowerCase();
  const kind = STORAGE_PARAM[name] || null;
  if (name && !kind) notify(`Unknown storage “${name}”. Use http, server, folder, files or drive.`, 'error');
  return { kind, path: get('path'), project: get('project') };
}

/** Choose storage without user input where possible; otherwise show the picker. */
async function start() {
  const want = startRequest();
  focusProject = want.project;
  try {
    if (want.kind === 'http') return await connect(httpStorage(want.path || LOCAL_WORKSPACE), { storage: 'http', path: want.path });
    if (want.kind === 'python') {
      if (!(await detectPythonServer())) throw new Error('This page is not served by server.py, so storage=server is not available.');
      return await connect(scopedStorage(pythonStorage(), want.path), { storage: 'server', path: want.path });
    }
    if (want.kind === 'filesystem') {
      const remembered = filesystemSupported ? await rememberedFolder() : null;
      if (remembered && (await hasPermission(remembered))) return await connect(scopedStorage(filesystemStorage(remembered), want.path), { storage: 'folder', path: want.path });
    }
    if (!want.kind && !fromDisk) {
      if (await detectPythonServer()) return await connect(pythonStorage(), { storage: 'server' });
      const probe = await fetch(new URL('README.md', new URL(LOCAL_WORKSPACE, location.href)), { cache: 'no-store' }).catch(() => null);
      if (probe?.ok) return await connect(httpStorage(LOCAL_WORKSPACE), { storage: 'http' });
    }
  } catch (e) {
    showError(e);
  }
  showPicker(want);
}

/**
 * @typedef {Object} PageContext
 * @property {'disk' | 'local' | 'web'} opened  file://, this computer (localhost), or a website
 * @property {boolean} server         served by server.py
 * @property {boolean} folderAccess   can read and write a local folder (File System Access API)
 * @property {boolean} folderPick     can read a picked folder (<input webkitdirectory>)
 */

/** Work out what this page can do, from how it was opened and what the browser supports. */
async function pageContext() {
  const host = location.hostname;
  const local = host === 'localhost' || host === '127.0.0.1' || host === '[::1]' || host.endsWith('.localhost');
  return {
    opened: fromDisk ? 'disk' : local ? 'local' : 'web',
    server: !fromDisk && (await detectPythonServer()),
    folderAccess: filesystemSupported && window.isSecureContext,
    folderPick: pickedSupported,
  };
}

/** @param {PageContext} ctx */
function describeContext(ctx) {
  if (ctx.opened === 'disk') return 'You opened Taski as a file on this computer (file://).';
  if (ctx.server) return 'Taski is served by server.py on this computer.';
  if (ctx.opened === 'local') return `Taski is served from this computer (${location.host}) by a web server. “Web folder” can read Markdown files it serves, read-only.`;
  return `Taski is served from ${location.host}.`;
}

/** Fresh nodes each call: a DOM node can only sit in one place. */
const serverHowto = () => ['run ', h('code', null, 'python3 server.py'), ' in the Taski folder and open ', h('code', null, 'http://127.0.0.1:8000/taski.html')];
const staticHowto = () => ['serve the Taski folder with any static web server, for example ', h('code', null, 'python3 -m http.server 8000'), ', and open ', h('code', null, 'http://localhost:8000/taski.html')];

/** @param {StartRequest} [want]  Choice and path from the URL, if any. */
async function showPicker(want = { kind: null, path: '', project: '' }) {
  document.body.classList.remove('connected', 'can-grant');
  sourceLabel.textContent = '';
  sidebar.replaceChildren();
  main.replaceChildren(h('p.muted.loading', null, 'Checking what this page can do…'));
  const ctx = await pageContext();
  const p = prefs();
  const remembered = ctx.folderAccess ? await rememberedFolder() : null;

  /**
   * @param {() => Promise<import('./storage/storage.js').Storage | null>} make  null = cancelled
   * @param {() => Link} link  Read after `make`, so it sees the values the user entered.
   */
  const run = (make, link) => async (/** @type {Event} */ e) => {
    e.preventDefault();
    const btn = /** @type {HTMLElement} */ (e.currentTarget);
    btn.closest('.choice')?.classList.add('busy');
    try {
      const s = await make();
      if (s) await connect(s, link());
    } catch (err) {
      if (/** @type {Error} */ (err).name !== 'AbortError') showError(err);
    } finally {
      btn.closest('.choice')?.classList.remove('busy');
    }
  };

  // A path from the URL (?storage=…&path=…) applies to the matching option.
  const fromUrl = (/** @type {string} */ kind) => (want.kind === kind && want.path) || '';
  const subfolderNote = (/** @type {string} */ sub) => (sub ? h('p.muted', null, 'Opens the subfolder ', h('code', null, sub), ' inside it.') : null);

  /**
   * @typedef {Object} Option
   * @property {string} key
   * @property {string} title
   * @property {HTMLElement | null} card      Shown when the option works here.
   * @property {import('./ui/dom.js').Child} [why]  Why not, and what to do instead.
   */
  /** @type {Option[]} */
  const options = [];

  // Local server: read and write through server.py.
  options.push({
    key: 'python',
    title: 'Local server (server.py)',
    card: ctx.server
      ? h('div.choice', null,
          h('h2', null, 'Local server'),
          h('p.muted', null, 'Read and write the folder server.py serves. Any browser, works offline.'),
          subfolderNote(fromUrl('python')),
          h('button.primary', { type: 'button', onclick: run(async () => scopedStorage(pythonStorage(), fromUrl('python')), () => ({ storage: 'server', path: fromUrl('python') })) }, 'Open'))
      : null,
    why: ['This page isn’t served by server.py. To read and write files in any browser, ', ...serverHowto(), '.'],
  });

  // Any static web server: only a hint when opened from disk, where fetching neighbouring files is blocked.
  options.push({
    key: 'static',
    title: 'Files next to this page (read-only, always current)',
    card: null,
    why: ctx.opened === 'disk'
      ? ['A page opened from disk can’t read the files next to it. To view them in any browser, ', ...staticHowto(), '. Taski then reads them read-only and picks up every change on refresh.']
      : null,
  });

  // Folder on this computer, read and write (Chromium).
  const sub = fromUrl('filesystem');
  options.push({
    key: 'filesystem',
    title: 'Folder on this computer (read and write)',
    card: ctx.folderAccess
      ? h('div.choice', null,
          h('h2', null, 'Folder on this computer'),
          h('p.muted', null, 'Read and write Markdown files directly on disk. Works offline.'),
          subfolderNote(sub),
          remembered
            ? h('button.primary', { type: 'button', onclick: run(async () => {
                if (!(await ensurePermission(remembered))) throw new Error('Permission to the folder was not granted.');
                savePrefs({ kind: 'filesystem' });
                return scopedStorage(filesystemStorage(remembered), sub);
              }, () => ({ storage: 'folder', path: sub })) }, `Reopen “${remembered.name}”`)
            : null,
          h(remembered ? 'button' : 'button.primary', { type: 'button', onclick: run(async () => {
            savePrefs({ kind: 'filesystem' });
            return scopedStorage(filesystemStorage(await pickFolder()), sub);
          }, () => ({ storage: 'folder', path: sub })) }, 'Choose folder…'))
      : null,
    why: filesystemSupported
      ? 'Editing a local folder needs a secure page: https:// or localhost.'
      : ['This browser can’t edit local folders; that works in Chrome, Edge, Arc and Brave. Here you can open a folder read-only, or ', ...serverHowto(), ' to edit.'],
  });

  // Folder on this computer, read-only (every browser). Redundant where editing works.
  const pickedSub = fromUrl('picked');
  options.push({
    key: 'picked',
    title: 'Folder on this computer (read-only)',
    card: ctx.folderPick && (!ctx.folderAccess || want.kind === 'picked')
      ? h('div.choice', null,
          h('h2', null, ctx.folderAccess ? 'Folder, read-only' : 'Folder on this computer'),
          h('p.muted', null, 'Read-only. Pick a folder to view its Markdown files. Your browser may call this “upload”, but nothing leaves this computer.'),
          subfolderNote(pickedSub),
          h('button.primary', { type: 'button', onclick: async (/** @type {Event} */ e) => {
            // Not run(): the card must stay clickable while the dialog is open,
            // because some browsers never tell us it was cancelled.
            const card = /** @type {HTMLElement} */ (e.currentTarget).closest('.choice');
            const files = await chooseFolderFiles();
            if (!files) return;
            card?.classList.add('busy');
            try {
              savePrefs({ kind: 'picked' });
              await connect(scopedStorage(pickedStorage(files), pickedSub), { storage: 'files', path: pickedSub });
            } catch (err) {
              showError(err);
            } finally {
              card?.classList.remove('busy');
            }
          } }, 'Choose folder…'))
      : null,
    why: ctx.folderPick ? null : 'This browser can’t pick folders.',
  });

  // Google Drive: needs a web origin for sign-in, and the built-in client ID
  // only works on the origins registered for it in Google Cloud.
  const builtInWorksHere = !!DRIVE_CLIENT_ID && DRIVE_ORIGINS.includes(location.origin);
  const ownId = p.clientId && p.clientId !== DRIVE_CLIENT_ID ? p.clientId : '';
  const clientId = /** @type {HTMLInputElement} */ (h('input', { type: 'text', value: ownId, placeholder: '1234-abc.apps.googleusercontent.com', required: !builtInWorksHere }));
  const fullAccess = /** @type {HTMLInputElement} */ (h('input', { type: 'checkbox', checked: ownId ? p.fullAccess !== false : true }));
  const apiKey = /** @type {HTMLInputElement} */ (h('input', { type: 'text', value: ownId ? p.apiKey || '' : '', placeholder: 'AIza…' }));
  const apiKeyLabel = h('label', null, 'API key, for “Add from Drive”', apiKey);
  const showApiKey = () => { apiKeyLabel.hidden = fullAccess.checked; };
  fullAccess.addEventListener('change', showApiKey);
  showApiKey();
  const ownIdBox = h('details.own-id', { open: !!ownId || !builtInWorksHere },
    h('summary', null, 'Use your own client ID'),
    h('label', null, 'OAuth client ID', clientId),
    h('label.check', null, fullAccess, h('span', null, 'See every file in the folder (full ', h('code', null, 'drive'), ' scope; fine for your own client in testing mode)')),
    apiKeyLabel,
    h('p.muted.small', null, 'Create one in Google Cloud (type “Web application”) with ', h('code', null, location.origin), ' as an authorized JavaScript origin. ',
      h('a', { href: 'https://github.com/stan-kondrat/taski#google-drive-setup', target: '_blank', rel: 'noopener' }, 'How to'), '.'));
  const originNote = builtInWorksHere || !DRIVE_CLIENT_ID ? null
    : h('p.note', null, 'Taski’s built-in Google sign-in works only on ', DRIVE_ORIGINS.map((o, i) => [i ? ', ' : '', h('code', null, o)]), `. On ${location.origin} you need your own client ID.`);
  const driveRoot = /** @type {HTMLInputElement} */ (h('input', { type: 'text', value: fromUrl('drive') || p.root || DRIVE_ROOT, required: true }));
  options.push({
    key: 'drive',
    title: 'Google Drive',
    card: ctx.opened !== 'disk'
      ? h('form.choice', {
          onsubmit: run(async () => {
            const own = clientId.value.trim();
            const id = own || (builtInWorksHere ? DRIVE_CLIENT_ID : '');
            if (!id) throw new Error('Enter your own OAuth client ID to use Google Drive on this address.');
            // Taski's own client is published with `drive.file`; your own client
            // can ask for the whole Drive while it stays in testing mode.
            const full = !!own && fullAccess.checked;
            const key = own ? apiKey.value.trim() : DRIVE_API_KEY;
            savePrefs({ kind: 'drive', clientId: own, apiKey: own ? key : '', fullAccess: full, root: driveRoot.value.trim() });
            return driveStorage(id, driveRoot.value.trim(), { fullAccess: full, apiKey: key });
          }, () => ({ storage: 'drive', path: driveRoot.value.trim() === DRIVE_ROOT ? '' : driveRoot.value.trim() })),
        },
        h('h2', null, 'Google Drive'),
        h('p.muted', null, 'Read and write Markdown files in a folder of your Drive. With Taski’s sign-in, Taski sees only the files it creates, plus existing ones you add with “Add from Drive”. With your own client ID it can see every file.'),
        originNote,
        h('label', null, 'Folder in My Drive', driveRoot),
        ownIdBox,
        h('button.primary', { type: 'submit' }, 'Connect Google Drive'))
      : null,
    why: ['Google sign-in needs a web address, not a file opened from disk. ', h('a', { href: ONLINE_APP }, 'Open the online app'), ' to use Drive.'],
  });

  // Web folder: any http(s) address, also from disk.
  // Only web addresses can be read as a web folder, so skip file:// defaults.
  const webOnly = (/** @type {string | undefined} */ u) => (u && /^https?:/i.test(u) ? u : '');
  const demoUrl = webOnly(new URL(DEMO_WORKSPACE, location.href).href);
  const url = /** @type {HTMLInputElement} */ (h('input', { type: 'url', value: webOnly(p.url) || demoUrl, placeholder: 'https://example.com/taski/', required: true }));
  options.push({
    key: 'http',
    title: 'Web folder',
    card: h('form.choice', {
      onsubmit: run(async () => {
        savePrefs({ kind: 'http', url: url.value.trim() });
        return httpStorage(url.value.trim());
      }, () => {
        // The workspace next to the page is the default, so it needs no path.
        const value = url.value.trim();
        return { storage: 'http', path: value === new URL(LOCAL_WORKSPACE, location.href).href ? '' : value };
      }),
    },
    h('h2', null, 'Web folder'),
    h('p.muted', null, 'Read-only, from an http(s):// address. The folder needs a README.md listing its projects.', demoUrl ? ' Filled in with the demo to try.' : ''),
    h('label', null, 'Workspace URL', url),
    h('button', { type: 'submit' }, 'Open read-only')),
  });

  // Order: the URL's choice, then the last one used, then what suits this page best.
  const defaults =
    ctx.opened === 'disk' ? ['filesystem', 'picked', 'http'] :
    ctx.server ? ['python', 'filesystem', 'picked', 'drive', 'http'] :
    ctx.opened === 'local' ? ['filesystem', 'picked', 'http', 'drive'] :
    ['drive', 'filesystem', 'picked', 'http'];
  const rank = (/** @type {string} */ key) => {
    if (key === want.kind) return -2;
    if (key === p.kind) return -1;
    const i = defaults.indexOf(key);
    return i < 0 ? 99 : i;
  };
  const available = options.filter((o) => o.card).sort((a, b) => rank(a.key) - rank(b.key));
  const missing = options.filter((o) => !o.card && o.why);

  main.replaceChildren(h('section.view.picker', null,
    h('h1', null, 'Open a Taski workspace'),
    h('p.muted', null, 'Taski keeps tasks as Markdown files. Choose where they live.'),
    h('p.context', null, describeContext(ctx)),
    h('div.choices', null, available.map((o) => o.card)),
    missing.length
      ? h('section.unavailable', null,
          h('h2', null, 'Not available here'),
          h('ul', null, missing.map((o) => h('li', null, h('strong', null, o.title), h('span', null, o.why)))))
      : null,
    h('p.muted.small', null, `Taski ${VERSION}`)));
}

// ---- loading and routing ----

async function refresh() {
  if (!storage) return;
  try {
    workspace = await loadWorkspace(storage);
  } catch (e) {
    showError(e);
    return;
  }
  allProjects = workspace.projects;
  syncUrlProjects();
  applyFocus();
  if (storage.grantAccess && (workspace.warnings.length || workspace.projects.some((p) => p.warnings.length))) {
    workspace.warnings.unshift('Google Drive shows Taski only the files it created and the ones you added. Use “Add from Drive” to add existing files and folders, including the folders they are in.');
  }
  renderSidebar();
  await route();
}

/** Every project of the loaded workspace, before `project=` narrows the list. @type {import('./projects.js').Project[]} */
let allProjects = [];

/**
 * Addresses name a sub-project with its parents (`getpropertydone/product`) in the route and in
 * `project=`, wherever its folder is. A folder inside its parent's adds only the rest of its path
 * (`workshop/cnc`, not `workshop/workshop/cnc`). Tell the views which folder has which parents, read a
 * `project=` given that way, and write it in that form.
 */
function syncUrlProjects() {
  const tree = Taski.projects.projectTree(allProjects);
  /** @type {(p: import('./projects.js').Project) => string} */
  const prefixOf = (p) => {
    const up = tree.parentOf(p);
    if (!up || !up.path) return p.path; // the root project's own path is '', so its children keep theirs
    return `${prefixOf(up)}/${p.path.startsWith(`${up.path}/`) ? p.path.slice(up.path.length + 1) : p.path}`;
  };
  setUrlProjects(allProjects.map((p) => ({ path: p.path, prefix: prefixOf(p) })));
  if (focusProject) {
    const hit = projectFromUrl(focusProject);
    if (hit && !hit.rest) focusProject = hit.path;
  }
  if (!session) return;
  session.project = focusProject ? urlPrefix(focusProject) : '';
  try {
    history.replaceState(null, '', location.pathname + location.search + hashLink.apply(location.hash, session));
  } catch {
    // file:// in some browsers: the address stays as it was.
  }
}

/** The project at `path` and every sub-project below it, at any depth. */
function withSubProjects(path) {
  const tree = Taski.projects.projectTree(allProjects);
  const root = allProjects.find((p) => p.path === path);
  /** @type {import('./projects.js').Project[]} */
  const out = [];
  /** @type {(p: import('./projects.js').Project) => void} */
  const walk = (p) => { out.push(p); tree.children(p).forEach(walk); };
  if (root) walk(root);
  return out;
}

/** Show only `focusProject` and its sub-projects (or all projects when it is empty). */
function applyFocus() {
  if (!workspace) return;
  workspace.projects = focusProject ? withSubProjects(focusProject) : allProjects;
  if (!focusProject) return;
  if (!workspace.projects.length) {
    workspace.warnings.unshift(`Project “${focusProject}” was not found, so nothing is shown. Remove project= from the address to see all projects.`);
    return;
  }
  // Nothing but the project: skip the overview.
  if (['', '/'].includes(hashLink.parse(location.hash).route)) {
    const target = hashLink.apply(projectHref(focusProject), session || {});
    try {
      history.replaceState(null, '', location.pathname + location.search + target);
    } catch {
      location.hash = target;
    }
  }
}

/**
 * Enter a project (show only it) or leave again (show all). Updates `project=` in the address.
 * @param {string} path  Project to show alone; '' shows every project.
 */
function setFocus(path) {
  focusProject = path;
  if (session) session.project = path ? urlPrefix(path) : '';
  applyFocus();
  const target = path ? projectHref(path) : '';
  if (target && hashLink.strip(location.hash) !== target) {
    location.hash = target; // hashchange adds the session, then draws
    return;
  }
  try {
    history.replaceState(null, '', location.pathname + location.search + hashLink.apply(location.hash, session || {}));
  } catch {
    // file:// in some browsers: the address stays as it was.
  }
  renderSidebar();
  route();
}

const ICON_ENTER = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 3h2a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1h-2M7 5l3 3-3 3M10 8H3"/></svg>';
const ICON_EXIT = '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3H4a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h2M10 5l3 3-3 3M13 8H6"/></svg>';

/**
 * Projects with their sub-projects nested below them; archived projects are
 * folded away at the bottom.
 */
function renderSidebar() {
  if (!workspace) return;
  const here = decodeURIComponent(location.hash).split('?')[0];
  const c = ctx();
  const tree = Taski.projects.projectTree(workspace.projects);
  // Which tasks a parent project shows: `own` (only its own) or, by default, those of its sub-projects too. Kept in the address.
  const scope = hashLink.parse(location.hash).params.get('scope') === 'own' ? 'own' : 'all';
  /** Every task below a project, each with its project. @type {(p: import('./projects.js').Project) => {task: import('./tasks.js').Task, project: import('./projects.js').Project}[]} */
  const belowTasks = (p) => tree.children(p).flatMap((k) => [...k.tasks.map((task) => ({ task, project: k })), ...belowTasks(k)]);
  // On the project's own page or one of its tasks; a sub-project's pages do not count for its parent.
  const inProject = (/** @type {import('./projects.js').Project} */ p) => here === `#/p/${p.path}` || here.startsWith(`#/p/${p.path}/`) || p.tasks.some((t) => here === `#/t/${t.path}`);
  /** @type {(p: import('./projects.js').Project) => boolean} */
  const inside = (p) => tree.children(p).some((k) => inProject(k) || inside(k));
  const projectItem = (/** @type {import('./projects.js').Project} */ p) => {
    const kids = tree.children(p);
    // A project with sub-projects starts that list with two rows that pick which tasks its page shows.
    const subProjects = kids.length ? h('ul.subprojects', null, scopeRow(p), kids.map(projectItem)) : null;
    const focused = focusProject === p.path;
    // Nothing to narrow down when there is only one project, unless it is already narrowed.
    const canFocus = focused || allProjects.length > 1;
    const focusBtn = canFocus ? h('button.focus-btn', {
      type: 'button', class: focused ? 'on' : '', html: focused ? ICON_EXIT : ICON_ENTER,
      title: focused ? 'Show all projects' : `Show only ${p.title}`,
      'aria-label': focused ? 'Show all projects' : `Show only ${p.title}`,
      'aria-pressed': focused ? 'true' : 'false',
      onclick: () => setFocus(focused ? '' : p.path),
    }) : null;
    // One row: the name, then the "enter" icon, then the numbers, so the icon sits right before them.
    const link = h('a', { href: projectHref(p.path) }, h('span', null, p.title));
    // With sub-projects this row is "all tasks" (its own and theirs); the row below it is "only root project",
    // and takes the highlight while that scope is picked.
    const ownScope = kids.length > 0 && here === `#/p/${p.path}` && scope === 'own';
    const row = h('div.row', {
      class: inProject(p) ? (ownScope ? 'within' : 'on') : inside(p) ? 'within' : '',
      // The numbers are not a link of their own: a click on the row's empty space opens the project.
      onclick: (/** @type {Event} */ e) => { if (!(/** @type {HTMLElement} */ (e.target)).closest('a, button')) link.click(); },
    }, link, focusBtn, countCell(p, [...p.tasks.map((task) => ({ task, project: p })), ...belowTasks(p)]));
    return h('li', null, row, subProjects);
  };
  /** The statuses a sidebar line counts, when the project has all of them. */
  const TRIPLE = ['backlog', 'todo', 'in-progress'];
  const hasTriple = (/** @type {import('./projects.js').Project} */ p) => TRIPLE.every((s) => p.workflow.statuses.includes(s));
  /**
   * The numbers beside a sidebar line: backlog / todo / in-progress tasks when the project has
   * those statuses, else one number, the tasks that are not finished.
   * @param {import('./projects.js').Project} p  The project the line belongs to.
   * @param {{task: import('./tasks.js').Task, project: import('./projects.js').Project}[]} items
   */
  const countCell = (p, items) => {
    if (!hasTriple(p)) {
      const open = items.filter((x) => isOpen(x.task, x.project)).length;
      return open ? h('span.count', null, open) : null;
    }
    const n = TRIPLE.map((s) => items.filter((x) => x.task.status === s).length);
    if (!n.some(Boolean)) return null;
    return h('span.count.triple', { title: `${TRIPLE.join(' / ')}: ${n.join(' / ')}` },
      n.map((v, i) => h(`span${v ? '' : '.zero'}${i === 2 && v ? '.doing' : ''}`, null, v)));
  };
  /**
   * The open project's milestones or epics as blocks of their own, below the whole project tree:
   * the name (and a milestone's date), a progress bar, and the numbers. Pick one to filter the
   * project's tasks, pick it again to clear. Epics come first, then milestones.
   * @param {import('./projects.js').Project} p
   * @param {'milestone' | 'epic'} kind
   * @param {boolean} named  Name the project in the heading.
   */
  const planSection = (p, kind, named) => {
    const all = kind === 'milestone' ? Taski.projects.milestonesOf(p) : Taski.projects.epicsOf(p);
    if (!all.length) return null;
    const mine = listUi.get(p.path);
    const picked = here === `#/p/${p.path}` ? (kind === 'milestone' ? mine?.milestone : mine?.epic) || '' : '';
    const pick = (/** @type {string} */ name) => (kind === 'milestone' ? c.showMilestone : c.showEpic)(p, picked === name ? '' : name);
    const now = Taski.tasks.today();
    /** @type {(name: string, label: string, title: string, items: {task: import('./tasks.js').Task, project: import('./projects.js').Project}[], opts?: {due?: string, bar?: boolean}) => HTMLElement} */
    const card = (name, label, title, items, opts = {}) => {
      const total = items.length;
      const done = items.filter((x) => !isOpen(x.task, x.project)).length;
      const reached = opts.bar && total > 0 && done === total;
      const overdue = opts.due && !reached && opts.due < now;
      return h('a.ms-card', {
        href: projectHref(p.path), title: opts.bar ? `${title} · ${done}/${total} done` : title, class: [`ms-${kind}`, picked === name ? 'on' : '', reached ? 'reached' : ''].join(' '),
        onclick: (/** @type {Event} */ e) => { e.preventDefault(); pick(name); },
      },
      h('span.ms-head', null, h('span.ms-name', null, label),
        opts.due ? h(`span.ms-due${overdue ? '.overdue' : ''}`, { title: 'Milestone date' }, opts.due) : null),
      opts.bar ? h('span.ms-bar', { 'aria-hidden': 'true' }, h('span', { style: `width:${total ? Math.round((done / total) * 100) : 0}%` })) : null,
      h('span.ms-foot', null, opts.bar ? h('span.ms-done', null, total ? `${done}/${total} done` : 'no tasks') : h('span'), countCell(p, items) || h('span')));
    };
    const cards = all.map((m) => {
      const from = 'from' in m ? ` (${kind} of ${m.from})` : '';
      const due = 'due' in m ? m.due : '';
      return card(m.name, 'from' in m ? `${m.name} ↑` : m.name, `${m.name}${due ? ` · ${due}` : ''}${from}`,
        Taski.projects.groupTasks(p, kind, m.name), { due, bar: true });
    });
    const none = p.tasks.filter((t) => !t[kind] && isOpen(t, p)).map((task) => ({ task, project: p }));
    if (none.length) {
      const el = card(NO_MILESTONE, kind === 'milestone' ? 'No milestone' : 'No epic', `Tasks without ${kind === 'milestone' ? 'a milestone' : 'an epic'}`, none);
      el.classList.add('none');
      cards.push(el);
    }
    return h(`div.side-section.${kind}s`, null,
      h('h4.side-title', null, kind === 'milestone' ? 'Milestones' : 'Epics', named ? h('span.side-of', null, p.title) : null), cards);
  };
  /**
   * The page of a project with sub-projects lists its own tasks and its sub-projects' (what the project's
   * own row opens), or only its own: this row. The choice is the `scope` in the address.
   * @param {import('./projects.js').Project} p
   */
  const scopeRow = (p) => {
    const here = decodeURIComponent(location.hash).split('?')[0];
    const on = here === `#/p/${p.path}` && scope === 'own';
    const link = h('a', { href: projectHref(p.path, '', 'own') }, h('span', null, 'Only root project'));
    return h('li.scope', null, h('div.row', {
      class: on ? 'on' : '', title: `Only ${p.title}'s own tasks, without its sub-projects`,
      onclick: (/** @type {Event} */ e) => { if (!(/** @type {HTMLElement} */ (e.target)).closest('a')) link.click(); },
    }, link, countCell(p, p.tasks.map((task) => ({ task, project: p })))));
  };
  const live = tree.roots.filter((p) => p.status !== 'archived');
  const archived = tree.roots.filter((p) => p.status === 'archived');
  const openProject = workspace.projects.find((p) => p.status !== 'archived' && inProject(p));
  const openEpics = openProject ? planSection(openProject, 'epic', true) : null;
  const openMilestones = openProject ? planSection(openProject, 'milestone', !openEpics) : null;
  sidebar.replaceChildren(
    h('a.home', { href: '#/', class: here === '' || here === '#/' ? 'on' : '' }, workspace.title),
    h('ul', null, live.map(projectItem)),
    // The open project's epics and milestones, apart from the tree: a sub-project's own when it is the one open.
    ...(openEpics ? [openEpics] : []),
    ...(openMilestones ? [openMilestones] : []),
    ...(archived.length
      ? [h('details.archived', { open: archived.some((p) => inProject(p) || inside(p)) || null },
          h('summary', null, 'Archived', h('span.count', null, archived.length)),
          h('ul', null, archived.map(projectItem)))]
      : []));
}

/** @returns {import('./ui/views.js').ViewContext} */
function ctx() {
  return {
    storage: /** @type {import('./storage/storage.js').Storage} */ (storage),
    workspace: /** @type {import('./projects.js').Workspace} */ (workspace),
    saveTaskText: async (task, text) => {
      try {
        const saved = await saveTask(/** @type {any} */ (storage), task, text);
        editing = false;
        await replaceTask(saved);
        notify('Saved');
      } catch (e) {
        showError(e);
        throw e;
      }
    },
    setField: async (task, key, value) => {
      try {
        // A status change also sets or clears the task's `started` and `finished` dates.
        const wf = /** @type {any} */ (workspace)?.projects.find((/** @type {any} */ p) => p.tasks.some((/** @type {any} */ t) => t.path === task.path))?.workflow || DEFAULT_WORKFLOW;
        await replaceTask(key === 'status' && value
          ? await setTaskStatus(/** @type {any} */ (storage), task, wf, value)
          : await setTaskField(/** @type {any} */ (storage), task, key, value));
      } catch (e) {
        showError(e);
      }
    },
    setCheck: async (task, n, done) => {
      try {
        await replaceTask(await setTaskCheck(/** @type {any} */ (storage), task, n, done));
      } catch (e) {
        showError(e);
      }
    },
    createTask: async (project, title, singleFile, extra = {}) => {
      try {
        const task = await createTask(/** @type {any} */ (storage), project, { title, singleFile, ...extra });
        await refreshData();
        location.hash = taskHref(task.path);
      } catch (e) {
        showError(e);
      }
    },
    createProject: async (title, parent = '') => {
      try {
        const slug = await createProject(/** @type {any} */ (storage), /** @type {any} */ (workspace), title, parent);
        await refreshData();
        location.hash = projectHref(slug);
      } catch (e) {
        showError(e);
      }
    },
    setProjectFields: async (project, fields, opts) => {
      try {
        await setProjectFields(/** @type {any} */ (storage), project, fields, { ...opts, workspace: /** @type {any} */ ({ ...workspace, projects: allProjects }) });
        notify('Saved');
        await refresh();
      } catch (e) {
        showError(e);
      }
    },
    attach: async (owner, target, title) => {
      try {
        await attach(/** @type {any} */ (storage), owner, target, title);
        await refresh();
      } catch (e) {
        showError(e);
        throw e;
      }
    },
    attachPath: async (owner, path) => {
      try {
        await attachPath(/** @type {any} */ (storage), owner, path);
        await refresh();
      } catch (e) {
        showError(e);
      }
    },
    createNote: async (owner, title) => {
      try {
        const path = await createNote(/** @type {any} */ (storage), owner, title);
        await refreshData();
        editNext = true;
        location.hash = fileHref(path);
      } catch (e) {
        showError(e);
      }
    },
    moveStatus: async (project, from, to) => {
      try {
        for (const t of project.tasks.filter((x) => x.status === from)) await setTaskStatus(/** @type {any} */ (storage), t, project.workflow, to);
        notify(`Moved ${from} to ${to}`);
      } catch (e) {
        showError(e);
      }
      await refresh();
    },
    movePriority: async (project, from, to) => {
      try {
        for (const t of project.tasks.filter((x) => x.priority === from)) await setTaskField(/** @type {any} */ (storage), t, 'priority', to);
        notify(`Moved ${from} to ${to || 'no priority'}`);
      } catch (e) {
        showError(e);
      }
      await refresh();
    },
    showLabel: (project, label) => {
      uiFor(project.path).labels = [label];
      showProject(project.path);
    },
    showMilestone: (project, milestone) => {
      uiFor(project.path).milestone = milestone;
      showProject(project.path);
    },
    showEpic: (project, epic) => {
      uiFor(project.path).epic = epic;
      showProject(project.path);
    },
    saveFile: async (path, text, rev) => {
      try {
        await /** @type {any} */ (storage).write(path, text, { rev });
      } catch (e) {
        showError(e);
        throw e;
      }
      editing = false;
      notify('Saved');
      await refresh();
    },
  };
}

/** Open a project page, or redraw it after its filters changed. @param {string} path */
function showProject(path) {
  // Staying on the same project keeps its `scope` (own / all) from the address.
  const here = hashLink.parse(location.hash);
  const same = here.route === projectHref(path).slice(1).split('?')[0];
  // Filters (label, milestone, epic) apply to the task list, so this opens the Tasks tab.
  const target = projectHref(path, 'tasks', same && here.params.get('scope') === 'own' ? 'own' : '');
  if (hashLink.strip(location.hash) !== target) {
    location.hash = target;
    return;
  }
  renderSidebar();
  route();
}

async function refreshData() {
  if (!storage) return;
  workspace = await loadWorkspace(storage);
  allProjects = workspace.projects;
  syncUrlProjects();
  applyFocus();
  renderSidebar();
}

/** Swap an edited task into the loaded workspace and re-render. */
async function replaceTask(/** @type {import('./tasks.js').Task} */ task) {
  for (const p of workspace?.projects || []) {
    const i = p.tasks.findIndex((t) => t.path === task.path);
    if (i >= 0) p.tasks[i] = task;
  }
  if (workspace) linkRelations(workspace.projects);
  renderSidebar();
  await route();
}

/** @param {boolean} on */
function setEditing(on) {
  editing = on;
  route();
}

async function route() {
  if (!storage || !workspace) return;
  const [hashPath, hashQuery = ''] = location.hash.replace(/^#\/?/, '').split('?');
  const [kind, ...rest] = hashPath.split('/');
  const tab = new URLSearchParams(hashQuery).get('tab') || '';
  let path = '';
  try {
    path = normalize(rest.map(decodeURIComponent).join('/'));
  } catch {
    location.hash = '#/';
    return;
  }
  // A project or task address starts with the project's parents: `getpropertydone/product/tasks/x.md`.
  // Older addresses with the plain folder (`product/tasks/x.md`) still open.
  if (kind === 'p' || kind === 't') {
    const hit = projectFromUrl(path);
    if (hit && kind === 'p' && !hit.rest) path = hit.path;
    else if (hit && kind === 't' && hit.rest) path = `${hit.path}/${hit.rest}`;
  }
  /** Show the address in its current form (an older one is rewritten without adding a history entry). @param {string} href */
  const canonical = (href) => {
    const wanted = href.slice(1).split('?')[0];
    const now = hashPath.startsWith('/') ? hashPath : `/${hashPath}`;
    if (decodeURIComponent(now) === decodeURIComponent(wanted)) return;
    try {
      history.replaceState(null, '', `${location.pathname}${location.search}#${wanted}${hashQuery ? `?${hashQuery}` : ''}`);
    } catch {
      // file:// in some browsers: the address stays as it was.
    }
  };
  const c = ctx();
  const editUi = { editing, setEditing, tab };
  /** @type {HTMLElement} */
  let view;

  if (kind === 'p') {
    const project = workspace.projects.find((p) => p.path === path);
    if (!project) return notFound(path);
    canonical(projectHref(path));
    const ui = uiFor(path);
    // The project's start page is its overview; `tab=about` (older links) opens it too.
    ui.tab = tab === 'tasks' || tab === 'files' || tab === 'settings' ? tab : 'overview';
    ui.scope = new URLSearchParams(hashQuery).get('scope') === 'own' ? 'own' : 'all';
    view = projectView(c, project, ui);
    document.title = `${project.title} · Taski`;
  } else if (kind === 't') {
    const project = workspace.projects.find((p) => p.tasks.some((t) => t.path === path));
    let task = project?.tasks.find((t) => t.path === path);
    if (!task) {
      try {
        task = await loadTask(storage, path);
      } catch {
        return notFound(path);
      }
    }
    canonical(taskHref(task.path));
    view = taskView(c, task, project, editUi);
    document.title = `${task.title} · Taski`;
  } else if (kind === 'f') {
    let file = null;
    if (canPreview(fileKind(path))) {
      try {
        file = await storage.read(path);
      } catch {
        return notFound(path);
      }
    }
    view = fileView(c, path, file, editUi);
    document.title = `${path} · Taski`;
  } else {
    view = overviewView(c);
    document.title = workspace.title === 'Taski' ? 'Taski' : `${workspace.title} · Taski`;
  }
  main.replaceChildren(view);
}

/** @param {string} path */
function notFound(path) {
  main.replaceChildren(h('section.view', null, h('h1', null, 'Not found'), h('p.muted', null, path), h('a', { href: '#/' }, 'Back to overview')));
}

window.addEventListener('hashchange', () => {
  // Links inside the page carry only the route; put the open workspace back after it.
  if (session) {
    const full = hashLink.apply(location.hash, session);
    if (full !== location.hash) {
      try {
        history.replaceState(null, '', location.pathname + location.search + full);
      } catch {
        // file:// in some browsers: the hash stays as it is and the route still works.
      }
    }
  }
  editing = editNext;
  editNext = false;
  renderSidebar();
  route();
  main.scrollTo?.(0, 0);
});

// Pick up edits made by agents or other apps when the tab comes back.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && storage && !editing) refresh();
});

applyFolds();
initSidebarResize(document.getElementById('sidebar-resizer'), document.getElementById('sidebar'));
document.getElementById('fold-left')?.addEventListener('click', () => toggleFold('left'));
document.getElementById('refresh')?.addEventListener('click', () => refresh().then(() => notify('Refreshed')));
document.getElementById('grant')?.addEventListener('click', async () => {
  if (!storage?.grantAccess) return;
  try {
    const n = await storage.grantAccess();
    if (!n) return;
    await refresh();
    notify(`Added ${n} item${n > 1 ? 's' : ''} from Drive`);
  } catch (e) {
    showError(e);
  }
});
document.getElementById('switch')?.addEventListener('click', () => {
  storage = null;
  workspace = null;
  session = null;
  focusProject = '';
  history.replaceState(null, '', location.pathname);
  showPicker();
});

start();

})(window.Taski = window.Taski || {});
