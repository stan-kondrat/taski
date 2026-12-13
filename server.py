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
folders; root files stay readable. Tools, in layers (`--tools` or `/mcp?tools=` picks some):
    records  list_projects, get_project, list_tasks, create_task, update_task
    insight  whats_next, review_project, goal_review (the motivation engine, read-only)
    actions  set_goal, plan_milestone, split_task (each takes dry_run)
    files    list_files, read_file, write_file, make_folder, move_file, delete_file

MCP Events (protocol 2026-07-28): events/list, events/subscribe, events/unsubscribe.
Events: task.created, task.updated. They are sent when create_task or update_task changes a task, and also
when a task file is saved through write_file or the browser app (then `via` says which, and `changed` lists
what differs). Edits made directly on disk are not seen. Two ways to receive them:
- Webhooks: a subscription is verified with a url_verification challenge, then each event
  is POSTed to its webhook signed with Standard Webhooks headers (webhook-id,
  webhook-timestamp, webhook-signature), retried with backoff. Webhook URLs must be public
  https unless the server is started with `--allow-private-webhooks`.
- Server-sent events: GET /mcp (or /mcp/PROJECT) with `Accept: text/event-stream` and
  optional filters in the query (event, project, status, priority, tag) streams each event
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


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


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
        """The allowed projects below `project` (listed in its README or naming it in `parent`), at any depth, nearest first."""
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

        Projects are the top-level folders, the folders the root README links under `## Projects`, and, at any
        depth and in any folder, the ones a project README lists under `## Sub-projects` (or `## Projects`).
        The parent is the README's `parent:`, else the project that lists it. The Python twin of loadWorkspace."""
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

        for href in section_links(self.readme_text(""), "Projects"):
            add(linked_folder("", href) or "")
        try:
            names = sorted(os.listdir(self.root))
        except OSError:
            names = []
        for name in names:
            if not name.startswith("."):
                add(name)
        for name in self.projects or ():
            add(name)
        while queue:
            path = queue.pop(0)
            for heading in SUB_PROJECT_HEADINGS:
                for href in sub_project_links(texts[path], heading):
                    target = linked_folder(path, href)
                    if target and target != path and "tasks" not in target.split("/"):
                        add(target, path)
        parents = {}
        for path in fields:
            parent = (fields[path].get("parent") or "").strip().strip("/")
            if parent:
                parents[path] = parent
        for path in fields:
            if path in parents:
                continue
            for lister in sorted(listers[path]):
                up, seen = lister, {path}
                while up and up not in seen:  # a lister below this project would make a cycle
                    seen.add(up)
                    up = parents.get(up, "")
                if up != path:
                    parents[path] = lister
                    break
        return {path: parents.get(path, "") for path in sorted(fields) if self.allows(path)}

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
    "Taski workspace of Markdown files: projects (a project may be a sub-project of another) with "
    "tasks, milestones (when) and epics (what). Start with "
    "list_projects, then get_project (statuses, labels, priorities, milestones and epics with progress, "
    "sub-projects) and "
    "list_tasks. Use create_task and update_task for tasks: they check values against the "
    "project's own statuses, priorities, milestones and epics (and its parent projects') and change only the lines they must. Use "
    "read_file and write_file for everything else, after reading AGENTS.md at the workspace "
    "root (and in the project) for the file format. read_file returns a revision; pass it to "
    "write_file or delete_file so a change made meanwhile is never overwritten. Omit "
    "revision in write_file to create a new file.")

TASK_FIELDS = ("status", "priority", "effort", "due", "started", "finished", "milestone", "epic", "tags")
DATE_FIELDS = ("due", "started", "finished")
# Effort sizes of a project that lists none, like story points: name=points, smallest first.
DEFAULT_EFFORTS = "S=1, M=3, L=5"
# Relations between tasks, like Linear's: tool argument -> frontmatter key. Either task may record one.
RELATIONS = {"blocked_by": "blocked-by", "blocks": "blocks", "related": "related"}
RELATION_INVERSE = {"blocked_by": "blocks", "blocks": "blocked_by", "related": "related"}
# Highest first: a project may list its own in `priorities:`. No priority (empty) is always allowed and ranks last.
DEFAULT_PRIORITIES = ("high", "normal", "low")
DEFAULT_STATUSES = ("todo", "doing", "blocked", "done", "cancelled")
FIELD_RE = re.compile(r"^([A-Za-z][\w-]*):\s?(.*)$")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
CHECK_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]")


# ---- Markdown helpers: Python twins of the frontmatter functions in taski_src/markdown.js ----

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
    lines = split_lines(text)
    items = [CHECK_RE.match(lines[i]) for i in prose_indexes(lines)]
    items = [m for m in items if m]
    return {"done": sum(1 for m in items if m.group(1) != " "), "total": len(items)}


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


SUB_PROJECT_HEADINGS = ("Sub-projects", "Projects")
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


def linked_folder(from_dir, href):
    """The workspace path of the folder a link names, relative to the folder `from_dir` or, starting with `/`,
    to the workspace root. A link to a Markdown file names its folder. None for URLs and paths outside the root."""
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
    if parts and parts[-1].lower().endswith(".md"):
        parts.pop()
    return "/".join(parts) or None


def milestone_rewards(text):
    """Rewards of milestones from the README's `## Milestones` list: `- MVP: waitlist open`."""
    out = {}
    for item in section_items(text, "Milestones"):
        m = re.match(r"^(?:\*\*(.+?)\*\*|([^:]+?))\s*(?::|\u2014|\u2013)\s*(.+)$", item)
        if m:
            name = (m.group(1) or m.group(2)).strip()
            if name and name not in out:
                out[name] = m.group(3).strip()
    return out


def efforts_from(value):
    """Effort sizes with points, in order: `S=1, M=3, L=5`, or bare numbers `1, 2, 3, 5, 8`."""
    out = []
    for i, item in enumerate(split_list(value or DEFAULT_EFFORTS)):
        m = re.match(r"^(.+?)\s*=\s*(\d+(?:\.\d+)?)$", item)
        name = m.group(1) if m else item
        points = float(m.group(2)) if m else float(item) if re.match(r"^\d+(\.\d+)?$", item) else i + 1
        if not any(e["name"] == name for e in out):
            out.append({"name": name, "points": int(points) if points == int(points) else points})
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


def project_model(fields):
    """Statuses, labels, milestones, epics, priorities and parent a project README declares (defaults when it declares none)."""
    statuses = split_list(fields.get("statuses")) or list(DEFAULT_STATUSES)

    def pick(key, fallback):
        given = [s for s in split_list(fields.get(key)) if s in statuses]
        return given or [s for s in statuses if s in fallback]

    closed = pick("closed-statuses", ("done", "cancelled"))
    if not closed and len(statuses) > 1:
        closed = [statuses[-1]]
    active = [s for s in pick("active-statuses", ("doing",)) if s not in closed]
    initial = next((s for s in statuses if s not in active and s not in closed), statuses[0])
    milestones, seen = [], set()
    for item in split_list(fields.get("milestones")):
        m = re.match(r"^(.*?)\s*\((\d{4}-\d{2}-\d{2})\)$", item)
        name = m.group(1) if m else item
        if name and name not in seen:
            seen.add(name)
            milestones.append({"name": name, "due": m.group(2) if m else ""})
    epics = [{"name": name} for name in dict.fromkeys(split_list(fields.get("epics")))]
    priorities = list(dict.fromkeys(split_list(fields.get("priorities")))) or list(DEFAULT_PRIORITIES)
    return {"statuses": statuses, "active": active, "closed": closed, "initial": initial,
            "labels": split_list(fields.get("labels")), "milestones": milestones, "epics": epics,
            "priorities": priorities, "parent": (fields.get("parent") or "").strip().strip("/"),
            "efforts": efforts_from(fields.get("efforts"))}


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
CHECK_IN_DAYS = 30     # days without a goal log entry before a project with a goal is due for a check-in
CHECK_IN_QUIET_DAYS = 7  # days after a check-in during which no new check-in is due, whatever the reasons
MAX_SLIPS = 2          # times a milestone date may move before it counts as slipping
GAMMA = 0.02           # how much each day of delay weakens motivation
NO_MILESTONE_DAYS = 60  # D when there is no next milestone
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


