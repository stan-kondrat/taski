#!/usr/bin/env python3
"""Taski local server: serves the app and reads/writes a Markdown workspace.

Standard library only, Python 3.9+. Usage:

    python3 server.py                 # workspace ./taski-demo, http://127.0.0.1:8000/taski.html
    python3 server.py --root ~/notes/taski --port 8123

API (all paths are relative to the workspace root):
    GET    /api/ping
    GET    /api/list?path=DIR          -> {"entries": [{"name", "path", "kind"}]}
    GET    /api/files?path=FILE        -> raw text, ETag = revision
    PUT    /api/files?path=FILE        body = raw text; If-Match: REV or If-None-Match: *
    POST   /api/mkdir?path=DIR
    POST   /api/move?path=FROM&to=TO
    DELETE /api/files?path=FILE        If-Match: REV (optional)

Writes need the header `X-Taski: 1`, which browsers cannot send cross-origin
without a CORS preflight this server never approves.

MCP (Model Context Protocol) for AI agents, over the same workspace:
    POST /mcp                 Streamable HTTP, all allowed projects
    POST /mcp/PROJECT         Streamable HTTP, only that project
    GET  /mcp[/PROJECT]       Accept: text/event-stream opens an SSE stream of task events
    python3 server.py --mcp   stdio instead of HTTP (the agent starts the process)
`--allow-host HOST` (repeatable) accepts that Host name on /mcp when the server is
reached by a LAN IP or DNS name (the default accepts only loopback names).
`--project NAME` (repeatable) limits MCP and the browser API to those project
folders; root files stay readable. Projects and tasks are named by path: a project by its folder path
(`homelab/home-automation`, "" for the workspace root), a task by its project's path and its name
(`homelab/k3s-cluster`). Tools, in layers (`--tools` or `/mcp?tools=` picks some):
    read     read_project (review=true adds the motivation engine), find_tasks, read_task
    write    create_project, update_project, delete_project, create_task, update_task, delete_task
             (each takes dry_run)
    files    list_files, read_file, write_file, make_folder, move_file, delete_file

MCP Events (protocol 2026-07-28): events/list, events/subscribe, events/unsubscribe.
Events: task.created, task.updated, task.deleted. They are sent when create_task, update_task or delete_task
changes a task, and also when a task file is saved through write_file or the browser app (then `via` says which,
and `changed` lists what differs). Edits made directly on disk are not seen. Two ways to receive them:
- Webhooks: a subscription is verified with a url_verification challenge, then each event
  is POSTed to its webhook signed with Standard Webhooks headers (webhook-id,
  webhook-timestamp, webhook-signature), retried with backoff. Webhook URLs must be public
  https unless the server is started with `--allow-private-webhooks`.
- Server-sent events: GET /mcp (or /mcp/PROJECT) with `Accept: text/event-stream` and
  optional filters in the query (event, project, status, priority, label) streams each event
  as a JSON-RPC notification `notifications/events/event`, with `: ping` comments to keep
  the connection alive. Each SSE message has an `id`; reconnect with `Last-Event-ID` to get
  the recent events you missed.
Subscriptions and streams live in memory and end when the server stops.

Catching up after being away: list_files with recursive=true and hash=true lists every file with
size, updated_at, revision and sha256, plus next_since, event_seq, instance and workspace. Compare
it with an earlier listing to find added, changed, deleted and moved files (since=<time> lists only
newer files, but cannot show deletions), then follow the event stream from event_seq.
"""

import argparse
import base64
import collections
import datetime
import difflib
import email.utils
import hashlib
import hmac
import ipaddress
import json
import math
import os
import queue
import random
import re
import posixpath
import secrets
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WRITABLE_EXTENSIONS = (".md", ".markdown", ".txt")
MAX_BODY = 5 * 1024 * 1024


# Error codes MCP tools return with an error, so an agent can retry without reading the text.
ERROR_CODES = {HTTPStatus.BAD_REQUEST: "invalid", HTTPStatus.NOT_FOUND: "not_found", HTTPStatus.CONFLICT: "conflict",
               HTTPStatus.PRECONDITION_FAILED: "stale_revision", HTTPStatus.FORBIDDEN: "forbidden",
               HTTPStatus.REQUEST_ENTITY_TOO_LARGE: "too_large"}


class ApiError(Exception):
    def __init__(self, status, message, code=None, allowed=None):
        """`code` defaults by status (ERROR_CODES); `allowed` lists the values that would have been accepted."""
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code or ERROR_CODES.get(status, "error")
        self.allowed = allowed


def revision(path):
    return revision_of(os.stat(path))


def revision_of(st):
    return '"%d-%d"' % (st.st_mtime_ns, st.st_size)


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def iso_time(ns):
    """Nanoseconds since the epoch as UTC ISO 8601 with milliseconds, e.g. 2026-11-21T09:30:00.123Z."""
    moment = _EPOCH + datetime.timedelta(milliseconds=ns // 1_000_000)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value, key):
    """An ISO 8601 date or time (UTC when it has no offset) as nanoseconds since the epoch."""
    try:
        moment = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be an ISO 8601 time like 2026-11-21T09:30:00Z" % key)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return (moment - _EPOCH) // datetime.timedelta(microseconds=1) * 1000


class HashCache:
    """SHA-256 of files, kept while a file's stat is unchanged, so listing hashes reads only files that changed.
    The key includes ctime and the inode: restoring an old mtime (touch -d) or an atomic replace still rehashes."""

    LIMIT = 100_000

    def __init__(self):
        self.lock = threading.Lock()
        self.known = {}

    def get(self, full, st):
        key = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
        with self.lock:
            hit = self.known.get(full)
        if hit is not None and hit[0] == key:
            return hit[1]
        if st.st_size > MAX_BODY:
            return None
        try:
            with open(full, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            return None
        with self.lock:
            if len(self.known) >= self.LIMIT:
                self.known.clear()
            self.known[full] = (key, digest)
        return digest


HASHES = HashCache()
# Identifies this server process: event numbers and the replay buffer belong to one process.
SERVER_INSTANCE = secrets.token_hex(8)
MAX_LIST_ENTRIES = 20_000
# list_files' next_since is this much earlier than the listing, for coarse filesystem timestamps (FAT keeps 2 s).
SINCE_MARGIN_NS = 2_000_000_000


class Workspace:
    def __init__(self, root, projects=None):
        self.root = os.path.realpath(root)
        # None = the whole workspace; otherwise only these project folders (workspace paths, e.g. `workshop/cnc`)
        self.projects = None if projects is None else tuple(p.replace("\\", "/").strip("/") for p in projects)

    def allows(self, rel):
        """Whether a workspace path is an allowed project folder or inside one."""
        return self.projects is None or any(rel == p or rel.startswith(p + "/") for p in self.projects)

    def rel_of(self, full):
        """The workspace path of a real path inside the root ("" for the root)."""
        return full[len(self.root):].strip(os.sep).replace(os.sep, "/")

    def narrowed(self, project):
        """The same workspace limited to one project (which must already be allowed) and its sub-projects."""
        project = (project or "").replace("\\", "/").strip("/")
        if self.projects is not None and not self.allows(project):
            raise ApiError(HTTPStatus.FORBIDDEN, "project not allowed: %s" % project)
        if not project or any(p in ("", "..") or p.startswith(".") for p in project.split("/")):
            raise ApiError(HTTPStatus.NOT_FOUND, "no such project: %s" % project)
        known = Workspace(self.root).project_parents()
        if project not in known:
            raise ApiError(HTTPStatus.NOT_FOUND, "no such project: %s" % project)
        return Workspace(self.root, [project] + self.sub_projects(project, known))

    def sub_projects(self, project, parents=None):
        """The allowed projects below `project` (listed in its README), at any depth, nearest first."""
        parents = Workspace(self.root).project_parents() if parents is None else parents
        found, queue = [], [project]
        while queue:
            current = queue.pop(0)
            for name in sorted(n for n, p in parents.items() if p == current):
                if name != project and name not in found and self.allows(name):
                    found.append(name)
                    queue.append(name)
        return found

    def folder(self, rel):
        """The real path of a workspace folder inside the root (symlinks included), or None."""
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." or p.startswith(".") for p in parts):
            return None
        full = os.path.realpath(os.path.join(self.root, *parts))
        if not full.startswith(self.root + os.sep) or not os.path.isdir(full):
            return None
        return full

    def readme_text(self, rel):
        """A folder's README.md as text, "" when there is none. Read past the scope: only for finding projects."""
        full = self.folder(rel) if rel else self.root
        if full is None:
            return ""
        readme = os.path.realpath(os.path.join(full, "README.md"))
        if not readme.startswith(self.root + os.sep) or not os.path.isfile(readme):
            return ""
        try:
            with open(readme, "rb") as f:
                return f.read(MAX_BODY).decode("utf-8", "replace")
        except OSError:
            return ""

    def project_parents(self):
        """Every project this workspace may see, with its parent: {path: parent or ""}, sorted by path.

        Projects are the folders the root README lists (its `projects` field or `## Projects`), top-level folders
        with a tasks/ folder,
        and, at any depth and in any folder, the ones a project README lists the same way.
        The parent is the first project that lists it, by folder. The Python twin of loadWorkspace."""
        fields, texts, listers, queue = {}, {}, {}, []

        def add(path, lister=None):
            if path in fields:
                if lister and lister not in listers[path]:
                    listers[path].append(lister)
                return
            if not path or self.folder(path) is None:
                return
            texts[path] = self.readme_text(path)
            fields[path] = frontmatter(texts[path])[0]
            listers[path] = [lister] if lister else []
            queue.append(path)

        root_text = self.readme_text("")
        for href in list_hrefs(frontmatter(root_text)[0], root_text, "projects", "Projects"):
            add(linked_folder("", href) or "")
        try:
            names = sorted(os.listdir(self.root))
        except OSError:
            names = []
        for name in names:
            # Like the app: a top-level folder the root does not list is a project when it has a tasks/ folder.
            # `_trash` and other `_` or `.` folders, and the root's own tasks/, never are.
            if not name.startswith((".", "_")) and name != "tasks" and os.path.isdir(os.path.join(self.root, name, "tasks")):
                add(name)
        for name in self.projects or ():
            add(name)
        while queue:
            path = queue.pop(0)
            if "projects" in fields[path]:
                hrefs = split_list(fields[path]["projects"])
            else:
                hrefs = sub_project_links(texts[path], "Projects")
            for href in hrefs:
                target = linked_folder(path, href)
                if target and target != path and "tasks" not in target.split("/"):
                    add(target, path)
        parents = {}
        for path in fields:
            for lister in sorted(listers[path]):
                up, seen = lister, {path}
                while up and up not in seen:  # a lister below this project would make a cycle
                    seen.add(up)
                    up = parents.get(up, "")
                if up != path:
                    parents[path] = lister
                    break
        return {path: parents.get(path, "") for path in sorted(fields) if self.allows(path)}

    def root_is_project(self):
        """Whether the root folder is a project too, with tasks of its own: it has a tasks/ folder or its README lists
        tasks. Then `--root` can be any project's folder (rootIsProject in projects.js)."""
        if os.path.isdir(os.path.join(self.root, "tasks")):
            return True
        text = self.readme_text("")
        return bool(list_hrefs(frontmatter(text)[0], text, "tasks", "Tasks"))

    def resolve(self, rel):
        """Map a workspace path to a real path inside the root, or raise."""
        if rel is None:
            raise ApiError(HTTPStatus.BAD_REQUEST, "missing path")
        rel = rel.replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." or p.startswith(".") for p in parts):
            raise ApiError(HTTPStatus.FORBIDDEN, "path not allowed")
        full = os.path.realpath(os.path.join(self.root, *parts))
        # realpath follows symlinks, so links pointing outside the root are rejected too
        if full != self.root and not full.startswith(self.root + os.sep):
            raise ApiError(HTTPStatus.FORBIDDEN, "path escapes workspace")
        self.check_scope(full)
        return full, "/".join(parts)

    def check_scope(self, full):
        # Checked on the real path, so a symlink into another project is caught too.
        if self.projects is None or full == self.root:
            return
        rel = self.rel_of(full)
        if self.allows(rel):
            return
        if os.path.isdir(full):
            if any(p.startswith(rel + "/") for p in self.projects):
                return  # a folder on the way to an allowed project: listed, showing only that way
        elif "/" not in rel:
            return  # root-level files (AGENTS.md, README.md) stay readable
        raise ApiError(HTTPStatus.FORBIDDEN, "path is outside the allowed projects")

    def require_project(self, full):
        """Changes are only allowed inside an allowed project, never to a project folder itself."""
        if self.projects is None:
            return
        rel = "" if full == self.root else self.rel_of(full)
        if not rel or not self.allows(rel) or rel in self.projects:
            raise ApiError(HTTPStatus.FORBIDDEN, "changes are limited to files inside the allowed projects")

    def writable(self, full):
        if not full.lower().endswith(WRITABLE_EXTENSIONS):
            raise ApiError(HTTPStatus.FORBIDDEN, "only Markdown and text files can be written")
        self.require_project(full)

    def check_precondition(self, full, if_match=None, if_none_match=None):
        exists = os.path.isfile(full)
        if if_none_match == "*" and exists:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file already exists")
        if if_match and (not exists or revision(full) != if_match):
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")

    # ---- operations shared by the HTTP API and MCP ----

    def list(self, rel):
        full, rel = self.resolve(rel)
        entries = []
        for entry in sorted(os.scandir(full), key=lambda e: e.name):
            if entry.name.startswith("."):
                continue
            path = (rel + "/" if rel else "") + entry.name
            if self.projects is not None:
                try:
                    self.resolve(path)  # other projects, and files on the way to an allowed project, stay hidden
                except ApiError:
                    continue
            item = {
                "name": entry.name,
                "path": path,
                "kind": "dir" if entry.is_dir() else "file",
            }
            if item["kind"] == "file":
                try:  # when the file last changed, in ms: lets the UI sort by recent changes
                    item["updated"] = entry.stat().st_mtime_ns // 1000000
                except OSError:
                    pass
            entries.append(item)
        return entries

    def details(self, rel, recursive=False, since_ns=None, want_hash=False, limit=MAX_LIST_ENTRIES):
        """Entries of a folder (or its whole tree) with size, updated_at, revision and optionally sha256.
        Returns (entries, truncated). Folders are always listed; `since_ns` leaves out files updated before it.
        Symlinked folders are listed but not entered, so nothing is listed twice and no loop is possible."""
        full, rel = self.resolve(rel)
        if not os.path.isdir(full):
            raise NotADirectoryError("not a folder: %s" % rel)
        entries = []

        def walk(folder, folder_rel):
            """Adds the folder's entries, each folder followed by its own; False once the limit is hit."""
            try:
                items = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError:
                return True
            for entry in items:
                if entry.name.startswith("."):
                    continue
                path = (folder_rel + "/" if folder_rel else "") + entry.name
                try:
                    target, _ = self.resolve(path)  # scope and symlink checks, as for every other access
                    st = os.stat(target)
                except (ApiError, OSError):
                    continue
                is_dir = os.path.isdir(target)
                item = {"name": entry.name, "path": path, "kind": "dir" if is_dir else "file",
                        "updated_at": iso_time(st.st_mtime_ns)}
                if not is_dir:
                    if since_ns is not None and st.st_mtime_ns < since_ns:
                        continue
                    item["size"] = st.st_size
                    item["revision"] = revision_of(st)
                    if want_hash:
                        item["sha256"] = HASHES.get(target, st)
                if len(entries) >= limit:
                    return False
                entries.append(item)
                if is_dir and recursive and not entry.is_symlink() and not walk(target, path):
                    return False
            return True

        return entries, not walk(full, rel)

    def read(self, rel):
        full, _ = self.resolve(rel)
        if not os.path.isfile(full):
            raise FileNotFoundError(full)
        with open(full, "rb") as f:
            return f.read(), revision(full)

    def write(self, rel, data, if_match=None, if_none_match=None):
        """Returns (created, revision)."""
        full, _ = self.resolve(rel)
        self.writable(full)
        if len(data) > MAX_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "file too large")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "body must be UTF-8 text")
        if not os.path.isdir(os.path.dirname(full)):
            raise ApiError(HTTPStatus.CONFLICT, "parent folder does not exist")
        self.check_precondition(full, if_match, if_none_match)
        created = not os.path.exists(full)
        atomic_write(full, data)
        return created, revision(full)

    def make_dir(self, rel):
        full, _ = self.resolve(rel)
        self.require_project(full)
        os.makedirs(full, exist_ok=True)

    def move(self, rel_from, rel_to):
        src, _ = self.resolve(rel_from)
        dst, _ = self.resolve(rel_to)
        self.require_project(src)
        self.require_project(dst)
        if not os.path.exists(src):
            raise FileNotFoundError(src)
        if os.path.exists(dst):
            raise ApiError(HTTPStatus.CONFLICT, "destination exists")
        if os.path.isfile(src):
            self.writable(src)
            self.writable(dst)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)

    def delete(self, rel, if_match=None):
        full, _ = self.resolve(rel)
        self.writable(full)
        if not os.path.isfile(full):
            raise FileNotFoundError(full)
        self.check_precondition(full, if_match)
        os.unlink(full)

    def trash(self, rel, stamp):
        """Soft delete: move a file or folder to `_trash/<stamp>/<its path>` at the workspace root, where it can be
        moved back. The same checks as a delete apply to what goes; `_trash` itself is the server's, so a client
        limited to some projects can still put things there. Returns the new path."""
        full, rel = self.resolve(rel)
        if full == self.root or rel == TRASH or rel.startswith(TRASH + "/"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "cannot move %s to the trash" % (rel or "the workspace root"))
        if os.path.islink(os.path.join(self.root, *rel.split("/"))):
            raise ApiError(HTTPStatus.BAD_REQUEST, "not a file or folder that can be deleted: %s" % rel)
        if os.path.isfile(full):
            self.writable(full)
        elif os.path.isdir(full):
            self.require_project(full)
        else:
            raise FileNotFoundError(full)
        target, n = "%s/%s/%s" % (TRASH, stamp, rel), 2
        while os.path.lexists(os.path.join(self.root, *target.split("/"))):  # the same path deleted twice in a second
            target, n = "%s/%s-%d/%s" % (TRASH, stamp, n, rel), n + 1
        dest = os.path.join(self.root, *target.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.rename(full, dest)
        return target


TRASH = "_trash"  # soft-deleted files and folders, by time and their old path (Workspace.trash)


def trash_stamp():
    """The folder for one delete inside `_trash`: the time, to the second (UTC)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def atomic_write(full, data):
    directory = os.path.dirname(full)
    fd, tmp = tempfile.mkstemp(prefix=".taski-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(full):
            os.chmod(tmp, os.stat(full).st_mode & 0o777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, full)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class Handler(SimpleHTTPRequestHandler):
    workspace = None  # type: Workspace
    mcp_workspace = None  # type: Workspace  # limited by --project
    mcp_layers = None  # tool layers allowed by --tools; None: all
    mcp_hosts = ()  # extra Host names accepted on /mcp (--allow-host)
    server_version = "taski"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=APP_DIR, **kwargs)

    # ---- plumbing ----

    def log_message(self, fmt, *args):
        if not getattr(self.server, "quiet", False):
            super().log_message(fmt, *args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def guess_type(self, path):
        if str(path).endswith(".js"):
            return "text/javascript"
        if str(path).endswith(".md"):
            return "text/markdown; charset=utf-8"
        return super().guess_type(path)

    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, obj, headers=None):
        self.send(status, json.dumps(obj), "application/json", headers)

    def api(self):
        url = urlsplit(self.path)
        if not url.path.startswith("/api/"):
            return None
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        return url.path[len("/api/"):], query

    def check_write_allowed(self):
        if self.headers.get("X-Taski") != "1":
            raise ApiError(HTTPStatus.FORBIDDEN, "missing X-Taski header")
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if urlsplit(origin).netloc != host:
                raise ApiError(HTTPStatus.FORBIDDEN, "cross-origin write refused")

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "file too large")
        return self.rfile.read(length)

    def dispatch(self, method):
        api = self.api()
        if api is None:
            return False
        route, query = api
        try:
            handler = getattr(self, "api_%s_%s" % (method, route), None)
            if handler is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "unknown API route")
            if method != "get":
                self.check_write_allowed()
            handler(query)
        except ApiError as e:
            self.send(e.status, e.message)
        except FileNotFoundError:
            self.send(HTTPStatus.NOT_FOUND, "not found")
        except (NotADirectoryError, IsADirectoryError) as e:
            self.send(HTTPStatus.CONFLICT, str(e))
        except PermissionError as e:
            self.send(HTTPStatus.FORBIDDEN, str(e))
        return True

    # ---- HTTP verbs ----

    def do_GET(self):
        if self.is_mcp():
            return self.mcp_stream()
        if not self.dispatch("get"):
            super().do_GET()

    def do_HEAD(self):
        if not self.dispatch("get"):
            super().do_HEAD()

    def do_PUT(self):
        if not self.dispatch("put"):
            self.send(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    def do_POST(self):
        if self.is_mcp():
            return self.mcp_post()
        if not self.dispatch("post"):
            self.send(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    def do_DELETE(self):
        if self.is_mcp():
            return self.send(HTTPStatus.METHOD_NOT_ALLOWED, "no sessions to close", headers={"Allow": "GET, POST"})
        if not self.dispatch("delete"):
            self.send(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    # ---- MCP over HTTP ----

    def is_mcp(self):
        path = urlsplit(self.path).path
        return path == "/mcp" or path.startswith("/mcp/")

    def check_mcp_allowed(self):
        # Browsers must not reach the workspace through a rebound DNS name or another site.
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        if host not in ("127.0.0.1", "localhost", "::1", self.server.server_address[0]) \
                and host not in self.mcp_hosts:
            raise ApiError(HTTPStatus.FORBIDDEN, "unexpected Host header")
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host", ""):
            raise ApiError(HTTPStatus.FORBIDDEN, "cross-origin request refused")

    def mcp_endpoint_workspace(self):
        """The workspace this /mcp or /mcp/PROJECT request may see (after the Host and Origin checks)."""
        self.check_mcp_allowed()
        workspace = self.mcp_workspace
        project = unquote(urlsplit(self.path).path[len("/mcp"):].strip("/"))
        return workspace.narrowed(project) if project else workspace

    def mcp_tool_layers(self):
        """The tool layers this request may use: `?tools=` narrows what the server was started with (`--tools`)."""
        asked = tool_layers(parse_qs(urlsplit(self.path).query).get("tools", [""])[-1])
        if self.mcp_layers is None:
            return asked
        return self.mcp_layers if asked is None else tuple(l for l in asked if l in self.mcp_layers)

    def mcp_post(self):
        try:
            workspace = self.mcp_endpoint_workspace()
            try:
                message = json.loads(self.read_body().decode("utf-8"))
            except ValueError:
                return self.send_json(HTTPStatus.BAD_REQUEST, McpServer.error(None, -32700, "parse error"))
        except ApiError as e:
            return self.send(e.status, e.message)
        try:
            layers = self.mcp_tool_layers()
        except ValueError as e:
            return self.send(HTTPStatus.BAD_REQUEST, str(e))
        reply = McpServer(workspace, layers).handle(message)
        if reply is None:
            return self.send(HTTPStatus.ACCEPTED)
        self.send_json(HTTPStatus.OK, reply)

    def mcp_stream(self):
        """GET /mcp: a server-sent event stream of task events as JSON-RPC notifications."""
        try:
            workspace = self.mcp_endpoint_workspace()
            if "text/event-stream" not in self.headers.get("Accept", ""):
                raise ApiError(HTTPStatus.NOT_ACCEPTABLE, "GET opens an event stream: send Accept: text/event-stream")
            query = parse_qs(urlsplit(self.path).query)
            query.pop("tools", None)  # tool layers do not filter events
            names = [n for value in query.pop("event", []) for n in value.split(",") if n]
            try:
                events = check_event_names(names) if names else {e["name"] for e in MCP_EVENTS}
                filters = check_event_filters(workspace, {k: v[-1] for k, v in query.items()})
            except McpError as e:
                raise ApiError(HTTPStatus.BAD_REQUEST, e.message)
            stream = {"events": events, "filters": filters, "projects": workspace.projects,
                      "queue": queue.Queue(maxsize=STREAM_QUEUE)}
            try:
                STREAMS.open(stream)
            except OverflowError as e:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, str(e))
        except ApiError as e:
            return self.send(e.status, e.message)
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Accel-Buffering", "no")  # keep reverse proxies from buffering events
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: %d\n\n" % STREAM_RETRY_MS)
            last = -1
            try:
                last = int(self.headers.get("Last-Event-ID", ""))
            except ValueError:
                pass
            pending = STREAMS.since(stream, last) if last >= 0 else []
            while True:
                for seq, message in pending:
                    if seq > last:  # a replayed event may also be in the queue
                        self.wfile.write(b"id: %d\nevent: message\ndata: %s\n\n" % (seq, message))
                        last = seq
                self.wfile.flush()
                try:
                    item = stream["queue"].get(timeout=STREAM_HEARTBEAT)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    pending = []
                    continue
                if item is None:  # dropped for falling too far behind
                    return
                pending = [item]
        except OSError:
            pass  # the client went away
        finally:
            STREAMS.close(stream)

    # ---- API routes ----

    def api_get_ping(self, query):
        self.send(HTTPStatus.OK, "taski %s" % self.workspace.root)

    def api_get_list(self, query):
        self.send_json(HTTPStatus.OK, {"entries": self.workspace.list(query.get("path", ""))})

    def api_get_files(self, query):
        data, rev = self.workspace.read(query.get("path"))
        headers = {"ETag": rev}
        try:  # the revision is "<mtime_ns>-<size>": tell clients when the file last changed
            headers["Last-Modified"] = email.utils.formatdate(int(rev.strip('"').split("-")[0]) / 1e9, usegmt=True)
        except ValueError:
            pass
        self.send(HTTPStatus.OK, data, "text/markdown; charset=utf-8", headers)

    def api_put_files(self, query):
        # resolve and validate the path before reading a body of any size
        self.workspace.writable(self.workspace.resolve(query.get("path"))[0])
        body = self.read_body()
        events = McpServer(self.workspace)
        before = events.snapshot(query.get("path"))
        created, rev = self.workspace.write(
            query.get("path"), body,
            self.headers.get("If-Match"), self.headers.get("If-None-Match"))
        events.write_event(query.get("path"), before, created, "http-api")
        self.send(HTTPStatus.CREATED if created else HTTPStatus.OK, "", headers={"ETag": rev})

    def api_post_mkdir(self, query):
        self.workspace.make_dir(query.get("path"))
        self.send(HTTPStatus.NO_CONTENT)

    def api_post_move(self, query):
        self.workspace.move(query.get("path"), query.get("to"))
        self.send(HTTPStatus.NO_CONTENT)

    def api_delete_files(self, query):
        self.workspace.delete(query.get("path"), self.headers.get("If-Match"))
        self.send(HTTPStatus.NO_CONTENT)


# ---- MCP (Model Context Protocol): JSON-RPC 2.0 over stdio or Streamable HTTP ----

MCP_VERSIONS = ("2026-07-28", "2025-06-18", "2025-03-26", "2024-11-05")
# What to answer a client that asks for a version we do not know. Not the newest: clients
# reject a version they do not support, and most still stop at 2025-06-18.
MCP_FALLBACK_VERSION = "2025-06-18"
MCP_INSTRUCTIONS = (
    "Taski workspace of Markdown files: projects (a project may have sub-projects) with tasks, milestones (when) and "
    "epics (what); the format is AGENTS.md at the workspace root. Projects and tasks are named by path: a project by "
    "its folder path (`homelab`, `homelab/home-automation`; the workspace root is the empty path), a task by its "
    "project's path and its name (`homelab/k3s-cluster`). Start with read_project without a path: the workspace and "
    "every project; with review=true also the week's numbers and the suggested next tasks. read_project with a path "
    "gives a project's task setup, milestones, epics, motivation and tasks (review=true: the motivation engine's "
    "review), find_tasks tasks across projects by filters, read_task a task with its checklist and notes. create_, "
    "update_ and delete_ project and task change "
    "them: values are checked against the project and only the lines that change are written; each takes dry_run, "
    "which shows a diff per file. Errors carry a code (structuredContent.error.code) and, for a wrong value, the "
    "allowed ones. "
    "Use the file tools for anything else (a project's notes, attachments, AGENTS.md): read_file returns a revision; pass it to "
    "write_file or delete_file so a change made meanwhile is never overwritten. Omit revision in write_file to "
    "create a new file.")

# Task fields update_task checks against the project and writes to the frontmatter, in the order it writes them.
TASK_FIELDS = ("status", "priority", "effort", "labels", "milestone", "epic", "due", "created", "started", "finished")
DATE_FIELDS = ("due", "created", "started", "finished")
PROJECT_STATUSES = ("active", "paused", "archived")
# Effort sizes of a project that lists none, like story points: name=points, smallest first.
DEFAULT_EFFORTS = "S=1, M=3, L=5"
# Relations between tasks, like Linear's: tool argument -> frontmatter key. Either task may record one.
RELATIONS = {"blocked_by": "blocked-by", "blocks": "blocks", "related": "related"}
RELATION_INVERSE = {"blocked_by": "blocks", "blocks": "blocked_by", "related": "related"}
# Highest first: a project may list its own in `task-priorities:`. No priority (empty) is always allowed and ranks last.
DEFAULT_PRIORITIES = ("high", "normal", "low")
OPEN_STATUSES = ("todo", "doing", "blocked")  # open statuses of a project that lists none; new tasks start in the first
CLOSED_STATUSES = ("done", "cancelled")
MIN_POINTS, MAX_POINTS = 1, 10  # effort points: whole numbers from 1 to 10
# The motivation fields: frontmatter key and the `### Heading` under `## Motivation`, by the name the tools use.
MOTIVATION = {"value": ("motivation-importance", "Importance"), "confidence": ("motivation-confidence", "Confidence"),
              "reward": ("motivation-reward", "Reward")}
FIELD_RE = re.compile(r"^([A-Za-z][\w-]*):\s?(.*)$")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
CHECK_RE = re.compile(r"^\s*[-*+]\s+\[([ xX/?-])\]")
# `- [ ]` open, `- [/]` doing, `- [x]` done, `- [-]` cancelled, `- [?]` question
CHECK_STATES = {" ": "open", "/": "doing", "x": "done", "X": "done", "-": "cancelled", "?": "question"}


# ---- Markdown helpers: Python twins of the frontmatter functions in taski_src/markdown.js ----

def wpath(*parts):
    """A workspace path from parts, leaving out empty ones: wpath("", "tasks", "x.md") is "tasks/x.md"."""
    return "/".join(p for p in parts if p)


def split_lines(text):
    return re.split(r"\r?\n", text)


def eol_of(text):
    return "\r\n" if "\r\n" in text else "\n"


def frontmatter_end(lines):
    """Index of the closing --- line, or -1 when there is no frontmatter."""
    if not lines or lines[0] != "---":
        return -1
    for i in range(1, len(lines)):
        if lines[i] == "---":
            return i
    return -1


def frontmatter(text):
    """(fields, body): the first value of each key, and the text after the block."""
    lines = split_lines(text)
    end = frontmatter_end(lines)
    fields = {}
    if end < 0:
        return fields, text
    for line in lines[1:end]:
        m = FIELD_RE.match(line)
        if m and m.group(1) not in fields:
            fields[m.group(1)] = m.group(2).strip()
    return fields, eol_of(text).join(lines[end + 1:])


def set_field(text, key, value):
    """Set (or with None remove) one frontmatter field, keeping every other line."""
    eol = eol_of(text)
    lines = split_lines(text)
    end = frontmatter_end(lines)
    if end < 0:
        if value is None:
            return text
        return eol.join(["---", "%s: %s" % (key, value), "---"] + lines)
    for i in range(1, end):
        m = FIELD_RE.match(lines[i])
        if m and m.group(1) == key:
            if value is None:
                del lines[i]
            else:
                lines[i] = "%s: %s" % (key, value)
            return eol.join(lines)
    if value is not None:
        lines.insert(end, "%s: %s" % (key, value))
    return eol.join(lines)


def prose_indexes(lines):
    """Indexes of the lines outside fenced code blocks."""
    out, fence = [], ""
    for i, line in enumerate(lines):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)[0]
            if not fence:
                fence = marker
            elif fence == marker:
                fence = ""
            continue
        if not fence:
            out.append(i)
    return out


def title_of(body, fallback):
    lines = split_lines(body)
    for i in prose_indexes(lines):
        m = re.match(r"^#\s+(.+?)\s*#*\s*$", lines[i])
        if m:
            return m.group(1)
    return fallback


def checklist_progress(text):
    """Checklist items done, of the ones that count: cancelled items (`- [-]`) do not."""
    lines = split_lines(text)
    items = [CHECK_RE.match(lines[i]) for i in prose_indexes(lines)]
    states = [CHECK_STATES[m.group(1)] for m in items if m]
    counted = [s for s in states if s != "cancelled"]
    return {"done": sum(1 for s in counted if s == "done"), "total": len(counted)}


def section_range(lines, heading):
    """[first content line, end) of a `## heading` section, or None (sectionRange in markdown.js)."""
    want, start = heading.strip().lower(), -1
    for i in prose_indexes(lines):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[i])
        if not m:
            continue
        if start >= 0 and len(m.group(1)) <= 2:
            return start, i
        if start < 0 and len(m.group(1)) == 2 and m.group(2).lower() == want:
            start = i + 1
    return (start, len(lines)) if start >= 0 else None


def set_section_items(text, heading, items):
    """Replace a section's top-level list items with `items`, where the first was (setSectionItems in markdown.js)."""
    eol, lines = eol_of(text), split_lines(text)
    written = ["- %s" % i for i in items]
    rng = section_range(lines, heading)
    if rng is None:
        if not items:
            return text
        while lines and lines[-1] == "":
            lines.pop()
        return eol.join(lines + ["", "## %s" % heading, ""] + written + [""])
    start, stop = rng

    def is_item(line):
        return re.match(r"^[-*+]\s+", line) is not None
    inside = lines[start:stop]
    kept = [l for l in inside if not is_item(l)]
    if not items and all(l.strip() == "" for l in kept):
        del lines[start - 1:stop]
        return eol.join(lines)
    first = next((i for i, l in enumerate(inside) if is_item(l)), -1)
    if first >= 0:
        body = kept[:first] + written + kept[first:]
    else:
        at = len(kept)
        while at > 0 and kept[at - 1].strip() == "":
            at -= 1
        body = kept[:at] + [""] + written + kept[at:]
    if written:
        after = body.index(written[-1]) + 1
        if after < len(body) and body[after].strip() != "":
            body.insert(after, "")
        elif after >= len(body) and stop < len(lines):
            body.append("")
    lines[start:stop] = body
    return eol.join(lines)


def subsection_range(lines, heading, sub):
    rng = section_range(lines, heading)
    if rng is None:
        return None
    want, start = sub.strip().lower(), -1
    for i in range(*rng):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[i])
        if not m:
            continue
        if start >= 0:
            return start, i
        if len(m.group(1)) == 3 and m.group(2).lower() == want:
            start = i + 1
    return (start, rng[1]) if start >= 0 else None


def subsection_value(text, heading, sub):
    """The first non-empty line under `### sub` in a `## heading` section, or None."""
    lines = split_lines(text)
    rng = subsection_range(lines, heading, sub)
    if rng is None:
        return None
    return next((lines[i].strip() for i in range(*rng) if lines[i].strip()), None)


def set_subsection_value(text, heading, sub, value):
    """Set the value under `### sub` (None removes the subsection); None when there is no such subsection."""
    lines = split_lines(text)
    rng = subsection_range(lines, heading, sub)
    if rng is None:
        return None
    if value is None:
        del lines[rng[0] - 1:rng[1]]
        return eol_of(text).join(lines)
    for i in range(*rng):
        if lines[i].strip():
            lines[i] = value
            return eol_of(text).join(lines)
    lines[rng[0]:rng[0]] = ["", value]
    return eol_of(text).join(lines)


def motivation_of(text):
    """A README's importance (`value`), confidence and reward: the `motivation-` keys, else `### Importance`, `### Confidence` and `### Reward` under `## Motivation` (motivationFrom in projects.js)."""
    fields, _ = frontmatter(text)
    out = {}
    for name, (key, sub) in MOTIVATION.items():
        raw = fields.get(key)
        if raw is None:
            raw = subsection_value(text, "Motivation", sub)
        out[name] = (raw or "").strip() if name == "reward" else scale(raw)
    return out


def list_entry(item):
    """One `## Milestones` or `## Epics` item: `MVP (2026-12-01): notes` -> {name, due, notes} (listEntry in tasks.js)."""
    m = re.match(r"^([^:(]+?)\s*(?:\((\d{4}-\d{2}-\d{2})\))?\s*(?::\s*(.*))?$", item.strip())
    return {"name": m.group(1).strip(), "due": m.group(2) or "", "notes": (m.group(3) or "").strip()} if m else None


def section_heading(key):
    """The `## Heading` a list field may be written under: `blocked-by` -> `Blocked by`."""
    return (key[:1].upper() + key[1:]).replace("-", " ")


def relation_items(text, key):
    """Task names in a `## Blocked by`, `## Blocks` or `## Related` list: plain names or links to the tasks."""
    out = []
    for item in section_items(text, section_heading(key)):
        link = LINK_RE.search(item)
        if link:
            parts = [p for p in re.sub(r"[#?].*$", "", link.group(2)).rstrip("/").split("/") if p not in ("", ".", "..")]
            if parts and parts[-1].lower() == "readme.md":
                parts.pop()
            name = re.sub(r"\.md$", "", parts[-1], flags=re.I) if parts else ""
        else:
            name = item.strip()
        if name and name not in out:
            out.append(name)
    return out


def list_hrefs(fields, text, key, heading):
    """Link targets a README lists under `key` in its frontmatter (comma-separated), else in its `## heading` section."""
    if key in fields:
        return split_list(fields[key])
    return section_links(text, heading)


def add_list_link(text, key, heading, href, title):
    """Add a link to a README list: to its frontmatter field when the file keeps the list there, else to `## heading`."""
    fields, _ = frontmatter(text)
    if key in fields:
        return set_field(text, key, ", ".join(split_list(fields[key]) + [href]))
    return append_to_section(text, heading, "- [%s](%s)" % (re.sub(r"[\[\]]", "", title), href))


def append_to_section(text, heading, line):
    """Add a line at the end of a `## heading` section (created when missing)."""
    eol = eol_of(text)
    lines = split_lines(text)
    want = heading.strip().lower()
    prose = prose_indexes(lines)
    start, stop = -1, len(lines)
    for i in prose:
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[i])
        if not m:
            continue
        if start >= 0 and len(m.group(1)) <= 2:
            stop = i
            break
        if start < 0 and len(m.group(1)) == 2 and m.group(2).lower() == want:
            start = i + 1
    if start < 0:
        while lines and lines[-1] == "":
            lines.pop()
        lines += ["", "## %s" % heading, "", line, ""]
        return eol.join(lines)
    at = stop
    while at > start and lines[at - 1].strip() == "":
        at -= 1
    if at == start:
        lines.insert(at, "")
        lines.insert(at + 1, line)
        if at + 2 < len(lines) and lines[at + 2].strip() != "":
            lines.insert(at + 2, "")
    else:
        lines.insert(at, line)
    return eol.join(lines)


def section_items(text, heading):
    """Text of the top-level list items inside a `## heading` section."""
    lines = split_lines(text)
    want = heading.strip().lower()
    start, out = -1, []
    for i in prose_indexes(lines):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[i])
        if m:
            if start >= 0 and len(m.group(1)) <= 2:
                break
            if start < 0 and len(m.group(1)) == 2 and m.group(2).lower() == want:
                start = i
            continue
        item = re.match(r"^[-*+]\s+(.+?)\s*$", lines[i]) if start >= 0 else None
        if item:
            out.append(item.group(1))
    return out


LINK_RE = re.compile(r'\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)')


def section_links(text, heading):
    """Targets of the Markdown links inside a `## heading` section (sectionLinks in markdown.js)."""
    lines = split_lines(text)
    want = heading.strip().lower()
    inside, out = False, []
    for i in prose_indexes(lines):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[i])
        if m:
            if inside and len(m.group(1)) <= 2:
                break
            if not inside and len(m.group(1)) == 2 and m.group(2).lower() == want:
                inside = True
            continue
        if inside:
            out += [link.group(2) for link in LINK_RE.finditer(lines[i])]
    return out


def sub_project_links(text, heading):
    """The first link of each list item in a project README's `## heading` section (subProjectLinks in projects.js)."""
    out = []
    for item in section_items(text, heading):
        link = LINK_RE.search(item)
        if link:
            out.append(link.group(2))
    return out


def linked_path(from_dir, href):
    """The workspace path a link names, relative to the folder `from_dir` or, starting with `/`, to the workspace
    root. None for URLs and paths outside the root."""
    if re.match(r"^[a-z][\w+.-]*:", href, re.I) or href.startswith("#") or href.startswith("//"):
        return None
    clean = unquote(href.split("#")[0].split("?")[0])
    parts = [] if clean.startswith("/") or not from_dir else from_dir.split("/")
    for part in clean.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) or None


def linked_folder(from_dir, href):
    """The workspace path of the folder a link names (see linked_path). A link to a Markdown file names its folder."""
    path = linked_path(from_dir, href)
    if path and path.lower().endswith(".md"):
        path = path.rpartition("/")[0]
    return path or None


def folder_href(from_dir, folder):
    """A link from the README in folder `from_dir` to the folder `folder` (workspace paths): `./home-automation/`."""
    rel = posixpath.relpath(folder, from_dir or ".")
    return (rel if rel.startswith("..") else "./" + rel) + "/"


# ---- The parts of a task or project file the MCP tools read and write besides the frontmatter ----

CHECK_MARKS = {"open": " ", "doing": "/", "done": "x", "cancelled": "-", "question": "?"}
CHECK_ITEM_RE = re.compile(r"^(\s*[-*+]\s+\[)([ xX/?-])(\])(.*)$")
TASK_SECTIONS = ("Files", "Blocked by", "Blocks", "Related")  # a task's sections that hold fields, not notes
PROJECT_SECTIONS = ("Projects", "Tasks", "Files", "Milestones", "Epics", "Motivation")


def checklist_items(text):
    """The checklist lines, in order: [{index (from 1), state, text, line}] (checklist in markdown.js)."""
    lines = split_lines(text)
    out = []
    for i in prose_indexes(lines):
        m = CHECK_ITEM_RE.match(lines[i])
        if m:
            out.append({"index": len(out) + 1, "state": CHECK_STATES[m.group(2)], "text": m.group(4).strip(), "line": i})
    return out


def set_check_states(text, states):
    """Set the state of checklist items: {index: state}, indexes as checklist_items gives them."""
    lines = split_lines(text)
    at = {item["index"]: item["line"] for item in checklist_items(text)}
    for index, state in states.items():
        m = CHECK_ITEM_RE.match(lines[at[index]])
        lines[at[index]] = m.group(1) + CHECK_MARKS[state] + m.group(3) + m.group(4)
    return eol_of(text).join(lines)


def add_check_items(text, items):
    """Add checklist lines, [(text, state)], after the last checklist item, or at the end of the file."""
    eol, lines = eol_of(text), split_lines(text)
    new = ["- [%s] %s" % (CHECK_MARKS[state], item) for item, state in items]
    last = max((item["line"] for item in checklist_items(text)), default=-1)
    if last >= 0:
        lines[last + 1:last + 1] = new
    else:
        while lines and lines[-1] == "":
            lines.pop()
        lines += [""] + new + [""]
    return eol.join(lines)


def notes_of(text, sections):
    """The free text of a file: after the frontmatter and the `# title`, without the sections that hold fields."""
    lines = split_lines(frontmatter(text)[1])
    for i in prose_indexes(lines):
        if re.match(r"^#\s+\S", lines[i]):
            del lines[i]
            break
    for heading in sections:
        rng = section_range(lines, heading)
        while rng is not None:
            del lines[rng[0] - 1:rng[1]]
            rng = section_range(lines, heading)
    return "\n".join(lines).strip()


def set_notes(text, notes, sections):
    """Replace a file's free text (see notes_of): the frontmatter, the `# title` and the `sections` that hold
    fields stay, in their order; `notes` go between the title and those sections."""
    eol, lines = eol_of(text), split_lines(text)
    end = frontmatter_end(lines)
    head, body = lines[:end + 1], lines[end + 1:]
    title = next((i for i in prose_indexes(body) if re.match(r"^#\s+\S", body[i])), None)
    out = head + (body[:title + 1] if title is not None else [])
    blocks = []
    for heading in sections:
        rng = section_range(body, heading)
        if rng is not None:
            block = body[rng[0] - 1:rng[1]]
            while block and not block[-1].strip():
                block.pop()
            blocks.append((rng[0], block))
    if notes.strip():
        out += [""] + split_lines(notes.strip())
    for _, block in sorted(blocks):
        out += [""] + block
    return eol.join(out + [""])


def files_of(fields, text):
    """Attached files: the `files` field (paths or URLs), else the links under `## Files`: [{href, text}]."""
    if "files" in fields:
        return [{"href": href, "text": ""} for href in split_list(fields["files"])]
    out = []
    for item in section_items(text, "Files"):
        link = LINK_RE.search(item)
        out.append({"href": link.group(2), "text": link.group(1)} if link else {"href": item.strip(), "text": ""})
    return out


def set_files(text, files):
    """Write the attached files where the file keeps them: its `files` field, else `## Files` links."""
    if "files" in frontmatter(text)[0]:
        return set_field(text, "files", ", ".join(f["href"] for f in files) or None)
    return set_section_items(text, "Files", ["[%s](%s)" % (re.sub(r"[\[\]]", "", f["text"] or f["href"].rstrip("/").rsplit("/", 1)[-1]),
                                                         f["href"]) for f in files])


def set_title(text, title):
    """Set the title where the file keeps it: its `title` field, else its first `# heading` (added when missing)."""
    if "title" in frontmatter(text)[0]:
        return set_field(text, "title", title)
    eol, lines = eol_of(text), split_lines(text)
    end = frontmatter_end(lines)
    for i in prose_indexes(lines):
        if i > end and re.match(r"^#\s+\S", lines[i]):
            lines[i] = "# %s" % title
            return eol.join(lines)
    lines[end + 1:end + 1] = ["# %s" % title, ""] if end < 0 else ["", "# %s" % title]
    return eol.join(lines)