def goal_log(text):
    """The README's `## Goal log`, oldest first: `- 2026-12-05 confidence: 3 → 2 — why` or `- 2026-12-05 check-in — note`."""
    out = []
    for item in section_items(text, "Goal log"):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(.+)$", item)
        if not m or not valid_date(m.group(1)):
            continue
        rest = m.group(2)
        head, _, note = rest.partition(" — ")
        colon = head.find(":")
        change = re.match(r"^(.*?)\s*(?:→|->)\s*(.*)$", head[colon + 1:].strip()) if colon >= 0 else None
        field = (head[:colon] if change else head).strip()
        if field:
            out.append({"date": m.group(1), "field": field, "from": change.group(1).strip() if change else "",
                        "to": change.group(2).strip() if change else "", "note": note.strip()})
    return out


def goal_log_line(date, field, old="", new="", note=""):
    """One goal log line (empty values are written as `none`)."""
    def clean(s):
        return re.sub(r"\s+", " ", s or "").replace(" — ", " - ").strip()
    change = "" if field == "check-in" else ": %s → %s" % (clean(old) or "none", clean(new) or "none")
    return "- %s %s%s%s" % (date, clean(field), change, " — %s" % clean(note) if clean(note) else "")


def engine_project(name, model, readme_text, tasks):
    """The project as the engine reads it. `tasks` are task summaries (see McpServer.task_summary) with relations linked."""
    fields, _ = frontmatter(readme_text)
    rewards = milestone_rewards(readme_text)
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
        "value": scale(fields.get("value")) or 0,
        "confidence": scale(fields.get("confidence")) or 0,
        "reward": (fields.get("reward") or "").strip(),
        "goal_log": goal_log(readme_text),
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
    return t["kind"] != "closed" and not t["blocked"] and not (t["kind"] == "open" and WAITING_RE.search(t["status"]))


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
        candidates = sorted((t for t in tasks if t["kind"] == "open"),
                            key=lambda t: (-rank_or_none(p, t), -points_of(p, t), t["title"].casefold()))
        cut_tasks, cut = [], 0
        for t in candidates:
            if cut >= cut_points:
                break
            cut_tasks.append(t["path"])
            cut += points_of(p, t)
        enough = cut >= cut_points
        fix = {"move_to": projected, "cut_points": cut_points if enough else 0, "cut_tasks": cut_tasks if enough else []}
    slips = sum(1 for e in p["goal_log"] if e["field"] == "%s due" % m["name"] and e["from"] and e["to"] and e["to"] > e["from"])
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
        "slips": slips,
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
    last_check_in = max([e["date"] for e in p["goal_log"] if e["date"] <= today] or [""])
    s = {
        "project": p["path"], "health": "steady", "health_reason": "",
        "open": len(open_tasks),
        "ready": sum(1 for t in open_tasks if is_ready(t)),
        "active": sum(1 for t in open_tasks if t["kind"] == "active"),
        "blocked": sum(1 for t in open_tasks if not is_ready(t) and t["kind"] != "active"),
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
        "stuck": [t for t in open_tasks if t["kind"] == "active" and t["started"] and ago(t["started"]) > STUCK_DAYS],
        "milestones": milestones,
        "next_milestone": next((f for f in milestones if f["state"] not in ("done", "empty")), None),
        "value": p["value"], "confidence": p["confidence"], "reward": p["reward"],
        "last_check_in": last_check_in,
        "days_since_check_in": ago(last_check_in) if last_check_in else None,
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
            "evidence": round2(evidence), "value": value, "delay": delay, "gamma": gamma, "focus": focus, "lever": lever}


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
            ("Value is %d of 5, and %d tasks are still open." % (value, s["open"])) if value
            else "No value is set, and %d tasks are still open." % s["open"],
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
    slipping = next((f for f in s["milestones"] if f["state"] != "done" and f["slips"] >= MAX_SLIPS), None)
    if slipping:
        add("date-slipping", 2, True, "%s's date moved %d times" % (slipping["name"], slipping["slips"]),
            "It is due %s now; each move pushed it later." % (slipping["due"] or "with no date"),
            "Cut scope to fit the date instead of moving it again.")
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
            "%s no task was finished%s." % ("Value is %d of 5, but" % value if value else "Still",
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
            "Value is %d of 5, but what finishing gives you is not said." % value,
            "Write one line in Settings › Goal › Reward: what you get when this is done.")
    if s["confidence"] and s["confidence"] <= 2:
        add("low-confidence", 1, True, "Low confidence you can reach the goal", "Confidence is %d of 5." % s["confidence"],
            "Next, pick the task that would most reduce the doubt: a test, a question, a prototype.")
    if (value or s["confidence"]) and (s["days_since_check_in"] is None or s["days_since_check_in"] >= CHECK_IN_DAYS):
        add("goal-check-in", 1, True,
            "Goal not checked for %d days" % s["days_since_check_in"] if s["last_check_in"] else "Goal never checked",
            "The last goal log entry is from %s." % s["last_check_in"] if s["last_check_in"] else "The goal log is empty.",
            "Check in: is the confidence still %s of 5, and is the reward still worth it?" % (s["confidence"] or "unset"))
    out.sort(key=lambda i: -i["severity"])  # stable, like Array.prototype.sort
    return out[:limit]


def smallest_win(p, ready, s):
    """A ready task of the smallest size, in the next milestone if possible."""
    nxt = s["next_milestone"]["name"] if s["next_milestone"] else None
    ranked = sorted(ready, key=lambda t: (points_of(p, t), 0 if nxt is not None and t["milestone"] == nxt else 1, rank_or_none(p, t)))
    return ranked[0] if ranked else None


def goal_review(p, s, today):
    """The goal side of a project, for a check-in: whether one is due, why (the goal rules that fire), and the log.
    A check-in (any goal log entry) answers the reasons for CHECK_IN_QUIET_DAYS days: none is due meanwhile."""
    reasons = [i["id"] for i in project_insights(p, s, today, limit=100) if i["goal"]]
    quiet = s["days_since_check_in"] is not None and s["days_since_check_in"] < CHECK_IN_QUIET_DAYS
    return {"check_in_due": bool(reasons) and not quiet, "reasons": reasons, "log": list(reversed(p["goal_log"]))[:10]}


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
        if t["kind"] == "active":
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
                        "next": rank_tasks(p, s, today), "goal": goal_review(p, s, today)})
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


def task_brief(p, t):
    """The same short form of a task in every engine result."""
    return {"path": t["path"], "title": t["title"], "status": t["status"], "priority": t["priority"], "effort": t["effort"],
            "points": points_of(p, t), "due": t["due"], "milestone": t["milestone"], "started": t["started"]}