def remove_section_items(text, heading, picks):
    """Remove the top-level list items of a `## heading` section for which picks(item text) is true, with the
    indented lines under them."""
    lines = split_lines(text)
    rng = section_range(lines, heading)
    if rng is None:
        return text
    start, stop = rng
    kept, i = [], start
    while i < stop:
        m = re.match(r"^[-*+]\s+(.+?)\s*$", lines[i])
        if m and picks(m.group(1)):
            i += 1
            while i < stop and lines[i].strip() and lines[i][:1] in (" ", "\t"):
                i += 1
            continue
        kept.append(lines[i])
        i += 1
    return eol_of(text).join(lines[:start] + kept + lines[stop:])


def listed_folders(owner, text):
    """The project folders a README (of project `owner`, "" for the root) lists: its `projects` field, else the
    links under `## Projects`."""
    fields, _ = frontmatter(text)
    if "projects" in fields:
        hrefs = split_list(fields["projects"])
    else:
        hrefs = sub_project_links(text, "Projects")
    out = []
    for href in hrefs:
        folder = linked_folder(owner, href)
        if folder and folder not in out:
            out.append(folder)
    return out


def unlist_projects(text, owner, folders):
    """A README (of project `owner`, "" for the root) without its links to the project folders in `folders`."""
    fields, _ = frontmatter(text)
    if "projects" in fields:
        keep = [h for h in split_list(fields["projects"]) if linked_folder(owner, h) not in folders]
        text = set_field(text, "projects", ", ".join(keep) or None)

    def picks(item):
        link = LINK_RE.search(item)
        return bool(link) and linked_folder(owner, link.group(2)) in folders
    return remove_section_items(text, "Projects", picks)


def unlist_task(text, project, task_file):
    """A project README without its links to one task: `tasks/x.md`, or `tasks/x/README.md` or its folder."""
    def key(path):
        return re.sub(r"/readme\.md$", "", (path or "").lower()).rstrip("/")
    want = key(task_file)

    def hits(href):
        return key(linked_path(project, href)) == want
    fields, _ = frontmatter(text)
    if "tasks" in fields:
        keep = [h for h in split_list(fields["tasks"]) if not hits(h)]
        text = set_field(text, "tasks", ", ".join(keep) or None)

    def picks(item):
        link = LINK_RE.search(item)
        return bool(link) and hits(link.group(2))
    return remove_section_items(text, "Tasks", picks)


def milestone_rewards(text, heading="Milestones"):
    """Notes of milestones (or epics) from the README's `## Milestones` list: `- MVP: waitlist open`."""
    out = {}
    for item in section_items(text, heading):
        e = list_entry(item)
        if e and e["notes"] and e["name"] not in out:
            out[e["name"]] = e["notes"]
    return out


def efforts_from(value):
    """Effort sizes with points, in order: `S=1, M=3, L=5`, or bare numbers `1, 2, 3, 5, 8`. Points are whole numbers
    from 1 to 10; others are rounded into that range (effortsFrom in tasks.js)."""
    out = []
    for i, item in enumerate(split_list(value or DEFAULT_EFFORTS)):
        m = re.match(r"^(.+?)\s*=\s*(\d+(?:\.\d+)?)$", item)
        name = m.group(1) if m else item
        given = float(m.group(2)) if m else float(item) if re.match(r"^\d+(\.\d+)?$", item) else i + 1
        points = min(MAX_POINTS, max(MIN_POINTS, js_round(given)))
        if not any(e["name"] == name for e in out):
            out.append({"name": name, "points": points})
    return out


def scale(value):
    """A 1 to 5 rating from the frontmatter, or None."""
    v = (value or "").strip()
    return int(v) if v in ("1", "2", "3", "4", "5") else None


def status_dates(model, fields, old_status, new_status, day):
    """The date fields a status change sets (value) or clears (None): `started` the first time the task becomes
    active, `finished` when it moves from an open or active status to a closed one, removed when it is reopened."""
    out = {}
    before, after = status_kind(model, old_status), status_kind(model, new_status)
    if after == "active" and not fields.get("started"):
        out["started"] = day
    if after == "closed" and (before != "closed" or not fields.get("finished")):
        out["finished"] = day
    if after != "closed" and "finished" in fields:
        out["finished"] = None
    return out