def suggestion_out(r, p):
    return dict(task_brief(p, r["task"]), project=r["project"], score=r["score"], reasons=r["reasons"])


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
_PROJECT = {"type": "string", "description": "Project path, as listed by list_projects (a sub-project may be nested: `workshop/cnc`)"}
_REVISION = {"type": "string", "description": "The revision returned by read_file or an earlier write"}
_TODAY = {"type": "string", "description": "Optional YYYY-MM-DD to compute as of (default: today)"}
_DRY_RUN = {"type": "boolean", "description": "true: check the change and return it without writing anything"}
_TASK_PROPS = {
    "status": {"type": "string", "description": "One of the project's statuses (see get_project)"},
    "priority": {"type": "string", "description": "One of the project's priorities, highest first (see get_project); empty clears it"},
    "due": {"type": "string", "description": "Date as YYYY-MM-DD"},
    "effort": {"type": "string", "description": "One of the project's effort sizes, like story points (see get_project); empty clears it"},
    "started": {"type": "string", "description": "Date as YYYY-MM-DD the work started. Set automatically the first time the status becomes active"},
    "finished": {"type": "string", "description": "Date as YYYY-MM-DD the task was finished. Set automatically when the status becomes closed, cleared when it is reopened"},
    "milestone": {"type": "string", "description": "One of the project's milestones (when the task is delivered), or of its parent projects' (see get_project)"},
    "epic": {"type": "string", "description": "One of the project's epics (the theme or feature the task belongs to), or of its parent projects' (see get_project)"},
    "tags": {"type": "array", "items": {"type": "string"}, "description": "The task's labels"},
    "blocked_by": {"type": "array", "items": {"type": "string"},
                   "description": "Tasks that must finish before this one: each a task's file or folder name in this project, "
                                  "or project/name with the project's path (`workshop/cnc/spindle`). Replaces the names written on this task (the entries marked declared_here "
                                  "in list_tasks); relations written on other tasks stay."},
    "blocks": {"type": "array", "items": {"type": "string"},
               "description": "Tasks that wait for this one. Same names as blocked_by."},
    "related": {"type": "array", "items": {"type": "string"}, "description": "Related tasks. Same names as blocked_by."},
}
_TASK_OUT = {
    "path": {"type": "string"}, "title": {"type": "string"}, "status": {"type": "string"},
    "kind": {"type": "string", "enum": ["open", "active", "closed"]}, "priority": {"type": "string"},
    "due": {"type": "string"}, "milestone": {"type": "string"}, "epic": {"type": "string"},
    "created": {"type": "string"}, "started": {"type": "string"}, "finished": {"type": "string"},
    "effort": {"type": "string"}, "points": {"type": "number", "description": "Points of the task's effort size, 0 when it has none"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "progress": {"type": "object"}, "revision": {"type": "string"}, "slug": {"type": "string"},
    "sha256": {"type": "string", "description": "SHA-256 of the task file's content"},
    "blocked": {"type": "boolean", "description": "Has a blocker that is not in a closed status"},
    "blocked_by": {"type": "array", "items": {"type": "object"}},
    "blocks": {"type": "array", "items": {"type": "object"}},
    "related": {"type": "array", "items": {"type": "object"}},
    "missing_relations": {"type": "array", "items": {"type": "string"}},
}
MCP_TOOLS = [
    _tool("list_projects", "List projects",
          "List the projects you can use, each named by its folder path, with its `parent` project when it is a "
          "sub-project (null for a top-level project). Call this first.", {}, [], read_only=True, idempotent=True,
          output={"projects": {"type": "array", "items": {"type": "object"}}}),
    _tool("get_project", "Get project overview",
          "A project's workflow and plan: its statuses (in board order, with which are active and "
          "closed), the status new tasks start in, labels, priorities (highest first; a task may also "
          "have none), milestones with due date and progress (tasks done of total), epics with progress, "
          "and its parent project and sub-projects. A milestone or epic of a parent project is listed with "
          "`inherited_from` and may be used by this project's tasks; a project's own progress also counts "
          "the sub-projects' tasks that use its names (`from_sub_projects`). Read this before creating or updating tasks.",
          {"project": _PROJECT}, ["project"], read_only=True, idempotent=True,
          output={"project": {"type": "string"}, "title": {"type": "string"}, "statuses": {"type": "array"},
                  "priorities": {"type": "array", "items": {"type": "string"}},
                  "milestones": {"type": "array"}, "epics": {"type": "array"},
                  "parent": {"type": ["string", "null"]}, "sub_projects": {"type": "array"},
                  "task_count": {"type": "integer"}}),
    _tool("list_tasks", "List tasks",
          "List a project's tasks with their status, priority, due date, milestone, epic, tags and checklist "
          "progress, without reading each file. Each task lists its blocked_by, blocks and related tasks "
          "(from both tasks' files) and `blocked`: true while a blocker is not finished. All filters are "
          "optional and combine with AND; open_only=true with blocked=false gives the tasks ready to start. "
          "Use read_file for a task's full text.",
          {"project": _PROJECT,
           "status": {"type": "string", "description": "Only tasks in this status"},
           "milestone": {"type": "string", "description": "Only tasks in this milestone; empty string for tasks in none"},
           "epic": {"type": "string", "description": "Only tasks in this epic; empty string for tasks in none"},
           "tag": {"type": "string", "description": "Only tasks with this tag"},
           "include_sub_projects": {"type": "boolean", "description": "Also list tasks of sub-projects of this project. With "
                                    "milestone or epic, only those whose name is this project's own (they count in its progress)"},
           "open_only": {"type": "boolean", "description": "Leave out tasks in a closed status (done, cancelled)"},
           "blocked": {"type": "boolean", "description": "true: only tasks with an unfinished blocker; false: only tasks without one"}},
          ["project"], read_only=True, idempotent=True,
          output={"project": {"type": "string"}, "count": {"type": "integer"},
                  "tasks": {"type": "array", "items": {"type": "object", "properties": _TASK_OUT}}}),
    _tool("create_task", "Create a task",
          "Create a task file in a project and link it under `## Tasks` in the project README. The "
          "task starts in the project's initial status unless you pass one. Relations (blocked_by, "
          "blocks, related) name existing tasks. Add the task body afterwards with write_file if needed.",
          dict({"project": _PROJECT, "title": {"type": "string", "description": "The task's title (its # heading)"},
                "single_file": {"type": "boolean", "description": "true (default): tasks/<name>.md; false: tasks/<name>/README.md so the task can hold files"}},
               **_TASK_PROPS), ["project", "title"],
          output=_TASK_OUT),
    _tool("update_task", "Update task fields",
          "Change a task's status, priority, due date, milestone, epic, tags or relations (blocked_by, "
          "blocks, related). Changes only those frontmatter lines and keeps the rest of the file. "
          "Values are checked against the project (see get_project); relations must name existing "
          "tasks and may not make a task block itself, directly or through other tasks. Pass null "
          "(or an empty list/string) to clear a field; status cannot be cleared. A relation shows on "
          "both tasks whichever one it is written on, and the list you pass replaces only what is "
          "written on this task. For checklists or text use write_file.",
          {"path": dict(_PATH, description="The task file, e.g. my-project/tasks/fix-bug.md"),
           "fields": {"type": "object", "properties": _TASK_PROPS, "additionalProperties": False,
                      "description": "Only the fields to change"},
           "revision": dict(_REVISION, description="Optional: revision from read_file/list_tasks; the update is refused if the file changed since"),
           "dry_run": _DRY_RUN},
          ["path", "fields"], idempotent=True, output=_TASK_OUT),
    # -- insight: the motivation engine, read-only. Facts from code: agents explain and act on them, never redo them. --
    _tool("whats_next", "What to work on next",
          "The best tasks to work on next across all projects, ranked by the motivation engine (goal first: priority, "
          "milestones, due dates, blockers; value as a multiplier), each with its score and up to 3 reasons, plus each "
          "project's momentum in one line and totals for the last 7 days. The same ranking the Taski app shows. Present "
          "and explain it; do not re-rank.",
          {"today": _TODAY, "limit": {"type": "integer", "description": "How many tasks (default 5)"},
           "per_project": {"type": "integer", "description": "At most this many from one project (default 2)"}},
          [], read_only=True, idempotent=True,
          output={"today": {"type": "string"}, "totals": {"type": "object"},
                  "next": {"type": "array", "items": {"type": "object"}}, "projects": {"type": "array", "items": {"type": "object"}}}),
    _tool("review_project", "Review a project's progress",
          "Where one project stands today, computed by the motivation engine: momentum (moving, steady, slowing, stagnating, "
          "overdue-milestone, abandoned, finished, inactive) and why, counts, traction (points this 14 days against the 14 "
          "before), pace, points per week, every milestone's forecast (points left, projected date, pace needed, fit, state, "
          "and when late or overdue a fix: the date the pace makes, or the points and tasks to move out), every insight "
          "(most severe first, each with one suggestion and the tasks it names), large tasks with no steps, stuck tasks, "
          "and the ready tasks ranked best first with reasons. To change the order, change a task's inputs (priority, "
          "milestone, effort, blockers) or split it; the ranking follows.",
          {"project": _PROJECT, "today": _TODAY, "limit": {"type": "integer", "description": "How many ranked tasks (default 10)"}},
          ["project"], read_only=True, idempotent=True,
          output={"project": {"type": "string"}, "today": {"type": "string"}, "health": {"type": "string"},
                  "milestones": {"type": "array"}, "insights": {"type": "array"}, "next": {"type": "array"}}),
    _tool("goal_review", "Review progress against the goal",
          "How a project stands against its goal, for one project or all: value, confidence and reward; motivation after "
          "Temporal Motivation Theory, M = (E × V) / (1 + Γ × D), with each factor and the weakest one (the lever: "
          "expectancy, value, delay or focus) and what pulling it means; traction, the streak of weeks with work done, this "
          "week's wins, the next milestone and its forecast, milestones reached in the last 7 days, whether a goal "
          "check-in is due and why (the goal rules that fire; after a check-in none is due for 7 days), and the goal log "
          "(newest first).",
          {"project": dict(_PROJECT, description="Project path; leave out for every active project"), "today": _TODAY},
          [], read_only=True, idempotent=True,
          output={"today": {"type": "string"}, "projects": {"type": "array", "items": {"type": "object"}}}),
    # -- actions: changes an agent makes after a review; each takes dry_run to show the change without making it --
    _tool("set_goal", "Set or check in on a project's goal",
          "Change a project's value (1-5), confidence (1-5) or reward (one line), and record each change in the README's "
          "`## Goal log` with today's date and the note. Values given unchanged are logged as confirmed. With only a note, "
          "records a check-in. Every change or check-in resets the check-in clock in goal_review.",
          {"project": _PROJECT,
           "value": {"type": ["integer", "null"], "description": "How much the result matters, 1 to 5; null clears it"},
           "confidence": {"type": ["integer", "null"], "description": "How sure you are to reach it, 1 to 5; null clears it"},
           "reward": {"type": ["string", "null"], "description": "What finishing gives, one line; empty or null clears it"},
           "note": {"type": "string", "description": "Why, in one line (the user's words where you have them)"},
           "dry_run": _DRY_RUN},
          ["project"], idempotent=False, output={"project": {"type": "string"}, "changes": {"type": "array"}}),
    _tool("plan_milestone", "Re-plan a milestone",
          "Move a milestone's due date and/or move tasks out of it (to another milestone or none), so the plan fits the "
          "pace. A date change is recorded in the goal log (it counts as a slip when later). review_project's fix gives "
          "the date the pace makes and the tasks to move out.",
          {"project": _PROJECT, "milestone": {"type": "string", "description": "One of the project's own milestones"},
           "due": {"type": "string", "description": "New due date YYYY-MM-DD; empty string removes the date"},
           "move_tasks": {"type": "array", "items": {"type": "string"}, "description": "Tasks to move out: path or slug"},
           "to_milestone": {"type": "string", "description": "Where the moved tasks go: another milestone, or empty for none (default)"},
           "note": {"type": "string", "description": "Why, in one line"},
           "dry_run": _DRY_RUN},
          ["project", "milestone"], idempotent=False, output={"project": {"type": "string"}, "changes": {"type": "array"}}),
    _tool("split_task", "Split a task into steps",
          "Add unticked checklist items to a task (after its last checklist item, or at the end), so a large task gets "
          "next steps it can start from. Each step one line, small enough to finish in a day. For separate tasks use "
          "create_task.",
          {"path": dict(_PATH, description="The task file, e.g. my-project/tasks/big-thing.md"),
           "steps": {"type": "array", "items": {"type": "string"}, "description": "The steps, in order (1 to 12)"},
           "revision": dict(_REVISION, description="Optional: the update is refused if the file changed since"),
           "dry_run": _DRY_RUN},
          ["path", "steps"], idempotent=False, output={"path": {"type": "string"}, "changes": {"type": "array"}}),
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
          "Delete a Markdown or text file. Pass its revision to be safe. Links to it are not removed.",
          {"path": _PATH, "revision": _REVISION}, ["path"], destructive=True, idempotent=True),
]