def slugify(title):
    text = unicodedata.normalize("NFKD", title.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[\W_]+", "-", text, flags=re.UNICODE).strip("-")
    return text[:60].strip("-") or "untitled"


def split_list(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def project_model(fields, text=""):
    """Statuses, labels, milestones, epics and priorities a project README declares (defaults when it declares none).

    Task statuses: `task-statuses-open` (board order; any after the first counts as in progress) and
    `task-statuses-closed`.
    Milestones and epics: the frontmatter list, else the README's `## Milestones` and `## Epics` lists (`text`)."""
    given = list(dict.fromkeys(split_list(fields.get("task-statuses-open"))))
    closed_given = list(dict.fromkeys(split_list(fields.get("task-statuses-closed"))))
    open_ = given or [s for s in OPEN_STATUSES if s not in closed_given]
    closed = [s for s in (closed_given or list(CLOSED_STATUSES)) if s not in open_]
    active = open_[1:]
    statuses = (open_ or ["todo"]) + closed
    initial = statuses[0]
    milestones, seen = [], set()
    if "milestones" in fields or not text:
        for item in split_list(fields.get("milestones")):
            m = re.match(r"^(.*?)\s*\((\d{4}-\d{2}-\d{2})\)$", item)
            name = m.group(1) if m else item
            if name and name not in seen:
                seen.add(name)
                milestones.append({"name": name, "due": m.group(2) if m else ""})
    else:
        for item in section_items(text, "Milestones"):
            e = list_entry(item)
            if e and e["name"] not in seen:
                seen.add(e["name"])
                milestones.append({"name": e["name"], "due": e["due"]})
    if "epics" in fields or not text:
        epic_names = split_list(fields.get("epics"))
    else:
        epic_names = [e["name"] for e in (list_entry(i) for i in section_items(text, "Epics")) if e]
    epic_notes = milestone_rewards(text, "Epics") if text else {}
    epics = [dict({"name": name}, **({"notes": epic_notes[name]} if name in epic_notes else {}))
             for name in dict.fromkeys(epic_names)]
    priorities = list(dict.fromkeys(split_list(fields.get("task-priorities")))) or list(DEFAULT_PRIORITIES)
    return {"statuses": statuses, "active": active, "closed": closed, "initial": initial,
            "labels": split_list(fields.get("task-labels")), "milestones": milestones, "epics": epics,
            "priorities": priorities, "parent": "", "efforts": efforts_from(fields.get("task-efforts"))}


def status_lists(model):
    """{"open": [...], "closed": [...]}: a model's open statuses (the first is where new tasks start) and closed ones."""
    return {"open": [s for s in model["statuses"] if s not in model["closed"]], "closed": list(model["closed"])}


def status_kind(model, status):
    return "closed" if status in model["closed"] else "active" if status in model["active"] else "open"


def valid_date(value):
    try:
        datetime.datetime.strptime(value, "%Y-%m-%d")
        return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", value))
    except ValueError:
        return False


# ---- Motivation engine: the Python twin of taski_src/motivation.js ----
# Pure functions of a project's files and a date: what to work on next (with reasons), how each project is
# moving, how it stands against its goal (traction, goal fit, Temporal Motivation Theory factors), which rules
# fire (insights) and when each milestone lands at the current pace. Keep the rules, weights and wording in
# step with motivation.js, so agents and the app tell the same story.

STAGNANT_DAYS = 14     # days without a finished task before a project counts as stagnating
ABANDONED_DAYS = 30    # days without any activity before a project may be abandoned
STUCK_DAYS = 14        # days a task may stay in progress before it counts as stuck
PACE_DAYS = 28         # days of history the pace (points per day) is measured over
TRACTION_DAYS = 14     # days in each half of the traction comparison
MAX_ACTIVE = 3         # tasks in progress at once before "too much at once"
WEEKS = 8              # weeks in the finished-per-week series
STREAK_WEEKS = 52      # weeks looked back for the streak
GAMMA = 0.02           # how much each day of delay weakens motivation
NO_MILESTONE_DAYS = 60  # D when there is no next milestone
ON_TRACK_FITS = (0.4, 0.7, 1, 1.5)  # fit at which the on-track score reaches 2, 3, 4 and 5
WEIGHTS = {
    "priorityTop": 40, "priorityNone": 5, "overdue": 25, "dueIn3": 18, "dueIn7": 10,
    "nextMilestone": 20, "milestoneSoon": 10, "milestoneOverdue": 15, "unblocksEach": 8, "unblocksMax": 24,
    "inProgress": 12, "valueBase": 0.7, "valueStep": 0.1, "smallWin": 12, "largeNoSteps": -8,
}
WAITING_RE = re.compile(r"block|wait|hold", re.I)  # open statuses that wait on something: not ready
DROPPED_RE = re.compile(r"cancel|drop|won'?t|wont|reject|abandon|duplicate|obsolete", re.I)  # closed but not delivered
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LEVERS = ("expectancy", "value", "delay", "focus")
# What pulling each lever means, for a coach (the same words as LEVER_HINTS in motivation.js).
LEVER_HINTS = {
    "expectancy": "Show the progress made and offer one small, sure win.",
    "value": "Reconnect the work with its reward, or ask what would make it worth it.",
    "delay": "Bring a reward closer: a nearer, smaller milestone.",
    "focus": "One thing at a time: finish or park a task before starting another.",
}


def day_number(day):
    return datetime.date.fromisoformat(day).toordinal()


def days_between(start, end):
    return day_number(end) - day_number(start)


def add_days(day, n):
    return datetime.date.fromordinal(day_number(day) + n).isoformat()


def js_round(n):
    """Math.round: halves go up."""
    return int(math.floor(n + 0.5))


def round1(n):
    return math.floor(n * 10 + 0.5) / 10


def round2(n):
    return math.floor(n * 100 + 0.5) / 100


def num(n):
    """A number the way JavaScript prints it: 2, not 2.0."""
    return str(int(n)) if float(n) == int(n) else repr(n)


def plural(n, word):
    return "%s %s%s" % (num(n), word, "" if n == 1 else "s")


def engine_project(name, model, readme_text, tasks):
    """The project as the engine reads it. `tasks` are task summaries (see McpServer.task_summary) with relations linked."""
    fields, _ = frontmatter(readme_text)
    rewards = milestone_rewards(readme_text)
    goal = motivation_of(readme_text)
    clean = []
    for t in tasks:
        t = dict(t)
        for key in ("created", "started", "finished"):
            t[key] = t[key].strip() if DATE_RE.match(t[key].strip()) else ""
        clean.append(t)
    status_order = {s: i for i, s in enumerate(model["statuses"])}
    kind_order = {"active": 0, "open": 1, "closed": 2}

    def priority_order(t):
        rank = priority_rank(model, t["priority"])
        return len(model["priorities"]) + 2 if rank == 0 else rank

    # The app's board order, so "the first two tasks" read the same in both.
    clean.sort(key=lambda t: (kind_order[t["kind"]] * 1000 + status_order.get(t["status"], 999), priority_order(t),
                              t["due"] or "9999", t["title"].casefold()))
    return {
        "path": name,
        "status": fields.get("status") or "active",
        "value": goal["value"] or 0,
        "confidence": goal["confidence"] or 0,
        "reward": goal["reward"],
        "model": model,
        "milestones": [dict(m, reward=rewards.get(m["name"], "")) for m in model["milestones"]],
        "tasks": clean,
    }


def priority_rank(model, priority):
    if not priority:
        return 0
    return model["priorities"].index(priority) + 1 if priority in model["priorities"] else len(model["priorities"]) + 1


def rank_or_none(p, t):
    return priority_rank(p["model"], t["priority"]) or 999


def is_delivered(t):
    return t["kind"] == "closed" and not DROPPED_RE.search(t["status"])


def is_ready(t):
    return t["kind"] != "closed" and not t["blocked"] and not WAITING_RE.search(t["status"])


def is_working(t):
    """Being worked on: an open status after the first that does not wait on something (isWorking in motivation.js)."""
    return t["kind"] == "active" and not WAITING_RE.search(t["status"])


def points_of(p, t):
    """A task's effort points, or the middle size when it has none, so unsized tasks still count."""
    sizes = p["model"]["efforts"]
    own = next((e["points"] for e in sizes if e["name"] == t["effort"]), 0)
    if own:
        return own
    return sizes[(len(sizes) - 1) // 2]["points"] if sizes else 1


def is_small(p, t):
    sizes = p["model"]["efforts"]
    return bool(t["effort"]) and len(sizes) > 1 and t["effort"] == sizes[0]["name"]


def is_large_without_steps(p, t):
    sizes = p["model"]["efforts"]
    return bool(t["effort"]) and len(sizes) > 1 and t["effort"] == sizes[-1]["name"] and t["progress"]["total"] == 0


def last_touched(t):
    return max([d for d in (t["finished"], t["started"], t["created"]) if d] or [""])


def milestone_forecast(p, m, today, pace):
    """How a milestone is going, when it lands at the current pace (points per day), and how to make its date."""
    tasks = [t for t in p["tasks"] if t["milestone"] == m["name"] and not (t["kind"] == "closed" and not is_delivered(t))]
    done = [t for t in tasks if is_delivered(t)]
    points = sum(points_of(p, t) for t in tasks)
    points_done = sum(points_of(p, t) for t in done)
    points_left = points - points_done
    due = m.get("due") or ""
    days_left = days_between(today, due) if due else 0
    projected = add_days(today, math.ceil(points_left / pace)) if points_left > 0 and pace > 0 else ""
    if not tasks:
        state = "empty"
    elif points_left == 0:
        state = "done"
    elif due and days_left < 0:
        state = "overdue"
    elif not pace:
        state = "no-pace" if due else "no-date"
    elif not due:
        state = "no-date"
    else:
        state = "on-track" if projected <= due else "late"
    pace_needed = points_left / max(days_left, 1) if due and points_left > 0 else 0
    by_day = {}
    for t in done:
        if t["finished"]:
            e = by_day.setdefault(t["finished"], [0, 0])
            e[0] += points_of(p, t)
            e[1] += 1
    burnup, sum_p, sum_t = [], 0, 0
    for day in sorted(by_day):
        sum_p += by_day[day][0]
        sum_t += by_day[day][1]
        burnup.append({"day": day, "points": sum_p, "tasks": sum_t})

    def recent(day):
        return bool(day) and day <= today and days_between(day, today) < TRACTION_DAYS

    fix = None
    if state in ("late", "overdue"):
        cut_points = math.ceil(points_left - pace * max(days_left, 0)) if state == "late" else 0
        candidates = sorted((t for t in tasks if t["kind"] != "closed" and not is_working(t)),
                            key=lambda t: (-rank_or_none(p, t), -points_of(p, t), t["title"].casefold()))
        cut_tasks, cut = [], 0
        for t in candidates:
            if cut >= cut_points:
                break
            cut_tasks.append(t["path"])
            cut += points_of(p, t)
        enough = cut >= cut_points
        fix = {"move_to": projected, "cut_points": cut_points if enough else 0, "cut_tasks": cut_tasks if enough else []}
    starts = sorted(d for t in tasks for d in (t["created"], t["finished"]) if d)
    return {
        "name": m["name"], "due": due, "reward": m.get("reward") or "",
        "total": len(tasks), "done": len(done), "left": len(tasks) - len(done),
        "points": points, "points_done": points_done, "points_left": points_left,
        "pace": pace, "pace_needed": pace_needed, "fit": round2(pace / pace_needed) if pace_needed else None,
        "projected": projected, "state": state,
        "days_late": days_between(due, projected) if projected and due and projected > due else 0,
        "added": sum(points_of(p, t) for t in tasks if recent(t["created"])),
        "done_recently": sum(points_of(p, t) for t in done if recent(t["finished"])),
        "reached": burnup[-1]["day"] if state == "done" and burnup else "",
        "fix": fix,
        "burnup": burnup, "start": starts[0] if starts else today,
    }


def project_signals(p, today):
    """Everything the engine knows about one project on a given day."""
    tasks = p["tasks"]
    open_tasks = [t for t in tasks if t["kind"] != "closed"]
    delivered = [t for t in tasks if is_delivered(t) and t["finished"] and t["finished"] <= today]

    def ago(day):
        return days_between(day, today)

    def in_last(start, stop):
        return [t for t in delivered if start <= ago(t["finished"]) < stop]

    def points_in(items):
        return sum(points_of(p, t) for t in items)

    last_finished = max([t["finished"] for t in delivered] or [""])
    last_activity = max([d for d in (last_touched(t) for t in tasks) if d and d <= today] or [""])
    pace = points_in(in_last(0, PACE_DAYS)) / PACE_DAYS
    weeks = []
    for w in range(WEEKS - 1, -1, -1):
        week = in_last(w * 7, w * 7 + 7)
        weeks.append({"week": add_days(today, -(w * 7 + 6)), "tasks": len(week), "points": points_in(week)})
    streak = 0
    while streak < STREAK_WEEKS and in_last(streak * 7, streak * 7 + 7):
        streak += 1
    recent = points_in(in_last(0, TRACTION_DAYS))
    previous = points_in(in_last(TRACTION_DAYS, TRACTION_DAYS * 2))
    if not recent and not previous:
        trend = "none"
    elif not previous or recent >= previous * 1.25:
        trend = "up"
    elif recent <= previous * 0.75:
        trend = "down"
    else:
        trend = "flat"
    milestones = [milestone_forecast(p, m, today, pace) for m in p["milestones"]]
    s = {
        "project": p["path"], "health": "steady", "health_reason": "",
        "open": len(open_tasks),
        "ready": sum(1 for t in open_tasks if is_ready(t)),
        "active": sum(1 for t in open_tasks if is_working(t)),
        "blocked": sum(1 for t in open_tasks if not is_ready(t) and not is_working(t)),
        "overdue": sum(1 for t in open_tasks if t["due"] and t["due"] < today),
        "last_finished": last_finished,
        "days_since_finished": ago(last_finished) if last_finished else None,
        "days_since_activity": ago(last_activity) if last_activity else None,
        "done7": len(in_last(0, 7)), "done30": len(in_last(0, 30)), "done_prev30": len(in_last(30, 60)),
        "points30": points_in(in_last(0, 30)), "points_prev30": points_in(in_last(30, 60)),
        "pace": pace,
        "traction": {"recent": recent, "previous": previous, "trend": trend},
        "streak": streak,
        "wins": sorted(sorted(in_last(0, 7), key=lambda t: t["title"].casefold()), key=lambda t: t["finished"], reverse=True),
        "weeks": weeks,
        "large_without_steps": [t for t in open_tasks if is_large_without_steps(p, t)],
        "stuck": [t for t in open_tasks if is_working(t) and t["started"] and ago(t["started"]) > STUCK_DAYS],
        "milestones": milestones,
        "next_milestone": next((f for f in milestones if f["state"] not in ("done", "empty")), None),
        "value": p["value"], "confidence": p["confidence"], "reward": p["reward"],
        "motivation": None,
    }
    s["health"], s["health_reason"] = health(p, s)
    s["motivation"] = motivation(s, today)
    return s


def health(p, s):
    """One word for how a project is doing; the first rule that matches wins."""
    if p["status"] in ("paused", "archived"):
        return "inactive", "project %s" % p["status"]
    if not s["open"]:
        return "finished", "no open tasks"
    if s["days_since_activity"] is not None and s["days_since_activity"] >= ABANDONED_DAYS:
        return "abandoned", "nothing created, started or finished for %s" % plural(s["days_since_activity"], "day")
    late = next((f for f in s["milestones"] if f["state"] == "overdue"), None)
    if late:
        return "overdue-milestone", "%s was due %s, %s left" % (late["name"], late["due"], plural(late["left"], "task"))
    quiet = s["days_since_activity"] if s["days_since_finished"] is None else s["days_since_finished"]
    if quiet is not None and quiet >= STAGNANT_DAYS:
        if s["last_finished"]:
            return "stagnating", "no task finished for %s" % plural(quiet, "day")
        return "stagnating", "no task finished yet, %s since the last change" % plural(quiet, "day")
    if s["done_prev30"] >= 2 and s["points30"] * 2 < s["points_prev30"]:
        return "slowing", "%s points in 30 days, %s the 30 before" % (num(s["points30"]), num(s["points_prev30"]))
    if s["done7"]:
        return "moving", "%d finished this week" % s["done7"]
    if s["last_finished"]:
        return "steady", "last finished %s ago" % plural(s["days_since_finished"], "day")
    return "steady", "nothing finished yet"


def motivation(s, today):
    """M = (E × V) / (1 + Γ × D) for a live project (Temporal Motivation Theory), with its weakest factor."""
    if s["health"] in ("inactive", "finished"):
        return None
    nxt = s["next_milestone"]
    fit = nxt["fit"] if nxt else None
    if fit is not None:
        evidence = min(1, max(0.5, fit))
    else:
        evidence = 0.6 if s["health"] in ("stagnating", "abandoned") else 1
    # What the pace says, 1 to 5 like the confidence; None without a dated next milestone or a pace.
    on_track = 1 + sum(1 for f in ON_TRACK_FITS if fit >= f) if fit is not None and nxt["pace"] > 0 else None
    expectancy = round2(((s["confidence"] or 3) / 5) * evidence)
    value = round2(min(1, (s["value"] or 3) / 5 + (0.1 if s["reward"] else 0)))
    landing = (nxt["projected"] or nxt["due"]) if nxt else ""
    delay = max(0, days_between(today, landing)) if landing else NO_MILESTONE_DAYS
    scatter = max(0, s["active"] - 1) / MAX_ACTIVE
    gamma = round2(GAMMA * (1 + scatter))
    focus = round2(1 / (1 + scatter))
    factors = {"expectancy": expectancy, "value": value, "delay": 1 / (1 + GAMMA * delay), "focus": focus}
    lever = "expectancy"
    for k in LEVERS[1:]:
        if factors[k] < factors[lever]:
            lever = k
    return {"score": js_round(100 * expectancy * value / (1 + gamma * delay)), "expectancy": expectancy,
            "evidence": round2(evidence), "on_track": on_track, "value": value, "delay": delay, "gamma": gamma, "focus": focus, "lever": lever}


def project_insights(p, s, today, limit=3):
    """The rules, applied to one project's signals: at most `limit`, most severe first."""
    if s["health"] in ("inactive", "finished"):
        return []
    out = []

    def names(items):
        return " and ".join('"%s"' % t["title"] for t in items[:2]) + (" and %d more" % (len(items) - 2) if len(items) > 2 else "")

    def add(rule, severity, goal, title, detail, suggestion, tasks=()):
        out.append({"id": rule, "severity": severity, "goal": goal, "title": title, "detail": detail,
                    "suggestion": suggestion, "tasks": [t["path"] for t in tasks]})

    ready = [t for t in p["tasks"] if is_ready(t)]
    value = s["value"]
    if s["health"] == "abandoned":
        add("possibly-abandoned", 2, True, "Nothing happened for %d days" % s["days_since_activity"],
            ("Importance is %d of 5, and %d tasks are still open." % (value, s["open"])) if value
            else "No importance is set, and %d tasks are still open." % s["open"],
            "Decide: pause the project, or pick one task for this week." if value
            else "Decide: pause the project, or set its value and pick one task for this week.")
    overdue = next((f for f in s["milestones"] if f["state"] == "overdue"), None)
    if overdue:
        add("milestone-overdue", 3, True, "%s is overdue" % overdue["name"],
            "It was due %s; %d of %d tasks are left." % (overdue["due"], overdue["left"], overdue["total"]),
            "Move the date to %s (where the current pace lands), or cut tasks from it to the next milestone." % overdue["fix"]["move_to"]
            if overdue["fix"] and overdue["fix"]["move_to"]
            else "Move the date to one you can keep, or cut tasks from it to the next milestone.")
    late = next((f for f in s["milestones"] if f["state"] == "late"), None)
    if late:
        fix = late["fix"]
        add("milestone-late", 2, True, "%s lands %d days late at this pace" % (late["name"], late["days_late"]),
            "Projected %s, due %s: %s points left, %s done a week, %s needed." % (
                late["projected"], late["due"], num(round1(late["points_left"])), num(round1(late["pace"] * 7)),
                num(round1(late["pace_needed"] * 7))),
            "Move %s out (%s), or move the date to %s." % (plural(fix["cut_points"], "point"), plural(len(fix["cut_tasks"]), "task"), fix["move_to"])
            if fix["cut_tasks"] else "Finish its smallest tasks first, or move the date to %s." % fix["move_to"],
            [t for t in p["tasks"] if t["path"] in fix["cut_tasks"]])
    nxt = s["next_milestone"]
    # Only when some of it is older than the window: a brand-new milestone is all "added".
    if nxt and nxt["added"] >= 3 and nxt["added"] > nxt["done_recently"] and nxt["added"] < nxt["points"]:
        add("scope-growing", 2, True, "%s grows faster than it gets done" % nxt["name"],
            "%s points were added to it in %d days, %s finished." % (num(nxt["added"]), TRACTION_DAYS, num(nxt["done_recently"])),
            "Put new tasks in a later milestone, or accept a later date.")
    if s["health"] == "stagnating" and (not value or value >= 3):
        win = smallest_win(p, ready, s)
        days = s["days_since_finished"] if s["days_since_finished"] is not None else s["days_since_activity"]
        add("progress-starvation", 3 if value >= 4 else 2, False, "No progress for %d days" % days,
            "%s no task was finished%s." % ("Importance is %d of 5, but" % value if value else "Still",
                                            " since %s" % s["last_finished"] if s["last_finished"] else " yet"),
            'Finish one small task with a visible result: "%s".' % win["title"] if win
            else "Pick or write one task you can finish today.", [win] if win else [])
    tr = s["traction"]
    if tr["trend"] == "down" and tr["previous"] >= 3 and s["health"] not in ("stagnating", "abandoned"):
        add("losing-traction", 2, False, "Losing traction",
            "%s points finished in %d days, %s the %d before." % (num(tr["recent"]), TRACTION_DAYS, num(tr["previous"]), TRACTION_DAYS),
            "Look at what got in the way, and finish one small task to get going again.")
    large = s["large_without_steps"]
    if large:
        add("large-without-steps", 2, False, "%s with no next step" % plural(len(large), "large task"),
            "%s %s the largest size, with no checklist." % (names(large), "is" if len(large) == 1 else "are"),
            "Split each into steps you can finish in a day, as a checklist or as smaller tasks.", large)
    stuck = s["stuck"]
    if stuck:
        add("stuck-in-progress", 2, False, "%s in progress for over %d days" % (plural(len(stuck), "task"), STUCK_DAYS),
            "%s started long ago and %s still open." % (names(stuck), "is" if len(stuck) == 1 else "are"),
            "Name what blocks it, split off the part that is done, or move it back to the backlog.", stuck)
    if s["open"] and not s["ready"]:
        add("all-blocked", 3, False, "Every open task is blocked", "%d open tasks, none can start." % s["open"],
            "Work on a blocker, even in another project, or remove a blocker that no longer holds.")
    if s["active"] > MAX_ACTIVE:
        add("too-much-at-once", 1, False, "%d tasks in progress at once" % s["active"],
            "More than %d open fronts spread the effort thin." % MAX_ACTIVE, "Finish or park one before starting another.")
    if value >= 4 and not s["reward"]:
        add("reward-unclear", 1, True, "The reward is not written down",
            "Importance is %d of 5, but what finishing gives you is not said." % value,
            "Write one line in Settings › Motivation › Reward: what you get when this is done.")
    if s["confidence"] and s["confidence"] <= 2:
        add("low-confidence", 1, True, "Low confidence you can reach the goal", "Confidence is %d of 5." % s["confidence"],
            "Next, pick the task that would most reduce the doubt: a test, a question, a prototype.")
    out.sort(key=lambda i: -i["severity"])  # stable, like Array.prototype.sort
    return out[:limit]


def smallest_win(p, ready, s):
    """A ready task of the smallest size, in the next milestone if possible."""
    nxt = s["next_milestone"]["name"] if s["next_milestone"] else None
    ranked = sorted(ready, key=lambda t: (points_of(p, t), 0 if nxt is not None and t["milestone"] == nxt else 1, rank_or_none(p, t)))
    return ranked[0] if ranked else None


def rank_tasks(p, s, today):
    """Tasks the project can work on now, best first, each with its score and at most three reasons."""
    if s["health"] == "inactive":
        return []
    model = p["model"]
    n = len(model["priorities"])
    nxt = s["next_milestone"]
    share = nxt["points_done"] / nxt["points"] if nxt and nxt["points"] else 0
    stuck_project = s["health"] in ("stagnating", "abandoned")
    multiplier = WEIGHTS["valueBase"] + WEIGHTS["valueStep"] * s["value"] if s["value"] else 1
    out = []
    for t in (t for t in p["tasks"] if is_ready(t)):
        parts = []

        def add(weight, why):
            if weight:
                parts.append((weight, why))

        rank = priority_rank(model, t["priority"])
        if rank == 0:
            add(WEIGHTS["priorityNone"], "")
        else:
            add(js_round(WEIGHTS["priorityTop"] * (n - min(rank, n + 1) + 1) / n), "%s priority" % t["priority"] if rank == 1 else "")
        if t["due"] and DATE_RE.match(t["due"]) and valid_date(t["due"]):
            d = days_between(today, t["due"])
            if d < 0:
                add(WEIGHTS["overdue"], "overdue %s" % plural(-d, "day"))
            elif d <= 3:
                add(WEIGHTS["dueIn3"], "due today" if d == 0 else "due in %s" % plural(d, "day"))
            elif d <= 7:
                add(WEIGHTS["dueIn7"], "due in %d days" % d)
        if nxt and t["milestone"] == nxt["name"]:
            add(js_round(WEIGHTS["nextMilestone"] * (0.5 + share)), "moves %s (%d of %d)" % (nxt["name"], nxt["done"], nxt["total"]))
            if nxt["state"] == "overdue":
                add(WEIGHTS["milestoneOverdue"], "%s is overdue" % nxt["name"])
            elif nxt["due"] and days_between(today, nxt["due"]) <= 14:
                add(WEIGHTS["milestoneSoon"], "%s due in %d days" % (nxt["name"], days_between(today, nxt["due"])))
        waiting = sum(1 for r in t["blocks"] if not r["closed"])
        if waiting:
            add(min(WEIGHTS["unblocksEach"] * waiting, WEIGHTS["unblocksMax"]), "unblocks %s" % plural(waiting, "task"))
        if is_working(t):
            add(WEIGHTS["inProgress"], "in progress since %s" % t["started"] if t["started"] else "in progress")
        if stuck_project and is_small(p, t):
            add(WEIGHTS["smallWin"], "small, visible result")
        if is_large_without_steps(p, t):
            add(WEIGHTS["largeNoSteps"], "large, no steps yet")
        raw = sum(w for w, _ in parts)
        add(js_round(raw * (multiplier - 1)),
            "high-value project" if s["value"] >= 4 else "low-value project" if s["value"] and s["value"] <= 2 else "")
        reasons = [why for _, why in sorted((x for x in parts if x[1]), key=lambda x: -abs(x[0]))][:3]
        out.append({"task": t, "project": p["path"], "score": sum(w for w, _ in parts), "reasons": reasons})
    out.sort(key=lambda r: (-r["score"], r["task"]["title"].casefold()))
    return out


def analyze(projects, today, limit=5, per_project=2):
    """The engine over many projects: a report per project that is not archived, and the best next tasks across
    them (at most `per_project` from each, so one big project does not fill the list)."""
    reports = []
    for p in projects:
        if p["status"] == "archived":
            continue
        s = project_signals(p, today)
        reports.append({"project": p, "signals": s, "insights": project_insights(p, s, today),
                        "next": rank_tasks(p, s, today)})
    best = sorted((r for rep in reports for r in rep["next"][:per_project]), key=lambda r: -r["score"])[:limit]
    signals = [r["signals"] for r in reports]
    return {
        "today": today,
        "projects": reports,
        "next": best,
        "totals": {
            "done7": sum(s["done7"] for s in signals),
            "points7": sum(s["weeks"][-1]["points"] for s in signals),
            "active": sum(s["active"] for s in signals),
            "overdue": sum(s["overdue"] for s in signals),
            "moving": sum(1 for s in signals if s["health"] == "moving"),
            "live": sum(1 for s in signals if s["health"] not in ("inactive", "finished")),
        },
    }


def _tool(name, title, description, properties, required, read_only=False, destructive=False,
          idempotent=False, output=None):
    tool = {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
        # Hints for clients that ask the user before risky calls. All data stays on this machine.
        "annotations": {
            "title": title,
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
            "openWorldHint": False,
        },
    }
    if output:
        tool["outputSchema"] = {"type": "object", "properties": output}
    return tool


_PATH = {"type": "string", "description": "Path relative to the workspace root, e.g. my-project/tasks/fix-bug.md"}
# The parts read_project can leave out (`include`); review only comes when asked.
READ_PARTS = ("setup", "milestones", "epics", "motivation", "files", "notes", "projects", "tasks", "review")
_PROJECT_PATH = {"type": "string", "description": "The project's folder path from the workspace root, like `homelab` or "
                                                  "`homelab/home-automation`; empty for the workspace root"}
_TASK_PATH = {"type": "string", "description": "The task's path: its project's path and its file or folder name, like "
                                               "`homelab/k3s-cluster` (the file's path, `homelab/tasks/k3s-cluster.md`, works too)"}
_REVISION = {"type": "string", "description": "The revision returned by read_file or an earlier write"}
_TODAY = {"type": "string", "description": "Optional YYYY-MM-DD to compute as of (default: today)"}
_DRY_RUN = {"type": "boolean", "description": "true: check the change and return it without writing anything"}
_NAMES = {"type": "array", "items": {"type": "string"}}
_LINKS = {"type": "array", "items": {"type": ["string", "object"]},
          "description": "Attached files, replacing the list: each a path relative to the file or a full URL, or "
                         "{href, text}. Written where the file keeps them (`files:` or `## Files`)."}
_TASK_FIELDS = {
    "title": {"type": "string", "description": "The task's name"},
    "status": {"type": "string", "description": "One of the project's task_statuses_open or task_statuses_closed. "
                                                "Moving it sets `started` and `finished` as the spec says, unless you give them"},
    "priority": {"type": "string", "description": "One of the project's task_priorities; empty clears it"},
    "effort": {"type": "string", "description": "One of the project's task_efforts by name; empty clears it"},
    "labels": dict(_NAMES, description="The task's labels, replacing them; the project's task_labels are suggestions"),
    "labels_add": dict(_NAMES, description="Labels to add, keeping the others"),
    "labels_remove": dict(_NAMES, description="Labels to take off, keeping the others"),
    "notes": {"type": "string", "description": "The task's notes, replacing them: its free text after the title (Markdown, "
                                               "several lines; checklist lines belong to it). Frontmatter, title and the "
                                               "Files and relation sections stay. May not contain their headings "
                                               "(`## Files`, `## Blocked by`, `## Blocks`, `## Related`) or an unclosed "
                                               "code block; a warning names checklist items it leaves out"},
    "notes_append": {"type": "string", "description": "Text to add at the end of the notes, before the Files and relation "
                                                      "sections. Same rules as notes"},
    "milestone": {"type": "string", "description": "One of the project's milestones, or of its parent projects'; empty clears it"},
    "epic": {"type": "string", "description": "One of the project's epics, or of its parent projects'; empty clears it"},
    "due": {"type": "string", "description": "YYYY-MM-DD; empty clears it"},
    "created": {"type": "string", "description": "YYYY-MM-DD the task was made (set when it is created)"},
    "started": {"type": "string", "description": "YYYY-MM-DD work started (set when it first moves past the first open status)"},
    "finished": {"type": "string", "description": "YYYY-MM-DD it was closed (set when closed, removed when reopened)"},
    "blocked_by": dict(_NAMES, description="Tasks that must finish first, replacing the ones written on this task: a task "
                                           "of this project by its name (`fix-login`), another project's by its path "
                                           "(`homelab/k3s-cluster`). Relations written on the other task stay."),
    "blocks": dict(_NAMES, description="Tasks that wait for this one. Same names as blocked_by"),
    "related": dict(_NAMES, description="Related tasks. Same names as blocked_by"),
    "files": _LINKS,
    "checklist_set": {"type": "array", "items": {"type": "object", "properties": {
                          "index": {"type": "integer", "description": "The item's index, as read_task gives it (from 1)"},
                          "state": {"type": "string", "enum": list(CHECK_MARKS)}}, "required": ["index", "state"]},
                      "description": "Set checklist items' states"},
    "checklist_add": {"type": "array", "items": {"type": ["string", "object"]},
                      "description": "Checklist items to add after the last one: each its text, or {text, state}; "
                                     "state is open (default), doing, done, cancelled or question"},
}
_PROJECT_FIELDS = {
    "title": {"type": "string", "description": "The project's name"},
    "status": {"type": "string", "enum": list(PROJECT_STATUSES)},
    "created": {"type": "string", "description": "YYYY-MM-DD the project was created"},
    "task_statuses_open": dict(_NAMES, description="Statuses of unfinished tasks, in board order: new tasks start in the "
                                                   "first, the others count as in progress. Empty: the default"),
    "task_statuses_closed": dict(_NAMES, description="Statuses of finished tasks, in board order. Empty: the default"),
    "task_priorities": dict(_NAMES, description="Task priorities, highest first. Empty: the default"),
    "task_efforts": {"type": "array", "items": {"type": ["string", "object"]},
                     "description": "Effort sizes, smallest first: each `M=3`, or {name, points}; points are whole numbers "
                                    "from 1 to 10. Empty: the default"},
    "task_labels": dict(_NAMES, description="Suggested task labels"),
    "milestones": {"type": "array", "items": {"type": ["string", "object"]},
                   "description": "The milestones in order, replacing the list: each `MVP (2026-12-01)`, or {name, due, "
                                  "notes}; notes left out are kept"},
    "epics": {"type": "array", "items": {"type": ["string", "object"]},
              "description": "The epics, replacing the list: each `Billing`, or {name, notes}"},
    "milestones_set": {"type": "array", "items": {"type": ["string", "object"]},
                       "description": "Change or add single milestones, keeping the rest: each `MVP (2027-01-10)` or {name, "
                                      "due, notes}; only what is given changes (due \"\" removes the date). New ones go last"},
    "milestones_remove": dict(_NAMES, description="Milestones to take off the list, by name; the rest stay"),
    "epics_set": {"type": "array", "items": {"type": ["string", "object"]},
                  "description": "Change or add single epics, keeping the rest: each `Billing: notes` or {name, notes}"},
    "epics_remove": dict(_NAMES, description="Epics to take off the list, by name; the rest stay"),
    "motivation_importance": {"type": ["integer", "null"], "description": "How much the result matters, 1 to 5; null clears it"},
    "motivation_confidence": {"type": ["integer", "null"], "description": "How sure you are to reach it, 1 to 5; null clears it"},
    "motivation_reward": {"type": ["string", "null"], "description": "What finishing the project gives, one line; null clears it"},
    "files": _LINKS,
    "projects": dict(_NAMES, description="Its sub-projects by path, replacing the list. A project added here is taken off "
                                         "the list of the project that listed it before; one taken off that sits in a nested "
                                         "folder is listed at the workspace root, so it stays a project"),
}
_TASK_OUT = {"path": {"type": "string"}, "file": {"type": "string"}, "project": {"type": "string"},
             "title": {"type": "string"}, "status": {"type": "string"}, "changes": {"type": "array"}}
_PROJECT_OUT = {"path": {"type": "string"}, "title": {"type": "string"}, "projects": {"type": "array"},
                "tasks": {"type": "array"}, "changes": {"type": "array"}}
_DELETED_OUT = {"path": {"type": "string"}, "files": {"type": "array"}, "referenced_by": {"type": "array"}}  # and `trash`
MCP_TOOLS = [
    _tool("read_project", "Read a project",
          "A project as the spec describes it: title, status, task setup (task_statuses_open, task_statuses_closed, "
          "task_priorities, task_efforts with points, task_labels), milestones and epics with notes and progress (its "
          "own, and its parent projects' with `inherited_from`; its own count its sub-projects' tasks that use them), "
          "motivation (importance, confidence, reward), files, notes, its sub-projects as a tree and its "
          "tasks in board order. Without a path: the workspace root, with every project. review=true adds the motivation "
          "engine's review: health, pace and milestone forecasts (with the fix for a late one), the motivation score "
          "with its weakest factor (the lever), insights, and the suggested next tasks with "
          "reasons; at the root, a line per project, the week's totals and the suggested tasks across projects. "
          "Explain the engine's numbers; do not recompute them. To change the order, change a task's inputs.",
          {"path": _PROJECT_PATH, "review": {"type": "boolean", "description": "Add the motivation engine's review"},
           "include": {"type": "array", "items": {"type": "string", "enum": list(READ_PARTS)},
                       "description": "Only these parts (default: all but review), to keep the answer small; path, title, "
                                      "status, parent and progress always come"},
           "today": _TODAY,
           "limit": {"type": "integer", "description": "With review: how many suggested tasks (default 10; 5 at the root)"},
           "per_project": {"type": "integer", "description": "With review at the root: at most this many suggested tasks from one project (default 2)"}},
          [], read_only=True, idempotent=True, output=_PROJECT_OUT),
    _tool("find_tasks", "Find tasks",
          "Tasks across projects that match every filter given, without reading each one: in one project and its "
          "sub-projects at any depth, or (no project) the whole workspace. Each comes as in read_project's list, with "
          "its dates. Answers like \"overdue everywhere\" (kind open and active, due_before today) or \"finished this "
          "week\" (finished_since) in one call.",
          {"project": dict(_PROJECT_PATH, description="Search this project and its sub-projects; leave out for all"),
           "kind": {"type": ["string", "array"], "description": "open (not started), active (in progress), closed, or a list"},
           "status": {"type": "string"}, "label": {"type": "string"}, "priority": {"type": "string"},
           "milestone": {"type": "string", "description": "A milestone's name; empty for tasks in none"},
           "epic": {"type": "string", "description": "An epic's name; empty for tasks in none"},
           "due_before": {"type": "string", "description": "YYYY-MM-DD: due before this day"},
           "due_after": {"type": "string", "description": "YYYY-MM-DD: due after this day"},
           "created_since": {"type": "string", "description": "YYYY-MM-DD: created on or after this day"},
           "finished_since": {"type": "string", "description": "YYYY-MM-DD: finished on or after this day"},
           "blocked": {"type": "boolean", "description": "true: only blocked tasks; false: only unblocked ones"},
           "sort": {"type": "string", "enum": ["board", "due", "finished"],
                    "description": "board (default): by project and status; due: soonest first; finished: newest first"},
           "limit": {"type": "integer", "description": "At most this many (default 50, up to 500)"}},
          [], read_only=True, idempotent=True,
          output={"count": {"type": "integer"}, "truncated": {"type": "boolean"}, "tasks": {"type": "array"}}),
    _tool("read_task", "Read a task",
          "A task as the spec describes it: title, status (and kind: open, active or closed), priority, effort and "
          "points, labels, milestone, epic, dates, relations from both tasks' files (`blocked` while a blocker is not "
          "closed), files, the checklist with each item's index and state, the notes (its free text) and the revision.",
          {"path": _TASK_PATH}, ["path"], read_only=True, idempotent=True, output=_TASK_OUT),
    _tool("create_project", "Create a project",
          "Create a project folder with its README (and a tasks/ folder), listed in the `## Projects` of the nearest "
          "project above its folder, or of the workspace root. `fields` as in update_project, except projects.",
          {"path": dict(_PROJECT_PATH, description="The new project's folder path, like `homelab/backups`"),
           "title": {"type": "string", "description": "The project's name"},
           "fields": {"type": "object", "properties": {k: v for k, v in _PROJECT_FIELDS.items() if k != "projects"},
                      "additionalProperties": False},
           "dry_run": _DRY_RUN},
          ["path", "title"], output=_PROJECT_OUT),
    _tool("update_project", "Update a project",
          "Change a project's fields (the root's too, with an empty path). Values are checked; each field is written "
          "where the file keeps it (frontmatter or its section), and only the lines that change. Lists replace the old "
          "ones: dropping a milestone, epic or status that tasks still use is allowed, with a warning in the changes "
          "(dry_run shows it first). Returns the project as read_project does, with the changes.",
          {"path": _PROJECT_PATH,
           "fields": {"type": "object", "properties": _PROJECT_FIELDS, "additionalProperties": False,
                      "description": "Only the fields to change"},
           "revision": dict(_REVISION, description="Optional: the README's revision from read_project; refused if it changed since"),
           "dry_run": _DRY_RUN},
          ["path"], output=_PROJECT_OUT),
    _tool("delete_project", "Delete a project",
          "Delete a project: move its folder, with its tasks and files, to `_trash/<time>/` at the workspace root (move "
          "it back to restore it), and take it off the lists that link to it. Refused while it has sub-projects. Returns "
          "the files moved, where they went and the tasks elsewhere that still name its tasks. Try dry_run first.",
          {"path": dict(_PROJECT_PATH, description="The project's folder path"), "dry_run": _DRY_RUN},
          ["path"], destructive=True, output=_DELETED_OUT),
    _tool("create_task", "Create a task",
          "Create a task in a project (tasks/<name>.md, or tasks/<name>/README.md to hold files) and link it under "
          "`## Tasks` in the project README. It starts in the project's first open status unless `fields` say otherwise. "
          "`fields` as in update_task.",
          {"project": dict(_PROJECT_PATH, description="The project's path"),
           "title": {"type": "string", "description": "The task's name"},
           "fields": {"type": "object", "properties": {k: v for k, v in _TASK_FIELDS.items() if k not in ("title", "checklist_set")},
                      "additionalProperties": False},
           "single_file": {"type": "boolean", "description": "true (default): tasks/<name>.md; false: tasks/<name>/README.md"},
           "dry_run": _DRY_RUN},
          ["project", "title"], output=_TASK_OUT),
    _tool("update_task", "Update a task",
          "Change a task's fields. Values are checked against the project (read_project); relations must name existing "
          "tasks and may not make a task block itself. Each field is written where the file keeps it (a relation or "
          "files kept as a section stay there), and only the lines that change. Null or empty clears a field; status "
          "cannot be cleared. Returns the task as read_task does, with the changes.",
          {"path": _TASK_PATH,
           "fields": {"type": "object", "properties": _TASK_FIELDS, "additionalProperties": False,
                      "description": "Only the fields to change"},
           "revision": dict(_REVISION, description="Optional: the revision from read_task; refused if the file changed since"),
           "dry_run": _DRY_RUN},
          ["path", "fields"], output=_TASK_OUT),  # not idempotent: checklist_add adds again on every call
    _tool("delete_task", "Delete a task",
          "Delete a task: move its file, or its folder with the files in it (for a single-file task also "
          "<project>/files/<name>/), to `_trash/<time>/` at the workspace root, and take its link out of the project "
          "README. Returns where it went and the tasks that still name it in a relation, to fix with update_task.",
          {"path": _TASK_PATH,
           "revision": dict(_REVISION, description="Optional: the revision from read_task; refused if the file changed since"),
           "dry_run": _DRY_RUN},
          ["path"], destructive=True, output=_DELETED_OUT),
    _tool("list_files", "List files",
          "List the files and folders in a folder, or with recursive=true its whole tree. Files come with size, "
          "updated_at (UTC), revision and, with hash=true, sha256 of the content. since=<ISO time> leaves out files "
          "updated before it (folders are always listed); a deleted file simply is not listed, so to find deletions "
          "compare a full listing with an earlier one. To keep in sync, pass the reply's next_since as since next "
          "time, and read event_seq and instance to continue from the event stream.",
          {"path": {"type": "string", "description": "Folder relative to the workspace root; empty for the root"},
           "recursive": {"type": "boolean", "description": "List every file and folder below path, not only its direct entries"},
           "since": {"type": "string", "description": "ISO 8601 time, e.g. 2026-11-21T09:30:00Z: only files updated at or after it"},
           "hash": {"type": "boolean", "description": "Add sha256 of each file (null for files over 5 MB)"}}, [],
          read_only=True, idempotent=True,
          output={"path": {"type": "string"}, "entries": {"type": "array", "items": {"type": "object"}},
                  "truncated": {"type": "boolean", "description": "true when the listing stopped at its entry limit"},
                  "server_time": {"type": "string"}, "next_since": {"type": "string"},
                  "event_seq": {"type": "integer"}, "instance": {"type": "string"}, "workspace": {"type": "string"},
                  "scope": {"type": ["array", "null"], "items": {"type": "string"}}}),
    _tool("read_file", "Read file",
          "Read a Markdown or text file. Returns its content and revision.", {"path": _PATH}, ["path"],
          read_only=True, idempotent=True),
    _tool("write_file", "Write file",
          "Create or replace a Markdown or text file (.md, .markdown, .txt). To replace a file pass the "
          "revision from read_file; without a revision the file must not exist yet. Replaces the whole "
          "file: keep frontmatter keys and text you do not mean to change. Prefer update_task for task fields.",
          {"path": _PATH, "content": {"type": "string"}, "revision": _REVISION}, ["path", "content"],
          destructive=True, idempotent=True),
    _tool("make_folder", "Make folder", "Create a folder (and missing parents) inside a project.",
          {"path": _PATH}, ["path"], idempotent=True),
    _tool("move_file", "Move or rename",
          "Move or rename a file or folder. The destination must not exist. Links to it from other "
          "files are not updated.",
          {"path": _PATH, "to": _PATH}, ["path", "to"], destructive=True),
    _tool("delete_file", "Delete file",
          "Delete a Markdown or text file: move it to `_trash/<time>/` at the workspace root (move it back to restore "
          "it). Pass its revision to be safe. Links to it are not removed.",
          {"path": _PATH, "revision": _REVISION}, ["path"], destructive=True, idempotent=True),
]

# Tools come in layers; a client may ask for only some (`--tools` or `/mcp?tools=read,files`), so each agent
# sees the tools its job needs: one that only reports reads, one that acts also writes.
TOOL_LAYERS = {
    "read": ("read_project", "find_tasks", "read_task"),
    "write": ("create_project", "update_project", "delete_project", "create_task", "update_task", "delete_task"),
    "files": ("list_files", "read_file", "write_file", "make_folder", "move_file", "delete_file"),
}
assert sorted(n for names in TOOL_LAYERS.values() for n in names) == sorted(t["name"] for t in MCP_TOOLS)


def tool_layers(value):
    """The layer names in a `tools` setting (comma-separated), or None for all. Raises ValueError on an unknown one."""
    names = split_list(value)
    if not names:
        return None
    unknown = [n for n in names if n not in TOOL_LAYERS]
    if unknown:
        raise ValueError("unknown tool layer %s; layers: %s" % (", ".join(unknown), ", ".join(TOOL_LAYERS)))
    return tuple(names)


def link_relations(graph):
    """Resolve each task's own blocked-by/blocks/related names into `blocked_by`, `blocks` and `related`
    on both tasks (the Python twin of linkRelations in taski_src/tasks.js). graph: {project: [task]}."""
    index = {}
    for tasks in graph.values():
        for task in tasks:
            index[wpath(task["_project"], task["slug"])] = task

    def ref(task, here):
        return {"path": task["path"], "slug": task["slug"], "title": task["title"], "status": task["status"],
                "project": task["_project"], "closed": task["kind"] == "closed", "declared_here": here}

    def add(task, kind, entry):
        for found in task[kind]:
            if found["path"] == entry["path"]:
                found["declared_here"] = found["declared_here"] or entry["declared_here"]
                return
        task[kind].append(entry)

    for tasks in graph.values():
        for task in tasks:
            for kind, names in task["_own"].items():
                for name in names:
                    target = index.get(name if "/" in name else wpath(task["_project"], name))
                    if target is None:
                        task["missing_relations"].append(name)
                    elif target is not task:
                        add(task, kind, ref(target, True))
                        add(target, RELATION_INVERSE[kind], ref(task, False))
    for tasks in graph.values():
        for task in tasks:
            task["blocked"] = any(not r["closed"] for r in task["blocked_by"])


# ---- MCP Events: webhook delivery, signed with Standard Webhooks (standardwebhooks.com) ----

MCP_CAPABILITIES = {"tools": {}, "events": {}, "experimental": {"events": {}}}
MCP_EVENTS = [
    {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Only tasks of this project (its path, as read_project gives it)."},
                "status": {"type": "string", "description": "Only tasks with this status."},
                "priority": {"type": "string", "description": "Only tasks with this priority, one of the project's priorities."},
                "label": {"type": "string", "description": "Only tasks that have this label."},
            },
            "additionalProperties": False,
        },
    }
    for name, description in (
        ("task.created", "A task was created through create_task. The payload is the new task, as read_task gives it."),
        ("task.updated", "A task was changed through update_task. The payload is the task after the change, "
                         "plus `changed`: the field names that were set."),
        ("task.deleted", "A task was deleted through delete_task. The payload is its path, file, project and title."),
    )
]
MAX_EVENT_BYTES = 256 * 1024
MAX_SUBSCRIPTIONS = 100
WEBHOOK_TIMEOUT = 10  # seconds per request
WEBHOOK_ATTEMPTS = 6  # first try plus five retries
WEBHOOK_BACKOFF = 1.0  # seconds before the first retry, doubled each time
WEBHOOK_BACKOFF_MAX = 300.0
# Webhook URLs must be public https by default, so a subscriber cannot aim this server at
# your LAN or loopback. --allow-private-webhooks lifts that (plain http, private addresses).
WEBHOOK_ALLOW_PRIVATE = False


class EventSubscriptions:
    """In-memory subscriptions, shared by every request; they end when the server stops."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}

    def add(self, sub):
        with self.lock:
            if len(self.items) >= MAX_SUBSCRIPTIONS:
                raise OverflowError("too many subscriptions; unsubscribe some first")
            self.items[sub["id"]] = sub

    def remove(self, sub_id):
        with self.lock:
            return self.items.pop(sub_id, None) is not None

    def matching(self, event, payload):
        with self.lock:
            subs = list(self.items.values())
        return [sub for sub in subs if sub["event"] == event and event_matches(sub, payload)]


def event_matches(sub, payload):
    """Whether a subscription or stream (its `projects` and `filters`) wants this payload."""
    project = payload.get("project") or ""
    if sub["projects"] is not None and not any(project == p or project.startswith(p + "/") for p in sub["projects"]):
        return False  # the endpoint it subscribed through cannot see this project
    return all(payload.get(k) == v if k != "label" else v in (payload.get("labels") or [])
               for k, v in sub["filters"].items())


EVENTS = EventSubscriptions()

# ---- MCP Events over server-sent events: GET /mcp streams JSON-RPC notifications ----

MCP_EVENT_NOTIFICATION = "notifications/events/event"
MAX_STREAMS = 20  # each open stream holds one server thread
STREAM_HEARTBEAT = 15.0  # seconds between `: ping` comments, which also notice a closed connection
STREAM_RETRY_MS = 3000  # how long a client waits before reconnecting
STREAM_REPLAY = 100  # recent events kept for clients that reconnect with Last-Event-ID
STREAM_QUEUE = 1000  # events waiting for a slow client before its stream is dropped


class EventStreams:
    """Open SSE streams and the most recent events, numbered for Last-Event-ID."""

    def __init__(self):
        self.lock = threading.Lock()
        self.streams = []
        self.recent = collections.deque(maxlen=STREAM_REPLAY)  # (seq, event name, payload, message)
        # Start from the clock, not from 0: a client that reconnects after this server restarted sends the
        # Last-Event-ID of the old process, and event numbers that start over would sit below it and be skipped.
        self.seq = int(time.time() * 1000)

    def open(self, stream):
        with self.lock:
            if len(self.streams) >= MAX_STREAMS:
                raise OverflowError("too many open event streams; close some first")
            self.streams.append(stream)

    def close(self, stream):
        with self.lock:
            if stream in self.streams:
                self.streams.remove(stream)

    def publish(self, event, payload, message):
        """Queue an encoded notification for every stream that wants it; returns how many."""
        with self.lock:
            self.seq += 1
            self.recent.append((self.seq, event, payload, message))
            streams = [s for s in self.streams if event in s["events"] and event_matches(s, payload)]
            item = (self.seq, message)
        for stream in streams:
            try:
                stream["queue"].put_nowait(item)
            except queue.Full:
                self.close(stream)
                with stream["queue"].mutex:
                    stream["queue"].queue.clear()
                stream["queue"].put_nowait(None)  # tell its thread to end; the client reconnects with Last-Event-ID
        return len(streams)

    def current(self):
        """The number of the latest event; later events get higher numbers."""
        with self.lock:
            return self.seq

    def since(self, stream, seq):
        """The recent events after `seq` that this stream wants, oldest first."""
        with self.lock:
            recent = list(self.recent)
        return [(n, message) for n, event, payload, message in recent
                if n > seq and event in stream["events"] and event_matches(stream, payload)]


STREAMS = EventStreams()


def check_event_names(names):
    known = {e["name"] for e in MCP_EVENTS}
    for name in names:
        if name not in known:
            raise McpError(-32602, "unknown event: %s (see events/list)" % (name,))
    return set(names)


def check_event_filters(workspace, filters):
    """Event filters as events/subscribe takes them: non-empty strings, an allowed project."""
    schema = MCP_EVENTS[0]["inputSchema"]["properties"]  # every event takes the same filters
    if not isinstance(filters, dict) or any(k not in schema or not isinstance(v, str) or not v
                                            for k, v in filters.items()):
        raise McpError(-32602, "params must be an object of non-empty strings; allowed: %s" % ", ".join(schema))
    project = filters.get("project")
    if project and not workspace.allows(project):
        raise McpError(-32602, "project not allowed: %s" % project)
    return filters


def webhook_key(secret):
    """The HMAC key inside a `whsec_` secret (base64, 16 to 64 bytes once decoded)."""
    if not secret.startswith("whsec_"):
        raise ValueError("webhook secret must start with whsec_")
    try:
        key = base64.b64decode(secret[len("whsec_"):], validate=True)
    except ValueError:
        raise ValueError("webhook secret must be base64 after the whsec_ prefix")
    if not 16 <= len(key) <= 64:
        raise ValueError("webhook secret must decode to 16 to 64 bytes")
    return key


def check_webhook_url(url):
    """Refuse URLs that are not public https (unless WEBHOOK_ALLOW_PRIVATE)."""
    parts = urlsplit(url)
    try:
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("webhook url is not valid")
    if parts.scheme not in ("https", "http") or not host or parts.username is not None:
        raise ValueError("webhook url must be https://host/path without credentials")
    if WEBHOOK_ALLOW_PRIVATE:
        return
    if parts.scheme != "https":
        raise ValueError("webhook url must use https")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)}
    except OSError:
        raise ValueError("webhook host does not resolve")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global:
            raise ValueError("webhook url must point to a public address")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx is an answer like any other non-2xx, never a detour to another host


_webhook_opener = urllib.request.build_opener(_NoRedirect)


def sign_webhook(key, msg_id, timestamp, body):
    signed = ("%s.%s." % (msg_id, timestamp)).encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def post_webhook(url, body, key, msg_id):
    """One signed POST: (status or None when nothing answered, first bytes of the reply).
    Raises ValueError when the url is refused."""
    check_webhook_url(url)
    timestamp = str(int(time.time()))
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "taski-mcp-events",
        "webhook-id": msg_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": sign_webhook(key, msg_id, timestamp, body),
    })
    try:
        with _webhook_opener.open(req, timeout=WEBHOOK_TIMEOUT) as res:
            return res.status, res.read(64 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError):
        return None, b""


def challenge_echoed(reply, challenge):
    """The url_verification answer is the challenge itself, as plain text or as {"challenge": ...}."""
    text = reply.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text == challenge
    return isinstance(data, dict) and data.get("challenge") == challenge


def deliver_event(sub, body, msg_id):
    for attempt in range(1, WEBHOOK_ATTEMPTS + 1):
        try:
            status, _ = post_webhook(sub["url"], body, sub["key"], msg_id)
        except ValueError as e:
            print("MCP event %s dropped: %s" % (sub["id"], e), file=sys.stderr)
            return False
        if status is not None and 200 <= status < 300:
            return True
        if attempt < WEBHOOK_ATTEMPTS:
            delay = min(WEBHOOK_BACKOFF * 2 ** (attempt - 1), WEBHOOK_BACKOFF_MAX)
            time.sleep(delay * random.uniform(1.0, 1.25))
    print("MCP event %s to subscription %s failed after %d attempts" % (msg_id, sub["id"], WEBHOOK_ATTEMPTS),
          file=sys.stderr)
    return False


def emit_mcp_event(event_name, payload):
    """Send an event to every matching webhook (in the background) and open event stream.
    Returns how many deliveries were started; never raises, so a tool call cannot fail because of it."""
    try:
        started = 0
        message = json.dumps({
            "jsonrpc": "2.0",
            "method": MCP_EVENT_NOTIFICATION,
            "params": {
                "type": event_name,
                "id": "msg_" + secrets.token_hex(12),
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "data": payload,
            },
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(message) > MAX_EVENT_BYTES:
            print("MCP event %s not streamed: %d bytes is over the %d limit" % (event_name, len(message), MAX_EVENT_BYTES),
                  file=sys.stderr)
        else:
            started += STREAMS.publish(event_name, payload, message)
        for sub in EVENTS.matching(event_name, payload):
            msg_id = "msg_" + secrets.token_hex(12)
            body = json.dumps({
                "type": event_name,
                "id": msg_id,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "subscriptionId": sub["id"],
                "data": payload,
            }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(body) > MAX_EVENT_BYTES:
                print("MCP event %s dropped: %d bytes is over the %d limit" % (event_name, len(body), MAX_EVENT_BYTES),
                      file=sys.stderr)
                continue
            threading.Thread(target=deliver_event, args=(sub, body, msg_id), daemon=True).start()
            started += 1
        return started
    except Exception as e:
        print("MCP event error: %r" % (e,), file=sys.stderr)
        return 0


class McpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class McpServer:
    def __init__(self, workspace, layers=None):
        self.workspace = workspace
        self.layers = layers  # tool layers this client may use (see TOOL_LAYERS); None: all

    def tools(self):
        if self.layers is None:
            return MCP_TOOLS
        names = {n for layer in self.layers for n in TOOL_LAYERS[layer]}
        return [t for t in MCP_TOOLS if t["name"] in names]

    # -- JSON-RPC plumbing --

    def handle(self, message):
        """One JSON-RPC message in, response out (None for notifications and responses)."""
        if isinstance(message, list):
            replies = [r for r in (self.handle(m) for m in message) if r is not None]
            return replies or None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self.error(None, -32600, "invalid request")
        if "method" not in message:
            return None  # a response to a request we never send
        msg_id = message.get("id")
        is_notification = "id" not in message
        try:
            result = self.dispatch(message["method"], message.get("params") or {})
        except McpError as e:
            return None if is_notification else self.error(msg_id, e.code, e.message)
        except Exception as e:  # a bug here must not kill the connection
            print("MCP internal error: %r" % (e,), file=sys.stderr)
            return None if is_notification else self.error(msg_id, -32603, "internal error")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def error(msg_id, code, message):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    def dispatch(self, method, params):
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {
                "protocolVersion": wanted if wanted in MCP_VERSIONS else MCP_FALLBACK_VERSION,
                "capabilities": MCP_CAPABILITIES,
                "serverInfo": {"name": "taski", "version": "1"},
                "instructions": MCP_INSTRUCTIONS,
            }
        if method == "server/discover":
            return {
                "protocolVersion": MCP_FALLBACK_VERSION,
                "supportedVersions": list(MCP_VERSIONS),
                "capabilities": MCP_CAPABILITIES,
                "serverInfo": {"name": "taski", "version": "1"},
                "instructions": MCP_INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "events/list":
            return {"events": MCP_EVENTS}
        if method == "events/subscribe":
            return self.events_subscribe(params)
        if method == "events/unsubscribe":
            return self.events_unsubscribe(params)
        if method == "tools/list":
            return {"tools": self.tools()}
        if method == "tools/call":
            return self.call_tool(params.get("name"), params.get("arguments") or {})
        if method.startswith("notifications/"):
            return None
        raise McpError(-32601, "method not found: %s" % method)

    # -- events: webhooks here; the SSE stream is GET /mcp (Handler.mcp_stream). No events/poll. --

    def events_subscribe(self, params):
        name = params.get("eventName")
        check_event_names([name])
        filters = check_event_filters(self.workspace, params.get("params") or {})
        webhook = params.get("webhook")
        if not isinstance(webhook, dict) or not isinstance(webhook.get("url"), str) \
                or not isinstance(webhook.get("secret"), str):
            raise McpError(-32602, "webhook must be an object with url and secret")
        try:
            key = webhook_key(webhook["secret"])
            check_webhook_url(webhook["url"])
        except ValueError as e:
            raise McpError(-32602, str(e))
        challenge = secrets.token_urlsafe(24)
        body = json.dumps({"type": "url_verification", "challenge": challenge}, separators=(",", ":")).encode()
        try:
            status, reply = post_webhook(webhook["url"], body, key, "msg_" + secrets.token_hex(12))
        except ValueError as e:
            raise McpError(-32602, str(e))
        if status is None or not 200 <= status < 300:
            raise McpError(-32602, "webhook verification failed: the url answered %s" % (status or "nothing"))
        if not challenge_echoed(reply, challenge):
            raise McpError(-32602, "webhook verification failed: the response did not echo the challenge")
        sub_id = "sub_" + secrets.token_urlsafe(18)
        try:
            EVENTS.add({"id": sub_id, "event": name, "filters": filters, "url": webhook["url"], "key": key,
                        "projects": self.workspace.projects})
        except OverflowError as e:
            raise McpError(-32000, str(e))
        return {"subscriptionId": sub_id}

    @staticmethod
    def events_unsubscribe(params):
        sub_id = params.get("subscriptionId")
        if not isinstance(sub_id, str) or not EVENTS.remove(sub_id):
            raise McpError(-32602, "unknown subscriptionId")
        return {}

    # -- tools --

    def call_tool(self, name, args):
        tool = getattr(self, "tool_%s" % name, None) if name in [t["name"] for t in self.tools()] else None
        if tool is None:
            raise McpError(-32602, "unknown tool: %s" % name)
        if not isinstance(args, dict):
            raise McpError(-32602, "arguments must be an object")
        self._found = None
        try:
            return self.text(tool(args))
        except ApiError as e:
            message = e.message.strip()
            if e.status == HTTPStatus.PRECONDITION_FAILED:
                message = "%s. Read the file again to get its current revision, redo your change on that, and retry." \
                    % message.rstrip(".")
            return self.error_result(e.code, message, e.allowed)
        except FileNotFoundError:
            return self.error_result("not_found", "not found: check the path with read_project or list_files")
        except (NotADirectoryError, IsADirectoryError) as e:
            return self.error_result("invalid", str(e))
        except PermissionError as e:
            return self.error_result("forbidden", str(e))

    @classmethod
    def error_result(cls, code, message, allowed=None):
        """A tool error: the message as text, and {"error": {code, message, allowed}} as structured content. Codes:
        invalid, unknown_value (with `allowed`), not_found, conflict, stale_revision, forbidden, too_large."""
        error = {"code": code, "message": message}
        if allowed is not None:
            error["allowed"] = list(allowed)
        result = cls.text(message, error=True)
        result["structuredContent"] = {"error": error}
        return result

    @staticmethod
    def text(value, error=False):
        """Tool result. Objects go out twice: as text for any client, as structuredContent for those that parse it."""
        result = {}
        if isinstance(value, dict) and not error:
            result["structuredContent"] = value
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, indent=2)
        result["content"] = [{"type": "text", "text": value}]
        result["isError"] = error
        return result

    @staticmethod
    def arg(args, key, required=True):
        value = args.get(key)
        if value is None and not required:
            return None
        if not isinstance(value, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a string" % key)
        return value

    # -- task helpers --

    def load_project(self, project, inherit=True):
        """(model, readme_text) of a project; the project must exist and be allowed.

        With `inherit`, the model also lists the milestones and epics of its ancestor projects (the projects listing it) that
        it does not declare itself, as `inherited_milestones` and `inherited_epics` (each with `from`, the declaring project).
        """
        found = self.found()
        if project not in found:
            raise ApiError(HTTPStatus.NOT_FOUND, "no such project: %s. Projects: %s (read_project without a path lists them)"
                           % (project, ", ".join(found) or "none"), allowed=list(found))
        try:
            data, _ = self.workspace.read(wpath(project, "README.md"))
            text = data.decode("utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            text = ""
        fields, _ = frontmatter(text)
        model = project_model(fields, text)
        model["parent"] = found[project]
        model["inherited_milestones"], model["inherited_epics"] = [], []
        if inherit:
            have = {"milestones": {m["name"] for m in model["milestones"]}, "epics": {e["name"] for e in model["epics"]}}
            seen, name = {project}, model["parent"]
            while name is not None and name in self.found() and name not in seen:
                seen.add(name)
                try:
                    parent = self.load_project(name, inherit=False)[0]
                except ApiError:
                    break
                for kind in ("milestones", "epics"):
                    for item in parent[kind]:
                        if item["name"] not in have[kind]:
                            have[kind].add(item["name"])
                            model["inherited_" + kind].append(dict(item, **{"from": name}))
                name = parent["parent"]
        return model, text

    def found(self):
        """{project path: parent} of every allowed project, read once per tool call. The root is a project ("", with
        no parent) when it has tasks of its own and the whole workspace is allowed; it is then the top-level projects'
        parent (their parent is "")."""
        if getattr(self, "_found", None) is None:
            parents = self.workspace.project_parents()
            root = self.workspace.projects is None and self.workspace.root_is_project()
            self._found = dict({"": None}, **parents) if root else parents
        return self._found

    def task_project(self, rel):
        """(project, rest) for a path in a project's tasks/ folder: the longest project path that matches."""
        best = max((p for p in self.found() if rel.startswith(wpath(p, "tasks") + "/")), key=len, default=None)
        return (best, rel[len(wpath(best, "tasks")) + 1:]) if best is not None else (None, "")

    @staticmethod
    def owner_of(models, start, key, value):
        """The project whose own list declares milestone/epic `value`, looking from `start` up through its parents."""
        seen, q = set(), start
        while q in models and q not in seen:
            if value in [i["name"] for i in models[q][key + "s"]]:
                return q
            seen.add(q)
            q = models[q]["parent"]
        return None

    def rolled_up_tasks(self, models, graph, project, key, value):
        """Tasks of other projects using milestone/epic `value` where it resolves to `project`'s own list."""
        return [t for name, tasks in graph.items() if name != project and self.owner_of(models, name, key, value) == project
                for t in tasks if t[key] == value]

    def task_paths(self, project):
        """Every task file of a project: tasks/NAME.md and tasks/NAME/README.md."""
        try:
            entries = self.workspace.list(wpath(project, "tasks"))
        except (FileNotFoundError, NotADirectoryError):
            return []
        paths = []
        for entry in entries:
            if entry["kind"] == "file" and entry["name"].lower().endswith(".md"):
                paths.append(entry["path"])
            elif entry["kind"] == "dir":
                readme = entry["path"] + "/README.md"
                if os.path.isfile(self.workspace.resolve(readme)[0]):
                    paths.append(readme)
        return paths

    @staticmethod
    def task_summary(path, text, rev, model, project):
        """A task as the tools read it (task_out and task_brief_out give it out). `tags` are its labels; keys starting
        with _ are internal."""
        fields, body = frontmatter(text)
        name = path.rsplit("/", 1)[-1]
        slug = path.rsplit("/", 2)[-2] if name.lower() == "readme.md" else name[:-3]
        status = fields.get("status") or model["initial"]  # like the app: a task without one is in the first status
        # relations: the frontmatter field, else a `## Blocked by` / `## Blocks` / `## Related` list
        own = {kind: split_list(fields[key]) if key in fields else relation_items(text, key) for kind, key in RELATIONS.items()}
        return {
            "_project": project,
            "_own": own,
            "_text": text,
            "path": path,
            "slug": slug,
            "title": (fields.get("title") or "").strip() or title_of(body, slug),
            "status": status,
            "kind": status_kind(model, status),
            "priority": fields.get("priority") or "",
            "due": fields.get("due") or "",
            "milestone": fields.get("milestone") or "",
            "epic": fields.get("epic") or "",
            "created": fields.get("created") or "",
            "started": fields.get("started") or "",
            "finished": fields.get("finished") or "",
            "effort": fields.get("effort") or "",
            "points": next((e["points"] for e in model["efforts"] if e["name"] == fields.get("effort")), 0),
            "tags": split_list(fields.get("labels")),
            "progress": checklist_progress(text),
            "revision": rev,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "blocked": False,
            "blocked_by": [],
            "blocks": [],
            "related": [],
            "missing_relations": [],
        }

    def load_tasks(self, project, model):
        tasks = []
        for path in self.task_paths(project):
            try:
                data, rev = self.workspace.read(path)
                tasks.append(self.task_summary(path, data.decode("utf-8"), rev, model, project))
            except (FileNotFoundError, UnicodeDecodeError):
                continue
        return tasks

    def load_graph(self):
        """Every allowed project's tasks with their relations resolved: ({project: model}, {project: [task]})."""
        models, graph = {}, {}
        for name in self.found():
            try:
                models[name], text = self.load_project(name)
            except ApiError:
                continue
            models[name]["_readme"] = text
            graph[name] = self.load_tasks(name, models[name])
        link_relations(graph)
        return models, graph

    @staticmethod
    def find_task(graph, path):
        for tasks in graph.values():
            for task in tasks:
                if task["path"] == path:
                    return task
        return None

    def checked_relation(self, kind, value, task, graph):
        """The names to write on `task` for a relation field (a list), or None to clear it.

        `task` is the task being changed, or a stand-in for one being created (its _project and path).
        """
        if value is None or value == "" or value == []:
            return None
        names = value if isinstance(value, list) else split_list(value) if isinstance(value, str) else None
        if names is None or not all(isinstance(n, str) and n.strip() and "," not in n and "\n" not in n for n in names):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a list of task names" % kind)
        project = task["_project"]
        index = {wpath(p, t["slug"]): t for p, tasks in graph.items() for t in tasks}
        by_path = {t["path"]: t for t in index.values()}
        stored = []
        for raw in names:
            raw = raw.strip()
            target = by_path.get(raw)
            if target is None:
                target = index.get(raw if "/" in raw else wpath(project, raw))
            if target is None:
                others = sorted(t["slug"] for t in graph.get(project, []) if t is not task)
                raise ApiError(HTTPStatus.BAD_REQUEST, "no task %r in project %s. Use a task's slug (its file or folder name) "
                               "or project/slug. Tasks here: %s" % (raw, project, ", ".join(others[:50]) or "none"),
                               code="unknown_value", allowed=others)
            if target is task:
                raise ApiError(HTTPStatus.BAD_REQUEST, "a task cannot be related to itself")
            name = target["slug"] if target["_project"] == project else wpath(target["_project"], target["slug"])
            if name not in stored:
                stored.append(name)
        return stored

    @staticmethod
    def blocks_itself(task, new_blockers, graph):
        """Name of a task that would end up blocking itself, or None. `new_blockers` are paths that will block `task`."""
        by_path = {t["path"]: t for tasks in graph.values() for t in tasks}
        for start in new_blockers:
            seen, stack = set(), [start]
            while stack:
                path = stack.pop()
                if path == task["path"]:
                    return by_path[start]["title"]
                if path in seen or path not in by_path:
                    continue
                seen.add(path)
                stack.extend(r["path"] for r in by_path[path]["blocked_by"])
        return None

    def check_no_cycle(self, task, own, graph):
        """`own` maps relation -> names about to be written on `task`. Refuses relations that make it block itself."""
        index = {wpath(p, t["slug"]): t for p, tasks in graph.items() for t in tasks}

        def resolved(kind):  # {name: path} for the names that match a task (a file may still hold stale ones)
            out = {}
            for name in own.get(kind, []):
                found = index.get(name if "/" in name else wpath(task["_project"], name))
                if found is not None:
                    out[name] = found["path"]
            return out

        blockers, blocked = resolved("blocked_by"), resolved("blocks")
        if set(blockers.values()) & set(blocked.values()):
            raise ApiError(HTTPStatus.BAD_REQUEST, "a task cannot both block and be blocked by the same task")
        old = task["_own"]
        for name, path in blockers.items():
            if name in old.get("blocked_by", []):
                continue
            hit = self.blocks_itself(task, [path], graph)
            if hit:
                raise ApiError(HTTPStatus.BAD_REQUEST, "%r is already blocked by this task, directly or through other tasks, "
                               "so it cannot also block it" % hit)
        for name, path in blocked.items():
            if name in old.get("blocks", []):
                continue
            other = self.find_task(graph, path)
            if other is not None and self.blocks_itself(other, [task["path"]], graph):
                raise ApiError(HTTPStatus.BAD_REQUEST, "this task is already blocked by %r, directly or through other "
                               "tasks, so it cannot block it" % other["title"])

    @staticmethod
    def checked_value(key, value, model):
        """A field value ready for the frontmatter, or None to clear it. Raises with a fix hint."""
        if value is None or value == "" or value == []:
            if key == "status":
                raise ApiError(HTTPStatus.BAD_REQUEST, "status cannot be cleared; choose one of: %s" % ", ".join(model["statuses"]),
                               allowed=model["statuses"])
            return None
        if key == "labels":
            labels = value if isinstance(value, list) else split_list(value) if isinstance(value, str) else None
            if labels is None or not all(isinstance(t, str) and t.strip() and "," not in t and "\n" not in t for t in labels):
                raise ApiError(HTTPStatus.BAD_REQUEST, "labels must be a list of non-empty strings without commas")
            return ", ".join(t.strip() for t in labels)
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a single-line string" % key)
        value = value.strip()
        if key == "status" and value not in model["statuses"]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown status %r; this project uses: %s" % (value, ", ".join(model["statuses"])),
                           code="unknown_value", allowed=model["statuses"])
        if key == "priority" and value not in model["priorities"]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown priority %r; this project's priorities, highest first: %s. To change "
                           "them, change task_priorities with update_project first." % (value, ", ".join(model["priorities"])),
                           code="unknown_value", allowed=model["priorities"])
        if key in DATE_FIELDS and not valid_date(value):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a real date as YYYY-MM-DD, got %r" % (key, value))
        if key == "effort" and value not in [e["name"] for e in model["efforts"]]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown effort %r; this project's effort sizes, smallest first: %s. To change "
                           "them, change task_efforts with update_project first." % (
                               value, ", ".join("%s (%s points)" % (e["name"], e["points"]) for e in model["efforts"])),
                           code="unknown_value", allowed=[e["name"] for e in model["efforts"]])
        for field, kind in (("milestone", "milestones"), ("epic", "epics")):
            names = [i["name"] for i in model[kind] + model.get("inherited_" + kind, [])]
            if key == field and value not in names:
                raise ApiError(HTTPStatus.BAD_REQUEST, "unknown %s %r; this project's %s (its own and its parent projects'): %s. "
                               "To add one, add it to %s with update_project first." % (field, value, kind, ", ".join(names) or "none", kind),
                               code="unknown_value", allowed=names)
        return value

    # -- paths, values and output --

    @staticmethod
    def clean_path(value, what="path"):
        """A project or task path as given: slashes trimmed, "" for the root."""
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a string" % what)
        path = value.replace("\\", "/").strip().strip("/")
        return "" if path == "." else path

    def check_project(self, path):
        if path and path not in self.found():
            raise ApiError(HTTPStatus.NOT_FOUND, "no such project: %s. Projects: %s (read_project without a path lists them)"
                           % (path, ", ".join(self.found()) or "none"), allowed=list(self.found()))

    def readme(self, path):
        """(README path, text, revision) of a project ("" for the root); text "" and revision None when it has none."""
        rel = "%s/README.md" % path if path else "README.md"
        try:
            data, rev = self.workspace.read(rel)
            return rel, data.decode("utf-8"), rev
        except (FileNotFoundError, UnicodeDecodeError):
            return rel, "", None

    @staticmethod
    def task_name(file):
        """A task's name, from its file: tasks/NAME.md or tasks/NAME/README.md."""
        parts = file.split("/")
        return parts[-2] if parts[-1].lower() == "readme.md" else parts[-1][:-3]

    def resolve_task(self, value):
        """(project, file, name) of a task given by its path (`homelab/k3s-cluster`) or its file's path."""
        raw = self.clean_path(value)
        if not raw:
            raise ApiError(HTTPStatus.BAD_REQUEST, "path must name a task: its project's path and its name, like homelab/k3s-cluster")
        if raw.lower().endswith(".md"):
            full, rel = self.workspace.resolve(raw)
            project, rest = self.task_project(rel)
            parts = rest.split("/")
            if project is not None and os.path.isfile(full) and (len(parts) == 1 or (len(parts) == 2 and parts[1].lower() == "readme.md")):
                return project, rel, self.task_name(rel)
            raise ApiError(HTTPStatus.NOT_FOUND, "no task file at %s" % raw)
        project, _, name = raw.rpartition("/")
        if project not in self.found():
            raise ApiError(HTTPStatus.NOT_FOUND, "no task %s: a task's path is its project's path and its name, like "
                           "homelab/k3s-cluster. Projects: %s" % (raw, ", ".join(self.found()) or "none"), allowed=list(self.found()))
        for file in (wpath(project, "tasks", name + ".md"), wpath(project, "tasks", name, "README.md")):
            if os.path.isfile(self.workspace.resolve(file)[0]):
                return project, file, name
        names = sorted(wpath(project, self.task_name(p)) for p in self.task_paths(project))
        raise ApiError(HTTPStatus.NOT_FOUND, "no task %r in project %s. Its tasks: %s"
                       % (name, project, ", ".join(names[:50]) or "none"), allowed=names)

    @staticmethod
    def line_value(key, value):
        """A one-line string argument, spaces collapsed; "" for None."""
        if value is None:
            return ""
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a single-line string" % key)
        return " ".join(value.split())

    @classmethod
    def line_arg(cls, args, key):
        return cls.line_value(key, args.get(key))

    @staticmethod
    def name_list(key, value):
        """A list of names (a list, or one comma-separated string); [] for None or empty."""
        if value is None or value == "":
            return []
        names = value if isinstance(value, list) else split_list(value) if isinstance(value, str) else None
        if names is None or not all(isinstance(n, str) and n.strip() and "," not in n and "\n" not in n and "\r" not in n
                                    for n in names):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a list of names, each without commas" % key)
        return list(dict.fromkeys(" ".join(n.split()) for n in names))

    @staticmethod
    def checked_links(value):
        """Files to attach: [{href, text}] from paths, URLs or {href, text}."""
        if value is None or value == "":
            return []
        if not isinstance(value, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "files must be a list of paths or URLs, or of {href, text}")
        out = []
        for item in value:
            href, text = (item, "") if isinstance(item, str) else (item.get("href"), item.get("text") or "") \
                if isinstance(item, dict) else (None, "")
            if not isinstance(href, str) or not href.strip() or re.search(r"[\s,]", href.strip()) or not isinstance(text, str) \
                    or "\n" in text:
                raise ApiError(HTTPStatus.BAD_REQUEST, "each file must be a path or URL without spaces or commas, or {href, text}")
            out.append({"href": href.strip(), "text": " ".join(text.split())})
        return out

    @staticmethod
    def project_title(path, text):
        fields, body = frontmatter(text)
        return (fields.get("title") or "").strip() or title_of(body, path.rsplit("/", 1)[-1] if path else "Taski")

    @staticmethod
    def task_ref(task):
        return wpath(task["_project"], task["slug"])

    @staticmethod
    def relation_out(r):
        return {"path": wpath(r["project"], r["slug"]), "title": r["title"], "status": r["status"],
                "closed": r["closed"], "written_here": r["declared_here"]}

    def task_brief_out(self, t):
        """A task in a project's list."""
        return {"path": self.task_ref(t), "project": t["_project"], "title": t["title"], "status": t["status"],
                "kind": t["kind"], "priority": t["priority"], "effort": t["effort"], "points": t["points"],
                "labels": t["tags"], "milestone": t["milestone"], "epic": t["epic"], "due": t["due"],
                "created": t["created"], "started": t["started"], "finished": t["finished"], "progress": t["progress"],
                "blocked": t["blocked"], **{kind: [self.relation_out(r)["path"] for r in t[kind]] for kind in RELATIONS}}

    def task_out(self, t):
        """A task as read_task gives it."""
        text = t["_text"]
        fields, _ = frontmatter(text)
        return {
            "path": self.task_ref(t), "file": t["path"], "project": t["_project"], "title": t["title"],
            "status": t["status"], "kind": t["kind"], "priority": t["priority"], "effort": t["effort"], "points": t["points"],
            "labels": t["tags"], "milestone": t["milestone"], "epic": t["epic"], "due": t["due"], "created": t["created"],
            "started": t["started"], "finished": t["finished"], "blocked": t["blocked"],
            **{kind: [self.relation_out(r) for r in t[kind]] for kind in RELATIONS},
            "missing_relations": t["missing_relations"],
            "files": files_of(fields, text),
            "checklist": [{k: item[k] for k in ("index", "state", "text")} for item in checklist_items(text)],
            "progress": t["progress"],
            "notes": notes_of(text, TASK_SECTIONS),
            "revision": t["revision"], "sha256": t["sha256"],
        }

    @staticmethod
    def progress(tasks):
        closed = [t for t in tasks if t["kind"] == "closed"]
        return {"tasks": len(tasks), "open": len(tasks) - len(closed), "done": len(closed),
                "blocked": sum(1 for t in tasks if t["kind"] != "closed" and t["blocked"]),
                "points": sum(t["points"] for t in tasks), "points_done": sum(t["points"] for t in closed)}

    # -- read --

    def tool_read_project(self, args):
        path = self.clean_path(args.get("path"))
        self.check_project(path)
        review = self.flag(args, "review")
        include = args.get("include")
        if include is None:
            include = [p for p in READ_PARTS if p != "review"]
        if not isinstance(include, list) or any(p not in READ_PARTS for p in include):
            raise ApiError(HTTPStatus.BAD_REQUEST, "include must be a list of: %s" % ", ".join(READ_PARTS),
                           code="unknown_value", allowed=list(READ_PARTS))
        review = review or "review" in include
        models, graph = self.load_graph()
        rel, text, rev = self.readme(path)
        fields, _ = frontmatter(text)
        model = models[path] if path in models else dict(project_model(fields, text), inherited_milestones=[], inherited_epics=[])
        # The root's progress counts every task, its list only its own (none unless the root is a project).
        tasks = [t for ts in graph.values() for t in ts] if not path else graph.get(path, [])
        lists = status_lists(model)
        motivation = motivation_of(text)
        order = {s: i for i, s in enumerate(model["statuses"])}
        out = {
            "path": path, "file": rel if rev else None, "revision": rev, "title": self.project_title(path, text),
            "status": fields.get("status") or "active", "created": fields.get("created") or "",
            "parent": models[path]["parent"] if path in models else None, "progress": self.progress(tasks),
        }
        if "setup" in include:
            out.update({"task_statuses_open": lists["open"], "task_statuses_closed": lists["closed"],
                        "task_priorities": model["priorities"], "task_efforts": model["efforts"], "task_labels": model["labels"]})
        if "milestones" in include:
            out["milestones"] = self.plan_items("milestone", path, model, text, models, graph)
        if "epics" in include:
            out["epics"] = self.plan_items("epic", path, model, text, models, graph)
        if "motivation" in include:
            out.update({"motivation_importance": motivation["value"], "motivation_confidence": motivation["confidence"],
                        "motivation_reward": motivation["reward"] or None})
        if "files" in include:
            out["files"] = files_of(fields, text)
        if "notes" in include:
            out["notes"] = notes_of(text, PROJECT_SECTIONS)
        if "projects" in include:
            out["projects"] = self.project_tree(path, models, graph)
        if "tasks" in include:
            out["tasks"] = [self.task_brief_out(t) for t in sorted(graph.get(path, []), key=lambda t: (
                order.get(t["status"], len(order)), t["title"].lower()))]
        if review:
            out["review"] = self.review(path, args)
        return out

    def plan_items(self, key, project, model, text, models, graph):
        """A project's milestones or epics, each with notes and progress: its own (counting the sub-projects' tasks
        that use them), names its tasks use that it does not list (`listed`: false) and its parents' (`inherited_from`)."""
        tasks = graph.get(project, [])
        heading = "Milestones" if key == "milestone" else "Epics"
        own, inherited = model[key + "s"], model["inherited_" + key + "s"]
        names = {i["name"] for i in own} | {i["name"] for i in inherited}
        extra = sorted({t[key] for t in tasks if t[key] and t[key] not in names})
        rows = [(item, True, None) for item in own] + [({"name": n}, False, None) for n in extra]
        rows += [(item, True, item["from"]) for item in inherited]
        out = []
        for item, listed, source in rows:
            notes_text = text if source is None else models.get(source, {}).get("_readme", "")
            notes = milestone_rewards(notes_text, heading).get(item["name"], "") if notes_text else ""
            mine = [t for t in tasks if t[key] == item["name"]]
            sub = self.rolled_up_tasks(models, graph, project, key, item["name"]) if listed and source is None and project in models else []
            entry = {"name": item["name"]}
            if key == "milestone":
                entry["due"] = item.get("due", "")
            entry["notes"] = notes or item.get("notes", "")
            if not listed:
                entry["listed"] = False
            if source is not None:
                entry["inherited_from"] = source
            entry["progress"] = dict(self.progress(mine + sub), from_sub_projects=len(sub))
            out.append(entry)
        return out

    def project_tree(self, parent, models, graph):
        """The projects one level below `parent` ("" for the root), each with its own below it."""
        out = []
        for name in sorted(models):
            up = models[name]["parent"]
            if name == parent or not (up == parent or (not parent and up not in models)):
                continue
            readme = models[name].get("_readme", "")
            out.append({"path": name, "title": self.project_title(name, readme),
                        "status": frontmatter(readme)[0].get("status") or "active",
                        "progress": self.progress(graph.get(name, [])), "projects": self.project_tree(name, models, graph)})
        return out

    def tool_find_tasks(self, args):
        project = self.clean_path(args.get("project"))
        self.check_project(project)
        models, graph = self.load_graph()
        if project:
            def below(name):  # the project itself or one under it, at any depth
                seen = set()
                while name is not None and name not in seen:
                    if name == project:
                        return True
                    seen.add(name)
                    name = models[name]["parent"] if name in models else None
                return False
            names = [n for n in graph if below(n)]
        else:
            names = list(graph)
        kinds = args.get("kind")
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if kinds is not None and (not isinstance(kinds, list) or any(k not in ("open", "active", "closed") for k in kinds)):
            raise ApiError(HTTPStatus.BAD_REQUEST, "kind must be open, active or closed, or a list of them",
                           code="unknown_value", allowed=["open", "active", "closed"])
        text_filters = {}
        for key in ("status", "label", "priority", "milestone", "epic"):
            if key in args:
                text_filters[key] = self.line_value(key, args[key])
        days = {}
        for key in ("due_before", "due_after", "created_since", "finished_since"):
            if key in args:
                days[key] = self.line_value(key, args[key])
                if not valid_date(days[key]):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a real date as YYYY-MM-DD" % key)
        blocked = args.get("blocked")
        if blocked is not None and not isinstance(blocked, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, "blocked must be true or false")
        sort = args.get("sort", "board")
        if sort not in ("board", "due", "finished"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "sort must be board, due or finished", code="unknown_value",
                           allowed=["board", "due", "finished"])
        limit = args.get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be a whole number from 1 to 500")

        def keep(t):
            if kinds is not None and t["kind"] not in kinds:
                return False
            for key, value in text_filters.items():
                if key == "label":
                    if value not in t["tags"]:
                        return False
                elif t[key] != value:
                    return False
            due = t["due"] if DATE_RE.match(t["due"]) else ""
            if "due_before" in days and not (due and due < days["due_before"]):
                return False
            if "due_after" in days and not (due and due > days["due_after"]):
                return False
            if "created_since" in days and not (t["created"] and t["created"] >= days["created_since"]):
                return False
            if "finished_since" in days and not (t["finished"] and t["finished"] >= days["finished_since"]):
                return False
            return blocked is None or t["blocked"] == blocked

        found = [t for n in sorted(names) for t in graph[n] if keep(t)]
        if sort == "due":
            found.sort(key=lambda t: (t["due"] or "9999", t["title"].lower()))
        elif sort == "finished":
            found.sort(key=lambda t: (t["finished"] or ""), reverse=True)
        else:
            def board(t):
                order = models[t["_project"]]["statuses"] if t["_project"] in models else []
                return (t["_project"], order.index(t["status"]) if t["status"] in order else len(order), t["title"].lower())
            found.sort(key=board)
        return {"count": len(found), "truncated": len(found) > limit, "tasks": [self.task_brief_out(t) for t in found[:limit]]}

    def tool_read_task(self, args):
        _, file, _ = self.resolve_task(args.get("path"))
        task = self.find_task(self.load_graph()[1], file)
        if task is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "no task at %s" % file)
        return self.task_out(task)

    # -- the motivation engine's review --

    def engine_run(self, args):
        """(today, projects as the engine reads them, titles) over every allowed project."""
        today = self.arg(args, "today", False) or datetime.date.today().isoformat()
        if not valid_date(today):
            raise ApiError(HTTPStatus.BAD_REQUEST, "today must be a real date as YYYY-MM-DD, got %r" % today)
        models, graph = self.load_graph()
        projects, titles = [], {}
        for name in graph:
            text = models[name]["_readme"]
            titles[name] = self.project_title(name, text)
            projects.append(engine_project(name, models[name], text, graph[name]))
        return today, projects, titles

    @staticmethod
    def count(args, key, default):
        value = args.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a whole number from 1 to 100" % key)
        return value

    @staticmethod
    def forecast_out(f, paths, burnup=False):
        """A forecast for agents: pace per week instead of per day, `notes` for the milestone's notes, tasks by path;
        the burn-up only where asked."""
        out = dict(f, pace_per_week=round1(f["pace"] * 7), pace_needed_per_week=round1(f["pace_needed"] * 7))
        if out.get("fix") and out["fix"].get("cut_tasks"):
            out["fix"] = dict(out["fix"], cut_tasks=[paths.get(file, file) for file in out["fix"]["cut_tasks"]])
        for key in ("pace", "pace_needed") + (() if burnup else ("burnup", "start")):
            del out[key]
        if "reward" in out:
            out["notes"] = out.pop("reward")
        return out

    @staticmethod
    def brief(p, t):
        """The same short form of a task in every part of a review."""
        return {"path": wpath(t["_project"], t["slug"]), "title": t["title"], "status": t["status"],
                "priority": t["priority"], "effort": t["effort"], "points": points_of(p, t), "due": t["due"],
                "milestone": t["milestone"], "started": t["started"]}

    def suggested_out(self, r, p):
        return dict(self.brief(p, r["task"]), project=r["project"], score=r["score"], reasons=r["reasons"])

    @staticmethod
    def task_paths_of(p):
        """{file: task path} of an engine project's tasks."""
        return {t["path"]: wpath(t["_project"], t["slug"]) for t in p["tasks"]}

    def insights_out(self, p, s, today):
        out, paths = [], self.task_paths_of(p)
        for i in project_insights(p, s, today, limit=100):
            i = dict(i, tasks=[paths.get(file, file) for file in i["tasks"]])
            i["motivation"] = i.pop("goal")
            out.append(i)
        return out

    def review(self, path, args):
        today, projects, titles = self.engine_run(args)
        if not path:
            limit, per_project = self.count(args, "limit", 5), self.count(args, "per_project", 2)
            result = analyze(projects, today, limit=limit, per_project=per_project)
            by_name = {p["path"]: p for p in projects}
            lines = []
            for rep in result["projects"]:
                s, m = rep["signals"], rep["signals"]["motivation"]
                nxt = s["next_milestone"]
                lines.append({"path": rep["project"]["path"], "title": titles[rep["project"]["path"]],
                              "status": rep["project"]["status"], "health": s["health"], "health_reason": s["health_reason"],
                              "ready": s["ready"], "overdue": s["overdue"], "active": s["active"],
                              "motivation_importance": s["value"] or None, "motivation_confidence": s["confidence"] or None,
                              "motivation_reward": s["reward"] or None,
                              "motivation_score": m["score"] if m else None, "on_track": m["on_track"] if m else None,
                              "lever": m["lever"] if m else None, "traction": s["traction"], "streak_weeks": s["streak"],
                              "next_milestone": {k: nxt[k] for k in ("name", "due", "state", "projected", "fit", "days_late",
                                                                      "points_left")} if nxt else None})
            return {"today": today, "totals": result["totals"], "projects": lines,
                    "suggested": [self.suggested_out(r, by_name[r["project"]]) for r in result["next"]]}
        limit = self.count(args, "limit", 10)
        p = next(q for q in projects if q["path"] == path)
        s = project_signals(p, today)
        ranked = rank_tasks(p, s, today)
        m = s["motivation"]
        return {
            "today": today, "health": s["health"], "health_reason": s["health_reason"],
            "counts": {k: s[k] for k in ("open", "ready", "active", "blocked", "overdue", "done7", "done30", "done_prev30",
                                         "points30", "points_prev30")},
            "last_finished": s["last_finished"] or None,
            "days_since_finished": s["days_since_finished"], "days_since_activity": s["days_since_activity"],
            "pace_per_week": round1(s["pace"] * 7), "traction": s["traction"], "streak_weeks": s["streak"],
            "weeks": s["weeks"], "points_this_week": s["weeks"][-1]["points"],
            "milestones": [self.forecast_out(f, self.task_paths_of(p), burnup=True) for f in s["milestones"]],
            "next_milestone": s["next_milestone"]["name"] if s["next_milestone"] else None,
            "milestones_reached": [f["name"] for f in s["milestones"] if f["reached"] and days_between(f["reached"], today) < 7],
            "motivation": dict(m, lever_hint=LEVER_HINTS[m["lever"]]) if m else None,
            "insights": self.insights_out(p, s, today),
            "wins": [self.brief(p, t) for t in s["wins"]],
            "stuck": [self.brief(p, t) for t in s["stuck"]],
            "large_without_steps": [self.brief(p, t) for t in s["large_without_steps"]],
            "suggested": [self.suggested_out(r, p) for r in ranked[:limit]],
            "ready_count": len(ranked),
        }

    # -- tasks: create, update, delete --

    TASK_INPUT = ("title",) + TASK_FIELDS + ("labels_add", "labels_remove") + tuple(RELATIONS) + \
        ("files", "notes", "notes_append", "checklist_set", "checklist_add")

    @staticmethod
    def check_notes(key, notes, sections, has_title=True):
        """Refuse notes that would change how the file reads: a `## heading` of a section that holds fields (it would
        be read as that field, next to the real one), a code fence left open (it would hide the sections after it),
        or, in a file without a title (`has_title` false), a `# heading` (it would become the title)."""
        lines = split_lines(notes)
        prose = prose_indexes(lines + [""])
        if len(lines) not in prose:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s opens a code block (``` or ~~~) it does not close" % key)
        reserved = {s.lower(): s for s in sections}
        for i in prose:
            if not has_title and i < len(lines) and re.match(r"^#\s+\S", lines[i]):
                raise ApiError(HTTPStatus.BAD_REQUEST, "%s may not start a line with \"# \": this task has no title, so it "
                               "would become one. Set the title first, or use \"## \" or deeper" % key)
            m = re.match(r"^##\s+(.+?)\s*$", lines[i]) if i < len(lines) else None
            if m and m.group(1).lower() in reserved:
                raise ApiError(HTTPStatus.BAD_REQUEST, "%s may not contain the heading \"## %s\": that section holds a "
                               "field. Set it with %s, or use another heading" % (
                                   key, reserved[m.group(1).lower()],
                                   "files" if m.group(1).lower() == "files" else "blocked_by, blocks or related"))

    @staticmethod
    def checklist_warnings(before, after):
        """Warnings for what new notes did to the checklist: items left out (counted, so a repeated text counts each
        time) and items kept with another state (`c: done → open`), matched by text in order."""
        states = collections.defaultdict(list)
        for item in after:
            states[item["text"]].append(item["state"])
        dropped, moved = [], []
        for item in before:
            if states[item["text"]]:
                now = states[item["text"]].pop(0)
                if now != item["state"]:
                    moved.append("%s: %s → %s" % (item["text"], item["state"], now))
            else:
                dropped.append(item["text"])
        out = []
        if dropped:
            out.append("warning: the new notes leave out %d checklist item%s: %s"
                       % (len(dropped), "" if len(dropped) == 1 else "s", "; ".join(dropped)))
        if moved:
            out.append("warning: the new notes change the state of %d checklist item%s: %s"
                       % (len(moved), "" if len(moved) == 1 else "s", "; ".join(moved)))
        return out

    def apply_task_fields(self, text, fields, model, task):
        """(text, changes): `text` with `fields` written the way update_task writes them. Every value is checked first.
        `task` is the task (its _project and path), or a stand-in for one being created."""
        if not isinstance(fields, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object")
        unknown = [k for k in fields if k not in self.TASK_INPUT]
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, "cannot set %s; fields: %s" % (", ".join(unknown), ", ".join(self.TASK_INPUT)),
                           code="unknown_value", allowed=list(self.TASK_INPUT))
        if "labels_add" in fields or "labels_remove" in fields:
            if "labels" in fields:
                raise ApiError(HTTPStatus.BAD_REQUEST, "give labels, or labels_add and labels_remove, not both")
            current = split_list(frontmatter(text)[0].get("labels"))
            add = self.name_list("labels_add", fields.get("labels_add"))
            remove = self.name_list("labels_remove", fields.get("labels_remove"))
            fields = dict({k: v for k, v in fields.items() if k not in ("labels_add", "labels_remove")},
                          labels=[x for x in current if x not in remove] + [x for x in add if x not in current and x not in remove])
        notes = None
        if "notes" in fields or "notes_append" in fields:
            for key in ("notes", "notes_append"):
                if key in fields and not isinstance(fields[key], str):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be text" % key)
            if "notes" in fields and "checklist_set" in fields:
                raise ApiError(HTTPStatus.BAD_REQUEST, "notes replaces the checklist too: give notes, or checklist_set, not both")
            fm_fields, body = frontmatter(text)
            body_lines = split_lines(body)
            has_title = "title" in fm_fields or any(re.match(r"^#\s+\S", body_lines[i]) for i in prose_indexes(body_lines))
            for key in ("notes", "notes_append"):
                if key in fields:
                    self.check_notes(key, fields[key], TASK_SECTIONS, has_title)
            notes = fields["notes"] if "notes" in fields else notes_of(text, TASK_SECTIONS)
            if fields.get("notes_append", "").strip():
                notes = "%s\n\n%s" % (notes.strip(), fields["notes_append"].strip()) if notes.strip() else fields["notes_append"]
        title = None
        if "title" in fields:
            title = self.line_value("title", fields["title"])
            if not title:
                raise ApiError(HTTPStatus.BAD_REQUEST, "title must not be empty")
        checked = {k: self.checked_value(k, fields[k], model) for k in TASK_FIELDS if k in fields}
        relations = {}
        if any(k in fields for k in RELATIONS):
            _, graph = self.load_graph()
            task = self.find_task(graph, task["path"]) or task
            for kind in RELATIONS:
                if kind in fields:
                    relations[kind] = self.checked_relation(kind, fields[kind], task, graph)
            final = {kind: relations[kind] if kind in relations else task["_own"].get(kind, []) for kind in RELATIONS}
            self.check_no_cycle(task, {k: v or [] for k, v in final.items()}, graph)
        files = self.checked_links(fields["files"]) if "files" in fields else None
        items = checklist_items(text)
        states = {}
        for item in fields.get("checklist_set") or []:
            index, state = (item.get("index"), item.get("state")) if isinstance(item, dict) else (None, None)
            if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= len(items) or state not in CHECK_MARKS:
                raise ApiError(HTTPStatus.BAD_REQUEST, "checklist_set takes {index, state}: index from 1 to %d (read_task "
                               "lists them), state one of %s" % (len(items), ", ".join(CHECK_MARKS)))
            states[index] = state
        adds = []
        for item in fields.get("checklist_add") or []:
            line, state = (item, "open") if isinstance(item, str) else (item.get("text"), item.get("state") or "open") \
                if isinstance(item, dict) else (None, None)
            if not isinstance(line, str) or not line.strip() or "\n" in line or state not in CHECK_MARKS:
                raise ApiError(HTTPStatus.BAD_REQUEST, "checklist_add takes one-line texts, or {text, state} with state one "
                               "of %s" % ", ".join(CHECK_MARKS))
            adds.append((" ".join(line.split()), state))
        if len(adds) > 30:
            raise ApiError(HTTPStatus.BAD_REQUEST, "checklist_add takes at most 30 items at once")
        # A status change also sets or clears `started` and `finished`, unless the caller gives them.
        old_fields = frontmatter(text)[0]
        old_status = old_fields.get("status") or model["initial"]
        if "status" in checked and checked["status"] != old_status:
            for key, value in status_dates(model, old_fields, old_status, checked["status"], datetime.date.today().isoformat()).items():
                checked.setdefault(key, value)
        changes = []
        if notes is not None:
            before = checklist_items(text)
            text = set_notes(text, notes, TASK_SECTIONS)
            changes.append("notes: %s" % ("appended" if "notes" not in fields else "replaced"))
            changes += self.checklist_warnings(before, checklist_items(text))
            items = checklist_items(text)
        if title is not None:
            text = set_title(text, title)
            changes.append("title: %s" % title)
        for key in TASK_FIELDS:  # a fixed order, whatever order the caller used
            if key in checked:
                text = set_field(text, key, checked[key])
                changes.append("%s: %s" % (key, "cleared" if checked[key] is None else checked[key]))
        for kind, names in relations.items():
            key = RELATIONS[kind]
            if key not in frontmatter(text)[0] and section_items(text, section_heading(key)):
                text = set_section_items(text, section_heading(key), names or [])  # a relation kept as a list stays there
            else:
                text = set_field(text, key, ", ".join(names) if names else None)
            changes.append("%s: %s" % (kind, ", ".join(names) if names else "cleared"))
        if files is not None:
            text = set_files(text, files)
            changes.append("files: %s" % (", ".join(f["href"] for f in files) or "cleared"))
        if states:
            text = set_check_states(text, states)
            changes += ["checklist %d (%s): %s" % (i, items[i - 1]["text"], s) for i, s in sorted(states.items())]
        if adds:
            text = add_check_items(text, adds)
            changes += ["checklist add (%s): %s" % (s, line) for line, s in adds]
        return text, changes

    def tool_create_task(self, args):
        project = self.clean_path(args.get("project"), "project")
        if project not in self.found():
            raise ApiError(HTTPStatus.BAD_REQUEST, "no such project: %s. The root holds tasks only when it has a tasks/ "
                           "folder or its README lists tasks" % (project or '""'))
        title = self.line_arg(args, "title")
        if not title:
            raise ApiError(HTTPStatus.BAD_REQUEST, "title must not be empty")
        single = args.get("single_file", True)
        if not isinstance(single, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, "single_file must be true or false")
        fields = args.get("fields", {})
        if not isinstance(fields, dict) or "title" in fields or "checklist_set" in fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object of task fields (the title is given as title)")
        model, readme = self.load_project(project)
        base = slugify(title)
        slug, n = base, 2

        def taken(name):  # tasks/NAME.md and tasks/NAME/ would be the same task name
            return any(os.path.exists(self.workspace.resolve(wpath(project, "tasks", name + ext))[0]) for ext in (".md", ""))

        while taken(slug):
            slug = "%s-%d" % (base, n)
            n += 1
        path = wpath(project, "tasks", slug + ".md" if single else slug + "/README.md")
        # New tasks start with "normal" when the project lists it, else with no priority.
        head = ["---", "status: %s" % model["initial"]]
        if "normal" in model["priorities"]:
            head.append("priority: normal")
        text = "\n".join(head + ["created: %s" % datetime.date.today().isoformat(), "---", "", "# %s" % title, "", ""])
        stand_in = {"_project": project, "path": path, "slug": slug, "title": title, "_own": {k: [] for k in RELATIONS}}
        text, changes = self.apply_task_fields(text, fields, model, stand_in)
        href = "./" + (path[len(project) + 1:] if project else path)
        readme_path = wpath(project, "README.md")
        if readme:
            listed = add_list_link(readme, "tasks", "Tasks", href, title)
        else:
            listed = "\n".join(["# %s" % self.project_title(project, ""), "", "## Tasks", "",
                                "- [%s](%s)" % (re.sub(r"[\[\]]", "", title), href), ""])
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": wpath(project, slug), "file": path, "changes": changes, "content": text,
                    "diffs": [self.diff_entry(path, text), self.diff_entry(readme_path, listed)]}
        self.workspace.make_dir(wpath(project, "tasks"))
        if not single:
            self.workspace.make_dir(wpath(project, "tasks", slug))
        self.workspace.write(path, text.encode("utf-8"), if_none_match="*")
        if readme:
            _, readme_rev = self.workspace.read(readme_path)
            self.workspace.write(readme_path, listed.encode("utf-8"), if_match=readme_rev)
        else:
            self.workspace.write(readme_path, listed.encode("utf-8"), if_none_match="*")
        created = self.task_out(self.find_task(self.load_graph()[1], path))
        emit_mcp_event("task.created", created)
        return dict(created, changes=changes)

    def tool_update_task(self, args):
        project, file, slug = self.resolve_task(args.get("path"))
        fields = args.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object with at least one of: %s" % ", ".join(self.TASK_INPUT))
        model, _ = self.load_project(project)
        data, current = self.workspace.read(file)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(HTTPStatus.CONFLICT, "not a UTF-8 text file")
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != current:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        stand_in = {"_project": project, "path": file, "slug": slug, "title": "", "_own": {k: [] for k in RELATIONS}}
        new, changes = self.apply_task_fields(text, fields, model, stand_in)
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": wpath(project, slug), "file": file, "changes": changes,
                    "diffs": [self.diff_entry(file, new, text)]}
        if new != text:
            self.workspace.write(file, new.encode("utf-8"), if_match=current)
        updated = self.task_out(self.find_task(self.load_graph()[1], file))
        emit_mcp_event("task.updated", dict(updated, changed=sorted(fields)))
        return dict(updated, changes=changes)

    def tree_files(self, rel):
        """Every file below a folder, as workspace paths."""
        full, rel = self.workspace.resolve(rel)
        out = []
        for folder, dirs, files in os.walk(full):
            dirs.sort()
            base = self.workspace.rel_of(folder)
            out += [wpath(base, name) for name in sorted(files)]
        return out

    def tool_delete_task(self, args):
        project, file, slug = self.resolve_task(args.get("path"))
        _, current = self.workspace.read(file)
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != current:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        in_folder = file.lower().endswith("/readme.md")
        folder = file.rpartition("/")[0] if in_folder else None
        attached = wpath(project, "files", slug)
        attached = attached if not in_folder and os.path.isdir(self.workspace.resolve(attached)[0]) else None
        files = (self.tree_files(folder) if folder else [file]) + (self.tree_files(attached) if attached else [])
        task = self.find_task(self.load_graph()[1], file)
        referenced = sorted({wpath(r["project"], r["slug"]) for kind in RELATIONS for r in (task[kind] if task else [])
                             if not r["declared_here"]})
        readme_path, readme, readme_rev = self.readme(project)
        unlisted = unlist_task(readme, project, file) if readme else readme
        out = {"path": wpath(project, slug), "files": files, "unlisted": unlisted != readme, "referenced_by": referenced}
        if self.flag(args, "dry_run"):
            return dict(out, dry_run=True, diffs=[self.diff_entry(readme_path, unlisted)] if unlisted != readme else [])
        stamp = trash_stamp()
        out["trash"] = [self.workspace.trash(folder or file, stamp)]
        if attached:
            out["trash"].append(self.workspace.trash(attached, stamp))
        if unlisted != readme:
            self.workspace.write(readme_path, unlisted.encode("utf-8"), if_match=readme_rev)
        emit_mcp_event("task.deleted", {"path": out["path"], "file": file, "project": project,
                                        "title": task["title"] if task else slug})
        return dict(out, deleted=True)

    # -- projects: create, update, delete --

    PROJECT_INPUT = tuple(_PROJECT_FIELDS)
    STATUS_KEYS = {"task_statuses_open": "task-statuses-open", "task_statuses_closed": "task-statuses-closed"}
    LIST_KEYS = {"task_priorities": "task-priorities", "task_labels": "task-labels"}
    MOTIVATION_KEYS = {"motivation_importance": "value", "motivation_confidence": "confidence", "motivation_reward": "reward"}

    def plan_entries(self, key, value):
        """Milestones or epics as given (`MVP (2026-12-01): notes`, or {name, due, notes}), checked: [{name, due, notes}].
        notes is None where none are given: the ones the file has are kept."""
        if value is None or value == "":
            return []
        if not isinstance(value, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a list" % key)
        out = []
        for item in value:
            if isinstance(item, str):  # `MVP (2026-12-01): notes`; without notes the file's are kept
                entry = list_entry(item) or {}
                entry["notes"] = entry.get("notes") or None
            elif isinstance(item, dict):  # notes left out are kept, "" clears them
                entry = {"name": item.get("name"), "due": item.get("due") or "", "notes": item.get("notes")}
            else:
                entry = {}
            name, due, notes = entry.get("name"), entry.get("due", ""), entry.get("notes")
            if not isinstance(name, str) or not name.strip() or re.search(r"[,:()\n\r]", name):
                raise ApiError(HTTPStatus.BAD_REQUEST, "each of %s needs a name without commas, colons or brackets" % key)
            if key == "epics" and due:
                raise ApiError(HTTPStatus.BAD_REQUEST, "epics have no dates; milestones do")
            if not isinstance(due, str) or (due and not valid_date(due)):
                raise ApiError(HTTPStatus.BAD_REQUEST, "%s: due must be a real date as YYYY-MM-DD" % name)
            name, notes = " ".join(name.split()), None if notes is None else self.line_value("notes", notes)
            if any(e["name"] == name for e in out):
                raise ApiError(HTTPStatus.BAD_REQUEST, "%s lists %s twice" % (key, name))
            out.append({"name": name, "due": due, "notes": notes})
        return out

    def edited_entries(self, key, model, sets, removes):
        """The milestones or epics after `<key>_set` (change or add named items; only what is given changes) and
        `<key>_remove` (take items off), the others kept as they are. Notes None: the file's are kept."""
        entries = [{"name": i["name"], "due": i.get("due", ""), "notes": None} for i in model[key]]
        names = [e["name"] for e in entries]
        removed = self.name_list(key + "_remove", removes)
        unknown = [n for n in removed if n not in names]
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s_remove: not in the list: %s" % (key, ", ".join(unknown)),
                           code="unknown_value", allowed=names)
        entries = [e for e in entries if e["name"] not in removed]
        if sets is not None and not isinstance(sets, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s_set must be a list" % key)
        for item in sets or []:
            e = self.plan_entries(key, [item])[0]
            has_due = "due" in item if isinstance(item, dict) else bool(e["due"])
            same = next((x for x in entries if x["name"] == e["name"]), None)
            if same is None:
                entries.append(e)
                continue
            if has_due:
                same["due"] = e["due"]
            if e["notes"] is not None:
                same["notes"] = e["notes"]
        return entries

    def effort_entries(self, value):
        """Effort sizes as given (`M=3`, `3` or {name, points}), checked: "S=1, M=3" ready to write, or None."""
        if value is None or value == "" or value == []:
            return None
        if not isinstance(value, list):
            raise ApiError(HTTPStatus.BAD_REQUEST, "task_efforts must be a list")
        out, names = [], set()
        for item in value:
            if isinstance(item, dict):
                name, points = item.get("name"), item.get("points")
            elif isinstance(item, str):
                m = re.match(r"^\s*(.+?)\s*=\s*(\d+)\s*$", item)
                name, points = (m.group(1), int(m.group(2))) if m else (item.strip(), int(item) if item.strip().isdigit() else None)
            else:
                name, points = None, None
            if not isinstance(name, str) or not name.strip() or re.search(r"[,=\n\r]", name) or name in names:
                raise ApiError(HTTPStatus.BAD_REQUEST, "each effort size needs its own name, without commas or =")
            if isinstance(points, bool) or not isinstance(points, int) or not MIN_POINTS <= points <= MAX_POINTS:
                raise ApiError(HTTPStatus.BAD_REQUEST, "effort %s: points must be a whole number from %d to %d"
                               % (name, MIN_POINTS, MAX_POINTS))
            names.add(name)
            out.append(name if name == str(points) else "%s=%d" % (name, points))
        return ", ".join(out)

    def apply_project_fields(self, text, fields, model, path):
        """(text, changes, other READMEs to write {path: (text, revision)}): a project README with
        `fields` written the way update_project writes them. Every value is checked first."""
        if not isinstance(fields, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object")
        unknown = [k for k in fields if k not in self.PROJECT_INPUT]
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, "cannot set %s; fields: %s. Use write_file for the notes."
                           % (", ".join(unknown), ", ".join(self.PROJECT_INPUT)), code="unknown_value", allowed=list(self.PROJECT_INPUT))
        v = {}
        if "title" in fields:
            v["title"] = self.line_value("title", fields["title"])
            if not v["title"]:
                raise ApiError(HTTPStatus.BAD_REQUEST, "title must not be empty")
        if "status" in fields:
            v["status"] = self.line_value("status", fields["status"])
            if v["status"] and v["status"] not in PROJECT_STATUSES:
                raise ApiError(HTTPStatus.BAD_REQUEST, "status must be one of %s" % ", ".join(PROJECT_STATUSES))
        if "created" in fields:
            v["created"] = self.line_value("created", fields["created"])
            if v["created"] and not valid_date(v["created"]):
                raise ApiError(HTTPStatus.BAD_REQUEST, "created must be a real date as YYYY-MM-DD")
        for key in list(self.STATUS_KEYS) + list(self.LIST_KEYS):
            if key in fields:
                v[key] = self.name_list(key, fields[key])
        warnings = []
        if any(k in v for k in self.STATUS_KEYS):
            now = status_lists(model)
            open_ = v.get("task_statuses_open", now["open"]) or list(OPEN_STATUSES)
            closed = v.get("task_statuses_closed", now["closed"]) or list(CLOSED_STATUSES)
            both = [s for s in open_ if s in closed]
            if both:
                raise ApiError(HTTPStatus.BAD_REQUEST, "a status cannot be both open and closed: %s" % ", ".join(both))
            used = sorted({t["status"] for t in (self.load_tasks(path, model) if path else [])} - set(open_) - set(closed))
            if used:
                warnings.append("tasks still use %s, which neither list has: they count as in the first open status "
                                "until moved" % ", ".join(used))
        if "task_efforts" in fields:
            v["task_efforts"] = self.effort_entries(fields["task_efforts"])
        for key in ("milestones", "epics"):
            if key in fields:
                v[key] = self.plan_entries(key, fields[key])
            if key + "_set" in fields or key + "_remove" in fields:
                if key in fields:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "give %s, or %s_set and %s_remove, not both" % (key, key, key))
                v[key] = self.edited_entries(key, model, fields.get(key + "_set"), fields.get(key + "_remove"))
        # The lists replace the old ones: say which dropped names tasks still use (here or in sub-projects).
        for key, field in (("milestones", "milestone"), ("epics", "epic")):
            gone = [i["name"] for i in model[key] if key in v and i["name"] not in {e["name"] for e in v[key]}]
            if gone and path in self.found():
                models, graph = self.load_graph()
                for name in gone:
                    users = [t for t in graph.get(path, []) if t[field] == name]
                    users += self.rolled_up_tasks(models, graph, path, field, name)
                    if users:
                        warnings.append("%s %r is no longer listed, but %s still %s it: %s. Move them with update_task "
                                        "or keep it in the list" % (field, name, plural(len(users), "task"),
                                                                    "uses" if len(users) == 1 else "use",
                                                                    ", ".join(self.task_ref(t) for t in users)))
        for key, internal in self.MOTIVATION_KEYS.items():
            if key not in fields:
                continue
            value = fields[key]
            if internal == "reward":
                if value is not None and (not isinstance(value, str) or "\n" in value or "\r" in value):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "motivation_reward must be one line of text, or null to clear it")
                v[key] = " ".join((value or "").split())
            else:
                if value is not None and (isinstance(value, bool) or value not in (1, 2, 3, 4, 5)):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a whole number from 1 to 5, or null to clear it" % key)
                v[key] = "" if value is None else str(value)
        if "files" in fields:
            v["files"] = self.checked_links(fields["files"])

        changes = []
        if "title" in v:
            text = set_title(text, v["title"])
            changes.append("title: %s" % v["title"])
        for key in ("status", "created"):
            if key in v:
                text = set_field(text, key, v[key] or None)
                changes.append("%s: %s" % (key, v[key] or "cleared"))
        for key, file_key in dict(self.STATUS_KEYS, **self.LIST_KEYS).items():
            if key in v:
                text = set_field(text, file_key, ", ".join(v[key]) or None)
                changes.append("%s: %s" % (key, ", ".join(v[key]) or "default"))
        if "task_efforts" in v:
            text = set_field(text, "task-efforts", v["task_efforts"])
            changes.append("task_efforts: %s" % (v["task_efforts"] or "default"))
        for key, heading in (("milestones", "Milestones"), ("epics", "Epics")):
            if key not in v:
                continue
            kept = milestone_rewards(text, heading)
            entries = [dict(e, notes=kept.get(e["name"], "") if e["notes"] is None else e["notes"]) for e in v[key]]

            def item(e, dated):
                return e["name"] + (" (%s)" % e["due"] if dated and e["due"] else "") + (": %s" % e["notes"] if e["notes"] else "")
            in_section = key not in frontmatter(text)[0] and section_range(split_lines(text), heading) is not None
            if in_section:
                text = set_section_items(text, heading, [item(e, True) for e in entries])
            else:
                text = set_field(text, key, ", ".join(item(dict(e, notes=""), True) for e in entries) or None)
                with_notes = [item(dict(e, due=""), False) for e in entries if e["notes"]]
                if with_notes or section_range(split_lines(text), heading) is not None:
                    text = set_section_items(text, heading, with_notes)
            changes.append("%s: %s" % (key, ", ".join(item(e, True) for e in entries) or "none"))
        now = motivation_of(text)
        for key, internal in self.MOTIVATION_KEYS.items():
            if key not in v:
                continue
            new, old = v[key], (now[internal] or "") if internal == "reward" else str(now[internal] or "")
            if new == old:
                continue
            file_key, sub = MOTIVATION[internal]
            in_section = set_subsection_value(text, "Motivation", sub, new or None) \
                if file_key not in frontmatter(text)[0] else None
            text = in_section if in_section is not None else set_field(text, file_key, new or None)
            changes.append("%s: %s → %s" % (key, old or "none", new or "none"))
        if "files" in v:
            text = set_files(text, v["files"])
            changes.append("files: %s" % (", ".join(f["href"] for f in v["files"]) or "cleared"))
        others = {}
        if "projects" in fields:
            text, others, moved = self.relist_projects(path, text, self.name_list("projects", fields["projects"]))
            changes += moved
        return text, changes + ["warning: %s" % w for w in warnings], others

    def relist_projects(self, path, text, wanted):
        """(text, other READMEs {path: (text, revision)}, changes): README `text` of project `path` listing exactly the
        projects `wanted`. One it did not list is taken off the list of any other project that listed it; one it drops
        that sits in a nested folder is listed at the root, so it is still found."""
        found = self.found()
        bad = [w for w in wanted if w not in found]
        if bad:
            raise ApiError(HTTPStatus.BAD_REQUEST, "not projects: %s. Create one with create_project first" % ", ".join(bad))
        above, up = set(), path
        while up:
            above.add(up)
            up = found.get(up, "")
        loops = [w for w in wanted if w in above]
        if loops:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s cannot be listed below %s: it is the project itself or above it"
                           % (", ".join(loops), path or "the root"))
        listed = listed_folders(path, text)
        add = [w for w in wanted if w not in listed]
        drop = [l for l in listed if l not in wanted and l in found]
        changes = []
        if drop:
            text = unlist_projects(text, path, set(drop))
            changes.append("projects: took off %s" % ", ".join(drop))
        for w in add:
            text = add_list_link(text, "projects", "Projects", folder_href(path, w), self.project_title(w, self.readme(w)[1]))
            changes.append("projects: listed %s" % w)
        others = {}

        def other(owner):
            rel, t, rev = self.readme(owner)
            return others.setdefault(rel, {"owner": owner, "text": t, "rev": rev, "was": t})

        for owner in [""] + list(found):
            if owner == path or not add:
                continue
            entry = other(owner)
            entry["text"] = unlist_projects(entry["text"], owner, set(add))
            if entry["text"] != entry["was"]:
                changes.append("%s: took off %s" % (owner or "workspace root", ", ".join(a for a in add if a in listed_folders(owner, entry["was"]))))
        for d in drop:
            if "/" not in d and os.path.isdir(os.path.join(self.workspace.root, d, "tasks")):
                continue  # a top-level folder with a tasks/ folder is a project anyway
            if not path:
                changes.append("warning: %s is no longer listed anywhere, so it is no longer a project" % d)
                continue
            root = other("")
            if d not in listed_folders("", root["text"]):
                root["text"] = add_list_link(root["text"] or "# Taski\n", "projects", "Projects", folder_href("", d),
                                             self.project_title(d, self.readme(d)[1]))
                changes.append("workspace root: listed %s, so it stays a project" % d)
        return text, {rel: (e["text"], e["rev"]) for rel, e in others.items() if e["text"] != e["was"]}, changes

    def diff_entry(self, path, new, old=None):
        """A dry run's preview of one file: {file, revision, diff}. `revision` is the file's current one (pass it to
        make the write fail if the file changes meanwhile), None for a new file; `diff` is a unified diff."""
        try:
            data, rev = self.workspace.read(path)
            current = data.decode("utf-8")
        except (FileNotFoundError, UnicodeDecodeError, ApiError):
            current, rev = "", None
        before = current if old is None else old
        diff = "".join(difflib.unified_diff(before.splitlines(True), new.splitlines(True),
                                            "a/" + path if rev else "/dev/null", "b/" + path))
        return {"file": path, "revision": rev, "diff": diff}

    def write_readmes(self, writes):
        for rel, (text, rev) in writes.items():
            self.workspace.write(rel, text.encode("utf-8"), if_match=rev, if_none_match=None if rev else "*")

    def tool_update_project(self, args):
        path = self.clean_path(args.get("path"))
        self.check_project(path)
        fields = args.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object with at least one of: %s" % ", ".join(self.PROJECT_INPUT))
        rel, text, rev = self.readme(path)
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != rev:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        model = self.load_project(path)[0] if path else project_model(frontmatter(text)[0], text)
        base = text or "# %s\n" % self.project_title(path, "")
        new, changes, others = self.apply_project_fields(base, fields, model, path)
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": path, "changes": changes, "also_writes": sorted(others),
                    "diffs": ([self.diff_entry(rel, new, text)] if new != text else [])
                    + [self.diff_entry(other, other_text) for other, (other_text, _) in sorted(others.items())]}
        if new != text:
            self.write_readmes({rel: (new, rev)})
        self.write_readmes(others)
        self._found = None
        return dict(self.tool_read_project({"path": path}), changes=changes)

    def tool_create_project(self, args):
        path = self.clean_path(args.get("path"))
        if not path:
            raise ApiError(HTTPStatus.BAD_REQUEST, "path must be the new project's folder, like homelab/backups")
        full, path = self.workspace.resolve(path)
        if "tasks" in path.split("/"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "a project folder cannot be inside a tasks/ folder")
        if path in self.found() or os.path.exists(os.path.join(full, "README.md")):
            raise ApiError(HTTPStatus.CONFLICT, "%s already exists; change it with update_project" % path)
        title = self.line_arg(args, "title")
        if not title:
            raise ApiError(HTTPStatus.BAD_REQUEST, "title must not be empty")
        fields = args.get("fields", {})
        if not isinstance(fields, dict) or "projects" in fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object of project fields; list sub-projects with "
                           "update_project once the project exists")
        text = "---\ncreated: %s\n---\n\n# %s\n\n## Tasks\n" % (datetime.date.today().isoformat(), title)
        if fields:
            text, changes, _ = self.apply_project_fields(text, fields, project_model({}), path)
        else:
            changes = []
        parent = max((p for p in self.found() if path.startswith(p + "/")), key=len, default="")
        parent_rel, parent_text, parent_rev = self.readme(parent)
        listing = add_list_link(parent_text or "# %s\n" % self.project_title(parent, ""), "projects",
                                "Projects", folder_href(parent, path), title)
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": path, "parent": parent, "content": text,
                    "changes": ["create %s/README.md" % path, "list it in %s" % parent_rel] + changes,
                    "diffs": [self.diff_entry(path + "/README.md", text), self.diff_entry(parent_rel, listing)]}
        self.workspace.make_dir(path + "/tasks")
        self.workspace.write(path + "/README.md", text.encode("utf-8"), if_none_match="*")
        self.write_readmes({parent_rel: (listing, parent_rev)})
        self._found = None
        return dict(self.tool_read_project({"path": path}), changes=changes)

    def tool_delete_project(self, args):
        path = self.clean_path(args.get("path"))
        if not path:
            raise ApiError(HTTPStatus.BAD_REQUEST, "the workspace root cannot be deleted")
        self.check_project(path)
        found = self.found()
        children = [n for n, p in found.items() if p == path or (n != path and n.startswith(path + "/"))]
        if children:
            raise ApiError(HTTPStatus.CONFLICT, "%s still has projects below it or inside its folder: %s. Delete or move "
                           "them first (update_project with projects)" % (path, ", ".join(children)))
        files = self.tree_files(path)
        graph = self.load_graph()[1]
        referenced = sorted({wpath(r["project"], r["slug"]) for t in graph.get(path, []) for kind in RELATIONS
                             for r in t[kind] if not r["declared_here"] and r["project"] != path})
        writes = {}
        for owner in [""] + [p for p in found if p != path]:
            rel, text, rev = self.readme(owner)
            new = unlist_projects(text, owner, {path})
            if new != text:
                writes[rel] = (new, rev)
        out = {"path": path, "files": files, "unlisted_from": sorted(writes), "referenced_by": referenced}
        if self.flag(args, "dry_run"):
            return dict(out, dry_run=True, diffs=[self.diff_entry(rel, new) for rel, (new, _) in sorted(writes.items())])
        out["trash"] = self.workspace.trash(path, trash_stamp())
        self.write_readmes(writes)
        self._found = None
        return dict(out, deleted=True)

    @staticmethod
    def flag(args, key):
        value = args.get(key, False)
        if not isinstance(value, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be true or false" % key)
        return value

    def tool_list_files(self, args):
        path = self.arg(args, "path", False) or ""
        recursive, want_hash = self.flag(args, "recursive"), self.flag(args, "hash")
        since = self.arg(args, "since", False)
        since_ns = parse_time(since, "since") if since else None
        # Both are read before the walk: an event numbered above event_seq, or a file updated at or after
        # next_since, may be missing from this listing; anything older is in it.
        seq = STREAMS.current()
        started = time.time_ns()
        entries, truncated = self.workspace.details(path, recursive, since_ns, want_hash)
        ws = self.workspace
        return {
            "path": ws.resolve(path)[1],
            "entries": entries,
            "truncated": truncated,
            "server_time": iso_time(started),
            "next_since": iso_time(started - SINCE_MARGIN_NS),
            "event_seq": seq,
            "instance": SERVER_INSTANCE,
            # The same folder gives the same id, so a client can tell it is looking at another workspace.
            "workspace": hashlib.sha256(ws.root.encode("utf-8")).hexdigest()[:16],
            "scope": list(ws.projects) if ws.projects is not None else None,
        }

    def tool_read_file(self, args):
        path = self.arg(args, "path")
        data, rev = self.workspace.read(path)
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(HTTPStatus.CONFLICT, "not a UTF-8 text file")
        return {"path": path, "revision": rev, "content": content}

    # -- events for plain writes of task files (the browser app, write_file) --

    def snapshot(self, path):
        """The text of an existing file before it is overwritten, or None (missing, unreadable, not text)."""
        try:
            return self.workspace.read(path)[0].decode("utf-8")
        except (OSError, ApiError, UnicodeDecodeError):
            return None

    def write_event(self, path, before, created, via):
        """After a plain write of a task file, send task.created or task.updated like create_task and
        update_task do, with `changed` listing what differs from `before`. Never raises: a write has
        already happened and must not fail because of an event."""
        try:
            self._found = None  # the write may have added or moved a project
            project, rest = self.task_project(self.workspace.resolve(path)[1])
            parts = rest.split("/")
            is_task = parts[-1].lower().endswith(".md") and (len(parts) == 1 or (len(parts) == 2 and parts[-1].lower() == "readme.md"))
            if project is None or not is_task:
                return
            model, _ = self.load_project(project)
            data, rev = self.workspace.read(path)
            text = data.decode("utf-8")
            payload = dict(self.task_out(self.task_summary(path, text, rev, model, project)), via=via)
            if created or before is None:
                emit_mcp_event("task.created", payload)
                return
            changed = self.changed_fields(before, text)
            if changed:
                emit_mcp_event("task.updated", dict(payload, changed=changed))
        except Exception as e:
            print("MCP event for %s not sent: %r" % (path, e), file=sys.stderr)

    @staticmethod
    def changed_fields(before, after):
        """Names of what differs between two versions of a task file, using update_task's field names."""
        old_fields, old_body = frontmatter(before)
        new_fields, new_body = frontmatter(after)
        keys = {name: name for name in TASK_FIELDS}
        keys.update({name: key for name, key in RELATIONS.items()})
        changed = [name for name, key in keys.items() if old_fields.get(key, "") != new_fields.get(key, "")]
        known = set(keys.values())
        if any(old_fields.get(k) != new_fields.get(k) for k in (set(old_fields) | set(new_fields)) - known):
            changed.append("frontmatter")
        if title_of(old_body, "") != title_of(new_body, ""):
            changed.append("title")
        if old_body != new_body:
            changed.append("content")
        return sorted(changed)

    def tool_write_file(self, args):
        path = self.arg(args, "path")
        data = self.arg(args, "content").encode("utf-8")
        rev = self.arg(args, "revision", False)
        # with a revision: replace only that version; without: create only
        before = self.snapshot(path)
        created, new_rev = self.workspace.write(path, data, if_match=rev, if_none_match=None if rev else "*")
        self.write_event(path, before, created, "write_file")
        return {"path": path, "created": created, "revision": new_rev}

    def tool_make_folder(self, args):
        self.workspace.make_dir(self.arg(args, "path"))
        return "ok"

    def tool_move_file(self, args):
        self.workspace.move(self.arg(args, "path"), self.arg(args, "to"))
        return "ok"

    def tool_delete_file(self, args):
        path = self.arg(args, "path")
        _, current = self.workspace.read(path)
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != current:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        return {"path": path, "trash": self.workspace.trash(path, trash_stamp())}


def serve_stdio(mcp, stdin=None, stdout=None):
    """Newline-delimited JSON-RPC on stdin/stdout; everything else goes to stderr."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            reply = mcp.handle(json.loads(line))
        except ValueError:
            reply = McpServer.error(None, -32700, "parse error")
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


def make_server(root, host="127.0.0.1", port=8000, quiet=False, projects=None, allow_hosts=(), layers=None):
    handler = type("BoundHandler", (Handler,), {
        "workspace": Workspace(root, projects),
        "mcp_workspace": Workspace(root, projects),
        "mcp_hosts": tuple(allow_hosts),
        "mcp_layers": layers,
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.quiet = quiet
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve Taski with read/write access to a local Markdown workspace.")
    parser.add_argument("--root", default=os.path.join(APP_DIR, "taski-demo"),
                        help="workspace folder, or any project's folder (default: ./taski-demo)")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--project", action="append", metavar="NAME",
                        help="limit MCP and the web app to this project folder, a path such as workshop/cnc (repeatable; default: all)")
    parser.add_argument("--allow-host", action="append", metavar="HOST", default=[],
                        help="also accept this Host name on /mcp, e.g. a LAN IP or DNS name (repeatable)")
    parser.add_argument("--allow-private-webhooks", action="store_true",
                        help="let MCP event webhooks use http and private or loopback addresses (default: public https only)")
    parser.add_argument("--tools", default="", metavar="LAYERS",
                        help="MCP tool layers to offer, comma-separated: %s (default: all)" % ", ".join(TOOL_LAYERS))
    parser.add_argument("--mcp", action="store_true",
                        help="speak MCP on stdin/stdout instead of serving HTTP")
    args = parser.parse_args(argv)

    global WEBHOOK_ALLOW_PRIVATE
    WEBHOOK_ALLOW_PRIVATE = args.allow_private_webhooks
    root = os.path.expanduser(args.root)
    if not os.path.isdir(root):
        sys.exit("Workspace folder not found: %s" % root)
    try:
        layers = tool_layers(args.tools)
    except ValueError as e:
        sys.exit(str(e))
    known = Workspace(root).project_parents() if args.project else {}
    for name in args.project or []:
        if name.replace("\\", "/").strip("/") not in known:
            sys.exit("Project folder not found in %s: %s" % (root, name))

    if args.mcp:
        print("Taski MCP (stdio): %s" % os.path.realpath(root), file=sys.stderr)
        try:
            serve_stdio(McpServer(Workspace(root, args.project), layers))
        except KeyboardInterrupt:
            pass
        return

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("Warning: binding to %s exposes your files to the network." % args.host, file=sys.stderr)

    server = make_server(root, args.host, args.port, projects=args.project, allow_hosts=args.allow_host, layers=layers)
    print("Taski workspace: %s" % os.path.realpath(root))
    print("Open http://%s:%d/taski.html" % (args.host, args.port))
    print("MCP:  http://%s:%d/mcp%s" % (args.host, args.port, "  (projects: %s)" % ", ".join(args.project) if args.project else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