# Tools come in layers; a client may ask for only some (`--tools` or `/mcp?tools=insight,actions`), so each agent
# sees the tools its job needs: a coach only insight, a health checker insight, records and actions.
TOOL_LAYERS = {
    "records": ("list_projects", "get_project", "list_tasks", "create_task", "update_task"),
    "insight": ("whats_next", "review_project", "goal_review"),
    "actions": ("set_goal", "plan_milestone", "split_task"),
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
            index["%s/%s" % (task["_project"], task["slug"])] = task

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
                    target = index.get(name if "/" in name else "%s/%s" % (task["_project"], name))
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
                "project": {"type": "string", "description": "Only tasks of this project (its path, as list_projects gives it)."},
                "status": {"type": "string", "description": "Only tasks with this status."},
                "priority": {"type": "string", "description": "Only tasks with this priority, one of the project's priorities."},
                "tag": {"type": "string", "description": "Only tasks that have this tag."},
            },
            "additionalProperties": False,
        },
    }
    for name, description in (
        ("task.created", "A task was created through create_task. The payload is the new task."),
        ("task.updated", "A task was changed through update_task. The payload is the task after the change, "
                         "plus `changed`: the field names that were set."),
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
    return all(payload.get(k) == v if k != "tag" else v in (payload.get("tags") or [])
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
            hint = ""
            if e.status == HTTPStatus.PRECONDITION_FAILED:
                hint = " Read the file again to get its current revision, redo your change on that, and retry."
            return self.text(e.message + hint, error=True)
        except FileNotFoundError:
            return self.text("not found: check the path with list_files or list_projects", error=True)
        except (NotADirectoryError, IsADirectoryError) as e:
            return self.text(str(e), error=True)
        except PermissionError as e:
            return self.text(str(e), error=True)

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

        With `inherit`, the model also lists the milestones and epics of its ancestor projects (README `parent`) that
        it does not declare itself, as `inherited_milestones` and `inherited_epics` (each with `from`, the declaring project).
        """
        found = self.found()
        if project not in found:
            raise ApiError(HTTPStatus.NOT_FOUND, "no such project: %s. Use a project path from list_projects: %s"
                           % (project, ", ".join(found) or "none"))
        try:
            data, _ = self.workspace.read(project + "/README.md")
            text = data.decode("utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            text = ""
        fields, _ = frontmatter(text)
        model = project_model(fields)
        model["parent"] = found[project]
        model["inherited_milestones"], model["inherited_epics"] = [], []
        if inherit:
            have = {"milestones": {m["name"] for m in model["milestones"]}, "epics": {e["name"] for e in model["epics"]}}
            seen, name = {project}, model["parent"]
            while name and name not in seen:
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
        """{project path: parent} of every allowed project, read once per tool call."""
        if getattr(self, "_found", None) is None:
            self._found = self.workspace.project_parents()
        return self._found

    def task_project(self, rel):
        """(project, rest) for a path in a project's tasks/ folder: the longest project path that matches."""
        best = max((p for p in self.found() if rel.startswith(p + "/tasks/")), key=len, default=None)
        return (best, rel[len(best) + len("/tasks/"):]) if best else (None, "")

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

    @staticmethod
    def is_below(models, name, ancestor):
        """True when `ancestor` is among the parents of project `name`."""
        seen, q = {name}, models[name]["parent"] if name in models else ""
        while q and q not in seen:
            if q == ancestor:
                return True
            seen.add(q)
            q = models[q]["parent"] if q in models else ""
        return False

    def task_paths(self, project):
        """Every task file of a project: tasks/NAME.md and tasks/NAME/README.md."""
        try:
            entries = self.workspace.list(project + "/tasks")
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
        """The task as the tools report it. Keys starting with _ are internal (see public())."""
        fields, body = frontmatter(text)
        name = path.rsplit("/", 1)[-1]
        slug = path.rsplit("/", 2)[-2] if name.lower() == "readme.md" else name[:-3]
        status = fields.get("status") or model["initial"]  # like the app: a task without one is in the first status
        return {
            "_project": project,
            "_own": {kind: split_list(fields.get(key)) for kind, key in RELATIONS.items()},
            "path": path,
            "slug": slug,
            "title": title_of(body, slug),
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
            "tags": split_list(fields.get("tags")),
            "progress": checklist_progress(text),
            "revision": rev,
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "blocked": False,
            "blocked_by": [],
            "blocks": [],
            "related": [],
            "missing_relations": [],
        }

    @staticmethod
    def public(task):
        return {k: v for k, v in task.items() if not k.startswith("_")}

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
                models[name], _ = self.load_project(name)
            except ApiError:
                continue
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
        index = {"%s/%s" % (p, t["slug"]): t for p, tasks in graph.items() for t in tasks}
        by_path = {t["path"]: t for t in index.values()}
        stored = []
        for raw in names:
            raw = raw.strip()
            target = by_path.get(raw)
            if target is None:
                target = index.get(raw if "/" in raw else "%s/%s" % (project, raw))
            if target is None:
                others = sorted(t["slug"] for t in graph.get(project, []) if t is not task)
                raise ApiError(HTTPStatus.BAD_REQUEST, "no task %r in project %s. Use a task's slug (its file or folder name) "
                               "or project/slug. Tasks here: %s" % (raw, project, ", ".join(others[:50]) or "none"))
            if target is task:
                raise ApiError(HTTPStatus.BAD_REQUEST, "a task cannot be related to itself")
            name = target["slug"] if target["_project"] == project else "%s/%s" % (target["_project"], target["slug"])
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
        index = {"%s/%s" % (p, t["slug"]): t for p, tasks in graph.items() for t in tasks}

        def resolved(kind):  # {name: path} for the names that match a task (a file may still hold stale ones)
            out = {}
            for name in own.get(kind, []):
                found = index.get(name if "/" in name else "%s/%s" % (task["_project"], name))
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
                raise ApiError(HTTPStatus.BAD_REQUEST, "status cannot be cleared; choose one of: %s" % ", ".join(model["statuses"]))
            return None
        if key == "tags":
            tags = value if isinstance(value, list) else split_list(value) if isinstance(value, str) else None
            if tags is None or not all(isinstance(t, str) and t.strip() and "," not in t and "\n" not in t for t in tags):
                raise ApiError(HTTPStatus.BAD_REQUEST, "tags must be a list of non-empty strings without commas")
            return ", ".join(t.strip() for t in tags)
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a single-line string" % key)
        value = value.strip()
        if key == "status" and value not in model["statuses"]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown status %r; this project uses: %s" % (value, ", ".join(model["statuses"])))
        if key == "priority" and value not in model["priorities"]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown priority %r; this project's priorities, highest first: %s. To change "
                           "them, edit `priorities:` in the project README first." % (value, ", ".join(model["priorities"])))
        if key in DATE_FIELDS and not valid_date(value):
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a real date as YYYY-MM-DD, got %r" % (key, value))
        if key == "effort" and value not in [e["name"] for e in model["efforts"]]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown effort %r; this project's effort sizes, smallest first: %s. To change "
                           "them, edit `efforts:` in the project README first." % (
                               value, ", ".join("%s (%s points)" % (e["name"], e["points"]) for e in model["efforts"])))
        for field, kind in (("milestone", "milestones"), ("epic", "epics")):
            names = [i["name"] for i in model[kind] + model.get("inherited_" + kind, [])]
            if key == field and value not in names:
                raise ApiError(HTTPStatus.BAD_REQUEST, "unknown %s %r; this project's %s (its own and its parent projects'): %s. "
                               "To add one, extend `%s:` in the project README first." % (field, value, kind, ", ".join(names) or "none", kind))
        return value

    # -- tools --

    def tool_list_projects(self, args):
        ws = self.workspace
        projects = []
        for name, parent in self.found().items():
            has_readme = os.path.isfile(os.path.join(ws.root, *name.split("/"), "README.md"))
            projects.append({"name": name, "readme": name + "/README.md" if has_readme else None, "parent": parent or None})
        return {"projects": projects}

    def tool_get_project(self, args):
        project = self.arg(args, "project")
        model, text = self.load_project(project)
        fields, body = frontmatter(text)
        models, graph = self.load_graph()
        tasks = graph.get(project, [])

        def rolled_up(key, value):
            """Tasks of sub-projects whose milestone/epic `value` is declared by this project."""
            return self.rolled_up_tasks(models, graph, project, key, value)

        rewards = milestone_rewards(text)

        def grouped(key, declared, inherited):
            """Own, used-but-unlisted and inherited names, each with progress (tasks done of total).

            An own name counts the sub-projects' tasks that use it too (`from_sub_projects`)."""
            names = {item["name"] for item in declared}
            inherited_names = {item["name"] for item in inherited}
            extra = sorted({t[key] for t in tasks if t[key] and t[key] not in names | inherited_names})
            out = []
            rows = [(item, True, None) for item in declared]
            rows += [({"name": n, "due": ""} if key == "milestone" else {"name": n}, False, None) for n in extra]
            rows += [({k: v for k, v in item.items() if k != "from"}, True, item["from"]) for item in inherited]
            for item, listed, source in rows:
                mine = [t for t in tasks if t[key] == item["name"]]
                sub = rolled_up(key, item["name"]) if listed and source is None else []
                every = mine + sub
                closed = sum(1 for t in every if t["kind"] == "closed")
                entry = dict(item, listed=listed, total=len(every), done=closed, open=len(every) - closed, from_sub_projects=len(sub))
                entry["points"] = sum(t["points"] for t in every)
                entry["points_done"] = sum(t["points"] for t in every if t["kind"] == "closed")
                if key == "milestone" and rewards.get(item["name"]):
                    entry["reward"] = rewards[item["name"]]
                if source:
                    entry["inherited_from"] = source
                out.append(entry)
            return out

        milestones = grouped("milestone", model["milestones"], model["inherited_milestones"])
        epics = grouped("epic", model["epics"], model["inherited_epics"])
        sub_projects = []
        for name in sorted(graph):
            if models[name]["parent"] != project or name == project:
                continue
            sub_text = self.load_project(name, inherit=False)[1]
            sub_fields, sub_body = frontmatter(sub_text)
            sub_tasks = graph[name]
            closed = sum(1 for t in sub_tasks if t["kind"] == "closed")
            sub_projects.append({"name": name, "title": title_of(sub_body, name), "status": sub_fields.get("status") or "active",
                                 "total": len(sub_tasks), "done": closed, "open": len(sub_tasks) - closed})
        return {
            "project": project,
            "title": title_of(body, project),
            "status": fields.get("status") or "active",
            "statuses": model["statuses"],
            "active_statuses": model["active"],
            "closed_statuses": model["closed"],
            "initial_status": model["initial"],
            "labels": model["labels"],
            "priorities": model["priorities"],
            "efforts": model["efforts"],
            "value": scale(fields.get("value")),
            "confidence": scale(fields.get("confidence")),
            "reward": (fields.get("reward") or "").strip() or None,
            "milestones": milestones,
            "epics": epics,
            "parent": model["parent"] or None,
            "sub_projects": sub_projects,
            "task_count": len(tasks),
            "open_task_count": sum(1 for t in tasks if t["kind"] != "closed"),
            "blocked_task_count": sum(1 for t in tasks if t["kind"] != "closed" and t["blocked"]),
        }

    def tool_list_tasks(self, args):
        project = self.arg(args, "project")
        model, _ = self.load_project(project)
        status = self.arg(args, "status", False)
        milestone = self.arg(args, "milestone", False)
        epic = self.arg(args, "epic", False)
        tag = self.arg(args, "tag", False)
        flags = {}
        for key in ("open_only", "blocked", "include_sub_projects"):
            flags[key] = args.get(key)
            if flags[key] is not None and not isinstance(flags[key], bool):
                raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be true or false" % key)
        models, graph = self.load_graph()
        tasks = list(graph.get(project, []))
        if flags["include_sub_projects"]:
            # Tasks of projects below this one. With a milestone or epic filter only those whose name resolves here.
            below = [n for n in graph if n != project and self.is_below(models, n, project)]
            for name in below:
                for t in graph[name]:
                    if (milestone is None or (milestone and t["milestone"] == milestone
                                              and self.owner_of(models, name, "milestone", milestone) == project)) and \
                       (epic is None or (epic and t["epic"] == epic and self.owner_of(models, name, "epic", epic) == project)):
                        tasks.append(t)
        if status is not None:
            tasks = [t for t in tasks if t["status"] == status]
        if milestone is not None:
            tasks = [t for t in tasks if t["milestone"] == milestone]
        if epic is not None:
            tasks = [t for t in tasks if t["epic"] == epic]
        if tag is not None:
            tasks = [t for t in tasks if tag in t["tags"]]
        if flags["open_only"]:
            tasks = [t for t in tasks if t["kind"] != "closed"]
        if flags["blocked"] is not None:
            tasks = [t for t in tasks if t["blocked"] == flags["blocked"]]
        order = {s: i for i, s in enumerate(model["statuses"])}
        tasks.sort(key=lambda t: (order.get(t["status"], len(order)), t["title"].lower()))
        return {"project": project, "count": len(tasks), "tasks": [self.public(t) for t in tasks]}

    def tool_create_task(self, args):
        project = self.arg(args, "project")
        title = " ".join(self.arg(args, "title").split())
        if not title:
            raise ApiError(HTTPStatus.BAD_REQUEST, "title must not be empty")
        single = args.get("single_file", True)
        if not isinstance(single, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, "single_file must be true or false")
        model, readme = self.load_project(project)
        values = {}
        for key in TASK_FIELDS:
            if key in args:
                value = self.checked_value(key, args[key], model)
                if value is not None:
                    values[key] = value
        base = slugify(title)
        slug, n = base, 2

        def path_for(name):
            return "%s/tasks/%s" % (project, name + ".md" if single else name + "/README.md")

        def taken(name):  # tasks/NAME.md and tasks/NAME/ would be the same task name
            return any(os.path.exists(self.workspace.resolve("%s/tasks/%s" % (project, name + ext))[0]) for ext in (".md", ""))

        while taken(slug):
            slug = "%s-%d" % (base, n)
            n += 1
        path = path_for(slug)
        relations = {}
        if any(kind in args for kind in RELATIONS):
            _, graph = self.load_graph()
            new = {"_project": project, "path": path, "title": title, "_own": {}}
            for kind in RELATIONS:
                names = self.checked_relation(kind, args.get(kind), new, graph) if kind in args else None
                if names:
                    relations[kind] = names
            self.check_no_cycle(new, relations, graph)
        # New tasks start with "normal" when the project lists it, else with no priority.
        head = ["---", "type: task", "status: %s" % model["initial"]]
        if "normal" in model["priorities"]:
            head.append("priority: normal")
        text = "\n".join(head + ["created: %s" % datetime.date.today().isoformat(), "---", "", "# %s" % title, "", ""])
        for key in TASK_FIELDS:
            if key in values:
                text = set_field(text, key, values[key])
        day = datetime.date.today().isoformat()
        for key, value in status_dates(model, {k: values.get(k) for k in DATE_FIELDS if values.get(k)},
                                       model["initial"], values.get("status", model["initial"]), day).items():
            if key not in values:
                text = set_field(text, key, value)
        for kind, names in relations.items():
            text = set_field(text, RELATIONS[kind], ", ".join(names))
        self.workspace.make_dir("%s/tasks" % project)
        if not single:
            self.workspace.make_dir("%s/tasks/%s" % (project, slug))
        self.workspace.write(path, text.encode("utf-8"), if_none_match="*")

        link = "- [%s](%s)" % (re.sub(r"[\[\]]", "", title), path[len(project) + 1:])
        readme_path = project + "/README.md"
        if readme:
            _, readme_rev = self.workspace.read(readme_path)
            self.workspace.write(readme_path, append_to_section(readme, "Tasks", link).encode("utf-8"), if_match=readme_rev)
        else:
            fresh = "\n".join(["---", "type: project", "status: active", "---", "", "# %s" % project.rsplit("/", 1)[-1], "",
                               "## Tasks", "", link, ""])
            self.workspace.write(readme_path, fresh.encode("utf-8"), if_none_match="*")
        created = self.public(self.find_task(self.load_graph()[1], path))
        emit_mcp_event("task.created", dict(created, project=project))
        return created

    def tool_update_task(self, args):
        path = self.arg(args, "path")
        fields = args.get("fields")
        allowed = TASK_FIELDS + tuple(RELATIONS)
        if not isinstance(fields, dict) or not fields:
            raise ApiError(HTTPStatus.BAD_REQUEST, "fields must be an object with at least one of: %s" % ", ".join(allowed))
        unknown = [k for k in fields if k not in allowed]
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, "cannot set %s here; allowed: %s. Use write_file for other fields."
                           % (", ".join(unknown), ", ".join(allowed)))
        project, rest = self.task_project(self.workspace.resolve(path)[1])
        if not project or not rest.lower().endswith(".md"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "path must be a task file like <project>/tasks/<name>.md")
        model, _ = self.load_project(project)
        data, current = self.workspace.read(path)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(HTTPStatus.CONFLICT, "not a UTF-8 text file")
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != current:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        checked = {k: self.checked_value(k, v, model) for k, v in fields.items() if k in TASK_FIELDS}
        relations = {}
        if any(k in fields for k in RELATIONS):
            _, graph = self.load_graph()
            task = self.find_task(graph, path)
            if task is None:
                raise ApiError(HTTPStatus.BAD_REQUEST, "not a task of project %s: %s" % (project, path))
            for kind in RELATIONS:
                if kind in fields:
                    relations[kind] = self.checked_relation(kind, fields[kind], task, graph)
            # the lists as they will be on this task, for the cycle check
            final = {kind: relations[kind] if kind in relations else task["_own"][kind] for kind in RELATIONS}
            self.check_no_cycle(task, {k: v or [] for k, v in final.items()}, graph)
        # A status change also sets or clears `started` and `finished`, unless the caller gives them.
        old_fields = frontmatter(text)[0]
        old_status = old_fields.get("status") or "todo"
        if "status" in checked and checked["status"] != old_status:
            for key, value in status_dates(model, old_fields, old_status, checked["status"], datetime.date.today().isoformat()).items():
                checked.setdefault(key, value)
        for key in TASK_FIELDS:  # a fixed order, whatever order the caller used
            if key in checked:
                text = set_field(text, key, checked[key])
        for kind, names in relations.items():
            text = set_field(text, RELATIONS[kind], ", ".join(names) if names else None)
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": path, "fields": dict(checked, **{k: v or None for k, v in relations.items()}),
                    "changes": ["%s: %s" % (k, "cleared" if v is None else v) for k, v in checked.items()]}
        self.workspace.write(path, text.encode("utf-8"), if_match=current)
        updated = self.public(self.find_task(self.load_graph()[1], path))
        emit_mcp_event("task.updated", dict(updated, project=project, changed=sorted(fields)))
        return updated

    # -- motivation engine (insight) --

    def engine_run(self, args):
        """(today, projects as the engine reads them, titles) over every allowed project."""
        today = self.arg(args, "today", False) or datetime.date.today().isoformat()
        if not valid_date(today):
            raise ApiError(HTTPStatus.BAD_REQUEST, "today must be a real date as YYYY-MM-DD, got %r" % today)
        models, graph = self.load_graph()
        projects, titles = [], {}
        for name in graph:
            text = self.load_project(name)[1]
            titles[name] = title_of(frontmatter(text)[1], name)
            projects.append(engine_project(name, models[name], text, graph[name]))
        return today, projects, titles

    @staticmethod
    def count(args, key, default):
        value = args.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a whole number from 1 to 100" % key)
        return value

    @staticmethod
    def forecast_out(f, burnup=False):
        """A forecast for agents: pace per week instead of per day; the burn-up only where asked."""
        out = dict(f, pace_per_week=round1(f["pace"] * 7), pace_needed_per_week=round1(f["pace_needed"] * 7))
        for key in ("pace", "pace_needed") + (() if burnup else ("burnup", "start")):
            del out[key]
        return out

    def tool_whats_next(self, args):
        limit, per_project = self.count(args, "limit", 5), self.count(args, "per_project", 2)
        today, projects, titles = self.engine_run(args)
        result = analyze(projects, today, limit=limit, per_project=per_project)
        by_name = {p["path"]: p for p in projects}
        return {
            "today": today, "totals": result["totals"],
            "next": [suggestion_out(r, by_name[r["project"]]) for r in result["next"]],
            "projects": [{"project": rep["project"]["path"], "title": titles[rep["project"]["path"]],
                          "health": rep["signals"]["health"], "health_reason": rep["signals"]["health_reason"],
                          "ready": rep["signals"]["ready"], "overdue": rep["signals"]["overdue"]} for rep in result["projects"]],
        }

    def engine_project_of(self, args, project):
        """(today, engine project, title) of one project, checked."""
        self.load_project(project)
        today, projects, titles = self.engine_run(args)
        return today, next(q for q in projects if q["path"] == project), titles[project]

    def tool_review_project(self, args):
        project = self.arg(args, "project")
        limit = self.count(args, "limit", 10)
        today, p, title = self.engine_project_of(args, project)
        s = project_signals(p, today)
        ranked = rank_tasks(p, s, today)
        return {
            "project": project, "title": title, "today": today, "status": p["status"],
            "health": s["health"], "health_reason": s["health_reason"],
            "counts": {k: s[k] for k in ("open", "ready", "active", "blocked", "overdue", "done7", "done30", "done_prev30",
                                         "points30", "points_prev30")},
            "last_finished": s["last_finished"] or None,
            "days_since_finished": s["days_since_finished"], "days_since_activity": s["days_since_activity"],
            "pace_per_week": round1(s["pace"] * 7), "traction": s["traction"], "streak_weeks": s["streak"],
            "weeks": s["weeks"], "efforts": p["model"]["efforts"],
            "milestones": [self.forecast_out(f, burnup=True) for f in s["milestones"]],
            "next_milestone": s["next_milestone"]["name"] if s["next_milestone"] else None,
            "insights": project_insights(p, s, today, limit=100),
            "large_without_steps": [task_brief(p, t) for t in s["large_without_steps"]],
            "stuck": [task_brief(p, t) for t in s["stuck"]],
            "next": [suggestion_out(r, p) for r in ranked[:limit]],
            "ready_count": len(ranked),
        }

    def tool_goal_review(self, args):
        project = self.arg(args, "project", False)
        if project:
            today, p, title = self.engine_project_of(args, project)
            chosen, titles = [p], {project: title}
        else:
            today, projects, titles = self.engine_run(args)
            chosen = [p for p in projects if p["status"] not in ("archived", "paused")]
        out = []
        for p in chosen:
            s = project_signals(p, today)
            goal = goal_review(p, s, today)
            m = s["motivation"]
            out.append({
                "project": p["path"], "title": titles[p["path"]], "status": p["status"],
                "health": s["health"], "health_reason": s["health_reason"],
                "value": s["value"] or None, "confidence": s["confidence"] or None, "reward": s["reward"] or None,
                "motivation": dict(m, lever_hint=LEVER_HINTS[m["lever"]]) if m else None,
                "traction": s["traction"], "streak_weeks": s["streak"],
                "points_this_week": s["weeks"][-1]["points"], "points30": s["points30"],
                "wins": [task_brief(p, t) for t in s["wins"]],
                "next_milestone": self.forecast_out(s["next_milestone"]) if s["next_milestone"] else None,
                "milestones_reached": [f["name"] for f in s["milestones"]
                                       if f["reached"] and days_between(f["reached"], today) < 7],
                "check_in_due": goal["check_in_due"], "check_in_reasons": goal["reasons"],
                "goal_insights": [i for i in project_insights(p, s, today, limit=100) if i["goal"]],
                "last_check_in": s["last_check_in"] or None, "goal_log": goal["log"],
            })
        return {"today": today, "projects": out}

    # -- actions --

    def readme_of(self, project):
        """(path, text, revision) of a project README that exists."""
        self.load_project(project)
        path = project + "/README.md"
        try:
            data, rev = self.workspace.read(path)
        except FileNotFoundError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "project %s has no README.md to hold its goal" % project)
        return path, data.decode("utf-8"), rev

    @staticmethod
    def line_arg(args, key):
        value = args.get(key)
        if value is None:
            return ""
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a single-line string" % key)
        return value.strip()

    def tool_set_goal(self, args):
        project = self.arg(args, "project")
        path, text, rev = self.readme_of(project)
        fields, _ = frontmatter(text)
        note = self.line_arg(args, "note")
        today = datetime.date.today().isoformat()
        changes, lines, confirmed = [], [], []
        for key in ("value", "confidence", "reward"):
            if key not in args:
                continue
            value = args[key]
            if key == "reward":
                if value is not None and (not isinstance(value, str) or "\n" in value or "\r" in value):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "reward must be one line of text, or null to clear it")
                new = (value or "").strip()
                old = (fields.get("reward") or "").strip()
            else:
                if value is not None and (isinstance(value, bool) or value not in (1, 2, 3, 4, 5)):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "%s must be a whole number from 1 to 5, or null to clear it" % key)
                new = "" if value is None else str(value)
                old = str(scale(fields.get(key)) or "")
            if new == old:
                confirmed.append("%s %s" % (key, new or "unset"))
                continue
            text = set_field(text, key, new or None)
            changes.append("%s: %s → %s" % (key, old or "none", new or "none"))
            lines.append(goal_log_line(today, key, old, new, note))
        if not lines:
            if not note and not confirmed:
                raise ApiError(HTTPStatus.BAD_REQUEST, "give value, confidence, reward or a note (a check-in)")
            check = "; ".join(filter(None, ["confirmed " + ", ".join(confirmed) if confirmed else "", note]))
            lines.append(goal_log_line(today, "check-in", note=check))
            changes.append("check-in: %s" % check)
        for line in lines:
            text = append_to_section(text, "Goal log", line)
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "project": project, "changes": changes, "log_lines": lines}
        before = self.snapshot(path)
        self.workspace.write(path, text.encode("utf-8"), if_match=rev)
        self.write_event(path, before, False, "set_goal")
        fields, _ = frontmatter(text)
        return {"project": project, "path": path, "changes": changes, "log_lines": lines, "value": scale(fields.get("value")),
                "confidence": scale(fields.get("confidence")), "reward": (fields.get("reward") or "").strip() or None,
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}

    def tool_plan_milestone(self, args):
        project = self.arg(args, "project")
        name = self.arg(args, "milestone").strip()
        path, text, rev = self.readme_of(project)
        model = self.load_project(project)[0]
        milestones = [dict(m) for m in model["milestones"]]
        target = next((m for m in milestones if m["name"] == name), None)
        if target is None:
            raise ApiError(HTTPStatus.BAD_REQUEST, "unknown milestone %r; this project's own milestones: %s"
                           % (name, ", ".join(m["name"] for m in milestones) or "none"))
        note = self.line_arg(args, "note")
        dry = self.flag(args, "dry_run")
        changes, line = [], None
        if "due" in args:
            due = self.line_arg(args, "due")
            if due and not valid_date(due):
                raise ApiError(HTTPStatus.BAD_REQUEST, "due must be a real date as YYYY-MM-DD, or empty to remove it")
            if due != target["due"]:
                line = goal_log_line(datetime.date.today().isoformat(), "%s due" % name, target["due"], due, note)
                changes.append("%s due: %s → %s" % (name, target["due"] or "none", due or "none"))
                target["due"] = due
                text = set_field(text, "milestones", ", ".join("%s (%s)" % (m["name"], m["due"]) if m["due"] else m["name"]
                                                                for m in milestones))
                text = append_to_section(text, "Goal log", line)
        moves = args.get("move_tasks") or []
        if not isinstance(moves, list) or not all(isinstance(m, str) and m.strip() for m in moves):
            raise ApiError(HTTPStatus.BAD_REQUEST, "move_tasks must be a list of task paths or slugs")
        to = self.line_arg(args, "to_milestone")
        if to == name:
            raise ApiError(HTTPStatus.BAD_REQUEST, "to_milestone must differ from the milestone")
        if moves:
            self.checked_value("milestone", to, model)  # checks the name (empty is fine)
            _, graph = self.load_graph()
            tasks = {t["path"]: t for t in graph.get(project, [])}
            by_slug = {t["slug"]: t for t in tasks.values()}
            for raw in moves:
                task = tasks.get(raw.strip()) or by_slug.get(raw.strip())
                if task is None:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "no task %r in project %s" % (raw, project))
                if task["milestone"] != name:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "%s is not in milestone %s" % (task["path"], name))
                changes.append("%s: milestone %s → %s" % (task["path"], name, to or "none"))
        if not changes:
            raise ApiError(HTTPStatus.BAD_REQUEST, "nothing to change: give a new due date or tasks to move")
        if dry:
            return {"dry_run": True, "project": project, "changes": changes, "log_lines": [line] if line else []}
        if line:
            before = self.snapshot(path)
            self.workspace.write(path, text.encode("utf-8"), if_match=rev)
            self.write_event(path, before, False, "plan_milestone")
        for raw in moves:
            task = tasks.get(raw.strip()) or by_slug.get(raw.strip())
            self.tool_update_task({"path": task["path"], "fields": {"milestone": to or None}})
        out = {"project": project, "path": path, "changes": changes, "log_lines": [line] if line else []}
        if line:
            out["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return out

    def tool_split_task(self, args):
        path = self.arg(args, "path")
        steps = args.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 12 or not all(isinstance(s, str) and s.strip() and "\n" not in s for s in steps):
            raise ApiError(HTTPStatus.BAD_REQUEST, "steps must be a list of 1 to 12 one-line strings")
        project, rest = self.task_project(self.workspace.resolve(path)[1])
        if not project or not rest.lower().endswith(".md"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "path must be a task file like <project>/tasks/<name>.md")
        self.load_project(project)
        data, current = self.workspace.read(path)
        wanted = self.arg(args, "revision", False)
        if wanted and wanted != current:
            raise ApiError(HTTPStatus.PRECONDITION_FAILED, "file changed since it was read")
        text = data.decode("utf-8")
        eol = eol_of(text)
        lines = split_lines(text)
        items = ["- [ ] %s" % " ".join(s.split()) for s in steps]
        last = max((i for i in prose_indexes(lines) if CHECK_RE.match(lines[i])), default=-1)
        if last >= 0:
            lines[last + 1:last + 1] = items
        else:
            while lines and lines[-1] == "":
                lines.pop()
            lines += [""] + items + [""]
        if self.flag(args, "dry_run"):
            return {"dry_run": True, "path": path, "changes": ["add step: %s" % s for s in items]}
        before = self.snapshot(path)
        _, rev = self.workspace.write(path, eol.join(lines).encode("utf-8"), if_match=current)
        self.write_event(path, before, False, "split_task")
        progress = checklist_progress(eol.join(lines))
        return {"path": path, "changes": ["add step: %s" % s for s in items], "progress": progress, "revision": rev,
                "sha256": hashlib.sha256(eol.join(lines).encode("utf-8")).hexdigest()}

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
            if not project or not is_task:
                return
            model, _ = self.load_project(project)
            data, rev = self.workspace.read(path)
            text = data.decode("utf-8")
            payload = dict(self.public(self.task_summary(path, text, rev, model, project)), project=project, via=via)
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
        self.workspace.delete(self.arg(args, "path"), self.arg(args, "revision", False))
        return "ok"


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
    parser.add_argument("--root", default=os.path.join(APP_DIR, "taski-demo"), help="workspace folder (default: ./taski-demo)")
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
