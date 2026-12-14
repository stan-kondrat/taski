import base64
import datetime
import hashlib
import hmac
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

TODAY = __import__("datetime").date.today().isoformat()


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root = os.path.join(cls.tmp, "ws")
        os.makedirs(os.path.join(cls.root, "proj", "tasks"))
        with open(os.path.join(cls.root, "README.md"), "w") as f:
            f.write("# WS\n")
        cls.outside = os.path.join(cls.tmp, "secret.md")
        with open(cls.outside, "w") as f:
            f.write("secret")
        os.symlink(cls.outside, os.path.join(cls.root, "link.md"))
        cls.httpd = server.make_server(cls.root, port=0, quiet=True)
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp)

    def request(self, method, route, body=None, headers=None, write=True):
        h = {"X-Taski": "1"} if write and method != "GET" else {}
        h.update(headers or {})
        req = Request(self.base + route, data=body.encode() if isinstance(body, str) else body, method=method, headers=h)
        try:
            with urlopen(req) as res:
                return res.status, res.read().decode(), dict(res.headers)
        except HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    def test_ping_and_static(self):
        status, body, _ = self.request("GET", "/api/ping")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith("taski"))
        status, body, _ = self.request("GET", "/taski.html")
        self.assertEqual(status, 200)
        self.assertIn("taski_src/app.js", body)

    def test_list(self):
        status, body, _ = self.request("GET", "/api/list?path=")
        self.assertEqual(status, 200)
        names = {e["name"]: e["kind"] for e in json.loads(body)["entries"]}
        self.assertEqual(names["proj"], "dir")
        self.assertEqual(names["README.md"], "file")

    def test_write_read_and_conflict(self):
        path = "/api/files?path=proj/tasks/a.md"
        status, _, headers = self.request("PUT", path, "one", {"If-None-Match": "*"})
        self.assertEqual(status, 201)
        rev = headers["ETag"]

        status, _, _ = self.request("PUT", path, "again", {"If-None-Match": "*"})
        self.assertEqual(status, 412)

        status, body, headers = self.request("GET", path)
        self.assertEqual((status, body, headers["ETag"]), (200, "one", rev))
        self.assertTrue(headers["Last-Modified"].endswith(" GMT"))

        status, _, headers = self.request("PUT", path, "two!", {"If-Match": rev})
        self.assertEqual(status, 200)
        status, _, _ = self.request("PUT", path, "three", {"If-Match": rev})
        self.assertEqual(status, 412, "stale revision must be refused")
        self.assertEqual(self.request("GET", path)[1], "two!")
        leftovers = [n for n in os.listdir(os.path.join(self.root, "proj", "tasks")) if n.startswith(".taski-")]
        self.assertEqual(leftovers, [])

    def test_mkdir_move_delete(self):
        self.assertEqual(self.request("POST", "/api/mkdir?path=proj/tasks/b")[0], 204)
        self.assertEqual(self.request("PUT", "/api/files?path=proj/tasks/b/README.md", "b")[0], 201)
        self.assertEqual(self.request("POST", "/api/move?path=proj/tasks/b&to=proj/tasks/c")[0], 204)
        self.assertEqual(self.request("GET", "/api/files?path=proj/tasks/c/README.md")[1], "b")
        self.assertEqual(self.request("DELETE", "/api/files?path=proj/tasks/c/README.md")[0], 204)
        self.assertEqual(self.request("GET", "/api/files?path=proj/tasks/c/README.md")[0], 404)

    def test_paths_stay_inside_root(self):
        self.assertEqual(self.request("GET", "/api/files?path=../secret.md")[0], 403)
        self.assertEqual(self.request("GET", "/api/files?path=link.md")[0], 403, "symlink out of root")
        self.assertEqual(self.request("GET", "/api/files?path=.git/config")[0], 403)
        self.assertEqual(self.request("PUT", "/api/files?path=proj/x.html", "<script>")[0], 403)

    def test_writes_need_header_and_same_origin(self):
        self.assertEqual(self.request("PUT", "/api/files?path=x.md", "x", write=False)[0], 403)
        status, _, _ = self.request("PUT", "/api/files?path=x.md", "x", {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertFalse(os.path.exists(os.path.join(self.root, "x.md")))

    def test_missing_parent_folder(self):
        self.assertEqual(self.request("PUT", "/api/files?path=nope/x.md", "x")[0], 409)


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        for project in ("alpha", "beta"):
            os.makedirs(os.path.join(self.root, project, "tasks"))
            with open(os.path.join(self.root, project, "README.md"), "w") as f:
                f.write("# %s\n" % project)
        with open(os.path.join(self.root, "AGENTS.md"), "w") as f:
            f.write("rules")
        os.symlink(os.path.join(self.root, "beta"), os.path.join(self.root, "alpha", "to-beta"))
        self.next_id = 0

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def rpc(self, mcp, method, params=None):
        self.next_id += 1
        reply = mcp.handle({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        self.assertEqual(reply["id"], self.next_id)
        return reply

    def call(self, mcp, tool, **args):
        result = self.rpc(mcp, "tools/call", {"name": tool, "arguments": args})["result"]
        text = result["content"][0]["text"]
        return result["isError"], (text if result["isError"] else json.loads(text) if text.startswith(("{", "[")) else text)

    def scoped(self, *projects):
        return server.McpServer(server.Workspace(self.root, projects or None))

    def test_tool_metadata(self):
        tools = self.rpc(self.scoped(), "tools/list")["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        for tool in tools:
            hints = tool["annotations"]
            self.assertTrue(tool["title"] and tool["description"], tool["name"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(hints["openWorldHint"], tool["name"])
            self.assertEqual(set(hints) - {"title"}, {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"})
            if hints["readOnlyHint"]:
                self.assertFalse(hints["destructiveHint"], tool["name"])
        self.assertEqual(sorted(by_name), sorted(["read_project", "find_tasks", "read_task", "create_project", "update_project",
                                                  "delete_project", "create_task", "update_task", "delete_task", "list_files",
                                                  "read_file", "write_file", "make_folder", "move_file", "delete_file"]))
        for name in ("read_project", "read_task", "list_files", "read_file"):
            self.assertTrue(by_name[name]["annotations"]["readOnlyHint"], name)
        for name in ("write_file", "move_file", "delete_file", "delete_project", "delete_task"):
            self.assertTrue(by_name[name]["annotations"]["destructiveHint"], name)
        self.assertFalse(by_name["create_task"]["annotations"]["destructiveHint"])
        # checklist_add adds again on every call, so update_task must not promise that repeating it is safe
        self.assertFalse(by_name["update_task"]["annotations"]["idempotentHint"])

    def test_structured_content(self):
        mcp = self.scoped()
        result = self.rpc(mcp, "tools/call", {"name": "read_project", "arguments": {}})["result"]
        self.assertEqual(result["structuredContent"], json.loads(result["content"][0]["text"]))
        failed = self.rpc(mcp, "tools/call", {"name": "read_file", "arguments": {"path": "nope.md"}})["result"]
        self.assertTrue(failed["isError"])
        self.assertEqual(failed["structuredContent"]["error"]["code"], "not_found")  # a code to act on, the text to read
        self.assertIn("list_files", failed["content"][0]["text"])
        self.assertEqual(self.rpc(mcp, "tools/call", {"name": "read_file", "arguments": ["x"]})["error"]["code"], -32602)

    @staticmethod
    def slurp(path):
        with open(path) as f:
            return f.read()

    def write(self, files):
        """Write files given by workspace path."""
        for rel, text in files.items():
            full = os.path.join(self.root, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)

    def list_sub_project(self, parent, title, href):
        """List a sub-project in a project README's `## Projects` section."""
        path = os.path.join(self.root, parent, "README.md")
        text = server.append_to_section(self.slurp(path), "Projects", "- [%s](%s)" % (title, href))
        with open(path, "w") as f:
            f.write(text)

    @staticmethod
    def tree(projects, parent=""):
        """{path: parent} of read_project's tree."""
        out = {}
        for p in projects:
            out[p["path"]] = parent
            out.update(McpTest.tree(p["projects"], p["path"]))
        return out

    def test_spec_keys_and_sections(self):
        """The file format of schema/taski.schema.json: task- and motivation- keys, sections, checklist states."""
        base = os.path.join(self.root, "alpha")
        self.write({
            "alpha/README.md": "---\ntask-statuses-open: idea, building, review\ntask-statuses-closed: shipped\n"
                               "task-efforts: S=1, XL=13\ntask-labels: ui\nmotivation-importance: 3\n---\n# Alpha\n\nWhat it is.\n\n"
                               "## Milestones\n\n- MVP (2026-12-01): waitlist open\n- Beta\n\n## Epics\n\n- Billing: invoices\n\n"
                               "## Motivation\n\n### Importance\n\n5\n\n### Confidence\n\n4\n\n### Reward\n\nA calmer week\n",
            "alpha/tasks/a.md": "---\ntitle: Task A\nstatus: building\nlabels: bug\neffort: XL\n---\n# Heading\n\n"
                                "- [ ] open\n- [/] doing\n- [x] done\n- [-] dropped\n- [?] which?\n\n## Blocked by\n\n- b\n",
            "alpha/tasks/b.md": "---\nstatus: idea\n---\n# B\n",
        })
        mcp = self.scoped("alpha")
        err, p = self.call(mcp, "read_project", path="alpha")
        self.assertFalse(err, p)
        self.assertEqual((p["task_statuses_open"], p["task_statuses_closed"]), (["idea", "building", "review"], ["shipped"]))
        self.assertEqual(p["task_efforts"], [{"name": "S", "points": 1}, {"name": "XL", "points": 10}])
        self.assertEqual((p["task_labels"], p["notes"]), (["ui"], "What it is."))
        # the frontmatter wins over the section: `motivation-importance: 3` over `### Importance`
        self.assertEqual((p["motivation_importance"], p["motivation_confidence"], p["motivation_reward"]), (3, 4, "A calmer week"))
        mvp = {m["name"]: m for m in p["milestones"]}["MVP"]
        self.assertEqual((mvp["due"], mvp["notes"]), ("2026-12-01", "waitlist open"))
        self.assertEqual([(e["name"], e["notes"]) for e in p["epics"]], [("Billing", "invoices")])
        a = {t["path"]: t for t in p["tasks"]}["alpha/a"]
        self.assertEqual((a["title"], a["labels"], a["points"], a["progress"], a["kind"], a["blocked_by"]),
                         ("Task A", ["bug"], 10, {"done": 1, "total": 4}, "active", ["alpha/b"]))
        err, a = self.call(mcp, "read_task", path="alpha/a")
        self.assertEqual([i["state"] for i in a["checklist"]], ["open", "doing", "done", "cancelled", "question"])
        self.assertEqual(a["notes"], "- [ ] open\n- [/] doing\n- [x] done\n- [-] dropped\n- [?] which?")
        # writes: a relation kept as a list stays a list, motivation keeps its place
        err, a = self.call(mcp, "update_task", path="alpha/a", fields={"labels": ["bug", "ux"], "blocked_by": []})
        self.assertFalse(err, a)
        text = self.slurp(os.path.join(base, "tasks", "a.md"))
        self.assertIn("status: building\nlabels: bug, ux\neffort: XL\n", text)
        self.assertNotIn("Blocked by", text)
        err, r = self.call(mcp, "update_project", path="alpha", fields={"motivation_importance": 4, "motivation_confidence": 2})
        self.assertFalse(err, r)
        readme = self.slurp(os.path.join(base, "README.md"))
        self.assertIn("task-labels: ui\nmotivation-importance: 4\n---", readme)
        self.assertIn("### Confidence\n\n2\n", readme)
        self.assertNotIn(" log", readme)
        self.assertEqual((r["motivation_importance"], r["motivation_confidence"]), (4, 2))
        # older names and formats are not read: `value`, `tags`, `statuses`, `## Sub-projects`, `**name**`
        self.write({"beta/README.md": "---\nvalue: 5\nstatuses: a, b\nlabels: x\n---\n# Beta\n\n## Milestones\n\n- **MVP**: soon\n\n"
                                      "## Sub-projects\n\n- [API](./api/)\n",
                    "beta/tasks/t.md": "---\ntags: old\nstatus: todo\n---\n# T\n"})
        os.makedirs(os.path.join(self.root, "beta", "api", "tasks"))
        old = self.call(self.scoped(), "read_project", path="beta")[1]
        self.assertEqual((old["motivation_importance"], old["task_statuses_open"], old["task_labels"], old["projects"]),
                         (None, ["todo", "doing", "blocked"], [], []))
        self.assertEqual(([m["name"] for m in old["milestones"]], old["tasks"][0]["labels"]), (["**MVP**"], []))
        # sub-projects from a `projects` field
        self.write({"beta/api/README.md": "# API\n", "beta/README.md": "---\nprojects: ./api/\n---\n# Beta\n"})
        self.assertEqual(server.Workspace(self.root).project_parents()["beta/api"], "beta")

    def plan(self):
        """Project 'alpha' with its own workflow, two milestones and three tasks."""
        self.write({
            "alpha/README.md": "---\ntask-statuses-open: backlog, doing, review\ntask-statuses-closed: done\n"
                               "task-labels: bug, idea\nmilestones: MVP (2026-12-01), Beta\n---\n"
                               "# Alpha\n\n## Tasks\n\n- [One](tasks/one.md)\n",
            "alpha/tasks/one.md": "---\nstatus: done\nmilestone: MVP\nextra: keep me\n---\n# One\n\n- [x] a\n- [ ] b\n",
            "alpha/tasks/two/README.md": "---\nstatus: doing\nmilestone: MVP\nlabels: bug, idea\n---\n# Two\n",
            "alpha/tasks/three.md": "---\nstatus: backlog\nmilestone: Later\n---\n# Three\n",
        })

    def momo(self):
        """Project 'momo' for the engine: as of 2026-12-05, MVP is late and two tasks were done lately."""
        base = os.path.join(self.root, "momo")
        self.write({
            "momo/README.md": "---\nmotivation-importance: 4\nmilestones: MVP (2026-12-14), Beta\n---\n# Momo\n\n"
                              "## Milestones\n\n- MVP: waitlist open\n",
            "momo/tasks/a.md": "---\nstatus: done\neffort: M\nmilestone: MVP\ncreated: 2026-11-20\nfinished: 2026-12-01\n---\n# A\n",
            "momo/tasks/b.md": "---\nstatus: done\neffort: S\nmilestone: MVP\nfinished: 2026-11-28\n---\n# B\n",
            "momo/tasks/c.md": "---\nstatus: todo\npriority: high\neffort: L\nmilestone: MVP\ncreated: 2026-11-20\n---\n# C\n",
            "momo/tasks/d.md": "---\nstatus: doing\neffort: S\nmilestone: MVP\nstarted: 2026-11-01\n---\n# D\n",
            "momo/tasks/e.md": "---\nstatus: todo\nblocked-by: c\n---\n# E\n",
            "momo/tasks/f.md": "---\nstatus: cancelled\nmilestone: MVP\nfinished: 2026-12-02\n---\n# F\n",
        })
        self.addCleanup(shutil.rmtree, base, True)
        return base

    def review(self, mcp, path="momo", **args):
        err, p = self.call(mcp, "read_project", path=path, review=True, **args)
        self.assertFalse(err, p)
        return p["review"]

    def test_review(self):
        """The motivation engine over MCP: the same rules as taski_src/motivation.js, as of a given day."""
        self.momo()
        mcp = self.scoped("momo")
        r = self.review(mcp, today="2026-12-05")
        self.assertEqual((r["health"], r["health_reason"]), ("moving", "1 finished this week"))
        self.assertEqual((r["counts"]["open"], r["counts"]["ready"], r["counts"]["blocked"]), (3, 2, 1))
        self.assertEqual((r["pace_per_week"], r["traction"]), (1.0, {"recent": 4, "previous": 0, "trend": "up"}))
        mvp = r["milestones"][0]
        # the cancelled task is left out; 10 points, 4 done
        self.assertEqual((mvp["total"], mvp["done"], mvp["points"], mvp["points_done"], mvp["notes"]), (4, 2, 10, 4, "waitlist open"))
        self.assertEqual((mvp["state"], mvp["fit"]), ("late", 0.21))
        # 6 points left, 9 days at 1/7 a day makes 1.3: move 5 out (C, the only open task not started), or move the date
        self.assertEqual(mvp["fix"], {"move_to": "2027-01-16", "cut_points": 5, "cut_tasks": ["momo/c"]})
        self.assertEqual([b["points"] for b in mvp["burnup"]], [1, 4])
        self.assertEqual(r["milestones"][1]["state"], "empty")
        self.assertEqual([i["id"] for i in r["insights"]],
                         ["milestone-late", "large-without-steps", "stuck-in-progress", "reward-unclear"])
        self.assertEqual(r["insights"][0]["suggestion"], "Move 5 points out (1 task), or move the date to 2027-01-16.")
        self.assertEqual((r["insights"][0]["tasks"], r["insights"][0]["motivation"]), (["momo/c"], True))
        # C: high 40 + MVP 20 × (0.5 + 0.4) + due in 9 days 10 + unblocks 8 + large, no steps -8 = 68, × 1.1 (importance 4)
        self.assertEqual([(t["path"], t["score"]) for t in r["suggested"]], [("momo/c", 75), ("momo/d", 50)])
        self.assertEqual(r["suggested"][0]["reasons"], ["high priority", "moves MVP (2 of 4)", "MVP due in 9 days"])
        self.assertEqual([t["title"] for t in r["stuck"]], ["D"])
        self.assertEqual((r["streak_weeks"], [t["title"] for t in r["wins"]]), (2, ["A"]))
        self.assertEqual(r["motivation"]["lever"], "expectancy")
        self.assertTrue(r["motivation"]["lever_hint"])
        self.assertEqual([i["id"] for i in r["insights"] if i["motivation"]], ["milestone-late", "reward-unclear"])
        self.assertNotIn("check_in", r)
        # the root: a line per project, the week's totals and the suggested tasks across projects
        root = self.review(mcp, path="", today="2026-12-05", limit=1)
        self.assertEqual([(t["project"], t["title"], t["score"]) for t in root["suggested"]], [("momo", "C", 75)])
        self.assertEqual((root["projects"][0]["path"], root["projects"][0]["health"], root["totals"]["points7"]), ("momo", "moving", 3))
        # later with nothing done: the milestone goes overdue, then the project looks abandoned
        self.assertEqual(self.review(mcp, today="2026-12-20")["health"], "overdue-milestone")
        later = self.review(mcp, today="2027-02-01")
        self.assertEqual(later["health"], "abandoned")
        # D: no priority 5, MVP 18, MVP overdue 15, in progress 12, small win 12 = 62, × 1.1
        self.assertEqual([(t["title"], t["score"]) for t in later["suggested"]], [("C", 80), ("D", 68)])
        # a status that waits (`blocked`) is never ready or in progress, even after the first open status
        waiting = {"kind": "active", "status": "blocked", "blocked": False}
        self.assertEqual((server.is_ready(waiting), server.is_working(waiting)), (False, False))
        self.assertEqual(server.is_working(dict(waiting, status="doing")), True)
        for args in ({"today": "soon"}, {"today": "2026-02-30"}, {"limit": 0}, {"limit": "5"}, {"review": "yes"}):
            self.assertTrue(self.call(mcp, "read_project", path="momo", **dict({"review": True}, **args))[0], args)
        self.assertTrue(self.call(mcp, "read_project", path="nope")[0])

    def test_update_project_motivation_and_milestones(self):
        base = self.momo()
        mcp = self.scoped("momo")
        readme = os.path.join(base, "README.md")
        today = TODAY
        # a dry run writes nothing; a change is set where the file keeps it
        before = self.slurp(readme)
        err, r = self.call(mcp, "update_project", path="momo", fields={"motivation_confidence": 2}, dry_run=True)
        self.assertFalse(err, r)
        self.assertEqual((r["dry_run"], r["changes"]), (True, ["motivation_confidence: none → 2"]))
        self.assertEqual(self.slurp(readme), before)
        err, r = self.call(mcp, "update_project", path="momo", fields={"motivation_confidence": 2, "motivation_reward": "Launch party"})
        self.assertFalse(err, r)
        text = self.slurp(readme)
        self.assertIn("motivation-confidence: 2\n", text)
        self.assertIn("motivation-reward: Launch party\n", text)
        self.assertNotIn(" log", text)
        self.assertEqual((r["motivation_confidence"], r["motivation_reward"]), (2, "Launch party"))
        err, r = self.call(mcp, "update_project", path="momo", fields={"motivation_importance": 4})
        self.assertEqual(r["changes"], [])  # unchanged: nothing to write
        for bad in ({"fields": {"motivation_importance": 6}}, {"fields": {"motivation_confidence": "3"}},
                    {"fields": {"motivation_reward": "a\nb"}}, {}, {"fields": {}}, {"fields": {"value": 3}}):
            self.assertTrue(self.call(mcp, "update_project", path="momo", **bad)[0], bad)
        # the review sees the new confidence: low, so the insight says so
        self.assertIn("low-confidence", [i["id"] for i in self.review(mcp, today="2026-12-05")["insights"]])
        # a milestone's new date; its notes stay unless given
        err, r = self.call(mcp, "update_project", path="momo", fields={"milestones": ["MVP (2027-01-16)", "Beta"]})
        self.assertFalse(err, r)
        text = self.slurp(readme)
        self.assertIn("milestones: MVP (2027-01-16), Beta\n", text)
        self.assertIn("## Milestones\n\n- MVP: waitlist open\n", text)
        err, r = self.call(mcp, "update_project", path="momo", fields={"milestones": [{"name": "MVP", "due": "2027-01-16", "notes": ""},
                                                                                    {"name": "Beta", "notes": "first payment"}]})
        self.assertIn("## Milestones\n\n- Beta: first payment\n", self.slurp(readme))
        # dropping a milestone tasks still use is allowed, with a warning (the dry run says so too)
        err, r = self.call(mcp, "update_project", path="momo", fields={"milestones": ["Beta"]}, dry_run=True)
        self.assertEqual(r["changes"][-1], "warning: milestone 'MVP' is no longer listed, but 5 tasks still use it: "
                                           "momo/a, momo/b, momo/c, momo/d, momo/f. Move them with update_task or keep it in the list")
        err, r = self.call(mcp, "update_project", path="momo", fields={"milestones": ["MVP (2027-01-16)", "Beta", "Later"]}, dry_run=True)
        self.assertFalse([c for c in r["changes"] if c.startswith("warning")])
        for bad in ([{"name": "MVP", "due": "soon"}], ["A, B"], [{"name": ""}], ["MVP", "MVP"]):
            self.assertTrue(self.call(mcp, "update_project", path="momo", fields={"milestones": bad})[0], bad)
        self.assertTrue(self.call(mcp, "update_project", path="momo", fields={"epics": ["Auth (2027-01-01)"]})[0])
        # tasks move with update_task
        err, task = self.call(mcp, "update_task", path="momo/c", fields={"milestone": "Beta"})
        self.assertIn("milestone: Beta\n", self.slurp(os.path.join(base, "tasks", "c.md")))
        # the checklist: items after the last one, or at the end; states by index
        path = os.path.join(base, "tasks", "c.md")
        err, r = self.call(mcp, "update_task", path="momo/c", fields={"checklist_add": ["Sketch", "Build  it"]}, dry_run=True)
        self.assertEqual(r["changes"], ["checklist add (open): Sketch", "checklist add (open): Build it"])
        self.assertNotIn("- [ ]", self.slurp(path))
        err, r = self.call(mcp, "update_task", path="momo/c", fields={"checklist_add": ["Sketch", "Build  it"]})
        self.assertFalse(err, r)
        self.assertTrue(self.slurp(path).endswith("# C\n\n- [ ] Sketch\n- [ ] Build it\n"))
        self.call(mcp, "update_task", path="momo/c", fields={"checklist_add": [{"text": "Ship", "state": "question"}]})
        self.assertTrue(self.slurp(path).endswith("- [ ] Build it\n- [?] Ship\n"))
        err, task = self.call(mcp, "update_task", path="momo/c", fields={"checklist_set": [{"index": 1, "state": "done"},
                                                                                           {"index": 2, "state": "cancelled"}]})
        self.assertTrue(self.slurp(path).endswith("# C\n\n- [x] Sketch\n- [-] Build it\n- [?] Ship\n"))
        self.assertEqual((task["progress"], [i["state"] for i in task["checklist"]]), ({"done": 1, "total": 2}, ["done", "cancelled", "question"]))
        for bad in ({"checklist_set": [{"index": 9, "state": "done"}]}, {"checklist_set": [{"index": 1, "state": "maybe"}]},
                    {"checklist_add": [""]}, {"checklist_add": ["a\nb"]}):
            self.assertTrue(self.call(mcp, "update_task", path="momo/c", fields=bad)[0], bad)
        # a dry run of a status change shows the dates it sets
        before = self.slurp(path)
        err, r = self.call(mcp, "update_task", path="momo/c", fields={"status": "doing"}, dry_run=True)
        self.assertEqual((r["dry_run"], r["changes"]), (True, ["status: doing", "started: %s" % today]))
        self.assertEqual(self.slurp(path), before)

    def test_tool_layers(self):
        names = lambda mcp: [t["name"] for t in self.rpc(mcp, "tools/list")["result"]["tools"]]
        reader = server.McpServer(server.Workspace(self.root), server.tool_layers("read"))
        self.assertEqual(names(reader), ["read_project", "find_tasks", "read_task"])
        self.assertEqual(self.rpc(reader, "tools/call", {"name": "read_file", "arguments": {"path": "README.md"}})["error"]["code"], -32602)
        self.assertEqual(len(names(self.scoped())), 15)
        with self.assertRaises(ValueError):
            server.tool_layers("read, magic")
        self.assertIsNone(server.tool_layers(""))

    def test_dates_effort_and_motivation(self):
        self.plan()
        readme = os.path.join(self.root, "alpha", "README.md")
        text = self.slurp(readme)
        with open(readme, "w") as f:
            f.write(text.replace("task-labels: bug, idea\n", "task-labels: bug, idea\ntask-efforts: 1, 2, 3, 5, 8\n"
                                 "motivation-importance: 4\nmotivation-confidence: 9\nmotivation-reward: 20 users\n")
                    + "\n## Milestones\n\n- MVP: waitlist open\n- Beta: first payment\n")
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "three.md")
        # backlog -> doing stamps started; doing -> done stamps finished; done -> backlog clears finished, keeps started
        err, task = self.call(mcp, "update_task", path="alpha/three", fields={"status": "doing", "effort": "5"})
        self.assertFalse(err, task)
        self.assertEqual((task["started"], task["finished"], task["effort"], task["points"]), (TODAY, "", "5", 5))
        err, task = self.call(mcp, "update_task", path="alpha/three", fields={"status": "done"})
        self.assertEqual((task["started"], task["finished"]), (TODAY, TODAY))
        err, task = self.call(mcp, "update_task", path="alpha/three", fields={"status": "backlog"})
        self.assertEqual((task["started"], task["finished"]), (TODAY, ""))
        self.assertNotIn("finished:", self.slurp(path))
        # dates the caller gives win over the automatic ones
        err, task = self.call(mcp, "update_task", path="alpha/three", fields={"status": "done", "finished": "2026-11-02"})
        self.assertEqual(task["finished"], "2026-11-02")
        # checks: effort must be one of the project's, dates must be real
        before = self.slurp(path)
        for fields in ({"effort": "XL"}, {"started": "soon"}, {"finished": "2026-02-30"}, {"created": "x"}):
            self.assertTrue(self.call(mcp, "update_task", path="alpha/three", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/three", fields={"effort": "XL"})
        self.assertIn("1 (1 points), 2 (2 points)", message)
        self.assertEqual(self.slurp(path), before)
        # a task created straight into a closed status is finished but never started; into an active one, started
        err, task = self.call(mcp, "create_task", project="alpha", title="Quick win", fields={"status": "done", "effort": "1"})
        self.assertFalse(err, task)
        self.assertEqual((task["created"], task["started"], task["finished"], task["points"]), (TODAY, "", TODAY, 1))
        err, task = self.call(mcp, "create_task", project="alpha", title="Going", fields={"status": "review"})
        self.assertEqual((task["started"], task["finished"]), (TODAY, ""))
        # the project's motivation, effort sizes and milestone notes and points
        project = self.call(mcp, "read_project", path="alpha")[1]
        self.assertEqual((project["motivation_importance"], project["motivation_confidence"], project["motivation_reward"]),
                         (4, None, "20 users"))
        self.assertEqual([e["points"] for e in project["task_efforts"]], [1, 2, 3, 5, 8])
        mvp, beta = project["milestones"][:2]
        self.assertEqual((mvp["notes"], beta["notes"]), ("waitlist open", "first payment"))
        self.assertEqual((mvp["progress"]["points"], mvp["progress"]["points_done"]), (0, 0))
        # without `task-efforts` a project uses S, M, L
        self.assertEqual([(e["name"], e["points"]) for e in server.efforts_from("")], [("S", 1), ("M", 3), ("L", 5)])
        self.assertEqual(server.efforts_from("XS, S=2, M"), [{"name": "XS", "points": 1}, {"name": "S", "points": 2}, {"name": "M", "points": 3}])

    def test_epics_and_sub_projects(self):
        self.plan()
        readme = os.path.join(self.root, "alpha", "README.md")
        text = self.slurp(readme)
        with open(readme, "w") as f:
            f.write(text.replace("milestones: MVP (2026-12-01), Beta\n", "milestones: MVP (2026-12-01), Beta\nepics: Auth, Billing\n"))
        self.write({"alpha/tasks/two/README.md": "---\nstatus: doing\nmilestone: MVP\nepic: Auth\n---\n# Two\n",
                    "alpha-api/README.md": "# Alpha API\n", "alpha-api/tasks/t.md": "---\nstatus: done\n---\n# T\n"})
        self.list_sub_project("alpha", "Alpha API", "../alpha-api/")
        mcp = self.scoped()
        err, project = self.call(mcp, "read_project", path="alpha")
        self.assertFalse(err, project)
        epics = {e["name"]: e["progress"] for e in project["epics"]}
        self.assertEqual((epics["Auth"]["tasks"], epics["Auth"]["open"], epics["Billing"]["tasks"]), (1, 1, 0))
        self.assertEqual(project["parent"], "")
        self.assertEqual([(s["path"], s["progress"]["tasks"], s["progress"]["done"]) for s in project["projects"]], [("alpha-api", 1, 1)])
        self.assertEqual([t["title"] for t in project["tasks"] if t["epic"] == "Auth"], ["Two"])
        err, sub = self.call(mcp, "read_project", path="alpha-api")
        self.assertEqual((sub["parent"], sub["projects"]), ("alpha", []))
        err, root = self.call(mcp, "read_project")
        self.assertEqual(self.tree(root["projects"])["alpha-api"], "alpha")
        # a task joins a listed epic, keeps other lines, and the epic can be cleared
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"epic": "Billing"})
        self.assertFalse(err, task)
        self.assertEqual(task["epic"], "Billing")
        self.assertIn("epic: Billing", self.slurp(os.path.join(self.root, "alpha", "tasks", "one.md")))
        err, message = self.call(mcp, "update_task", path="alpha/one", fields={"epic": "Nope"})
        self.assertTrue(err)
        self.assertIn("epics", message)
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"epic": None})
        self.assertNotIn("epic", self.slurp(os.path.join(self.root, "alpha", "tasks", "one.md")))
        err, created = self.call(mcp, "create_task", project="alpha", title="Login", fields={"epic": "Auth"})
        self.assertFalse(err, created)
        self.assertIn("epic: Auth\n", self.slurp(os.path.join(self.root, "alpha", "tasks", "login.md")))
        self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Bad", fields={"epic": "Nope"})[0])

    def test_sub_projects_inherit_milestones_and_epics(self):
        self.plan()
        self.write({"alpha-api/README.md": "---\nmilestones: v1\n---\n# Alpha API\n"})
        self.list_sub_project("alpha", "Alpha API", "../alpha-api/")
        for name, fields in (("a", "milestone: MVP"), ("b", "milestone: MVP\nstatus: done"), ("c", "milestone: v1"), ("d", "")):
            self.write({"alpha-api/tasks/%s.md" % name: "---\n%s\n---\n# Task %s\n" % (fields, name)})
        mcp = self.scoped()
        # the child sees MVP and Beta from its parent, and keeps its own v1
        err, child = self.call(mcp, "read_project", path="alpha-api")
        self.assertFalse(err, child)
        inherited = {m["name"]: m for m in child["milestones"] if m.get("inherited_from")}
        self.assertEqual((sorted(inherited), inherited["MVP"]["inherited_from"]), (["Beta", "MVP"], "alpha"))
        self.assertEqual([m["name"] for m in child["milestones"] if not m.get("inherited_from")], ["v1"])
        # the parent's MVP counts its own two tasks and the child's two: 4 in total, 2 done (one, b)
        err, parent = self.call(mcp, "read_project", path="alpha")
        mvp = {m["name"]: m for m in parent["milestones"]}["MVP"]["progress"]
        self.assertEqual((mvp["tasks"], mvp["done"], mvp["from_sub_projects"]), (4, 2, 2))
        self.assertNotIn("v1", [m["name"] for m in parent["milestones"]])
        # a child task may use an inherited name; unknown names are refused and say where they looked
        err, task = self.call(mcp, "update_task", path="alpha-api/d", fields={"milestone": "Beta"})
        self.assertFalse(err, task)
        err, message = self.call(mcp, "update_task", path="alpha-api/d", fields={"milestone": "Nope"})
        self.assertTrue(err)
        self.assertIn("parent projects", message)
        err, made = self.call(mcp, "create_task", project="alpha-api", title="Via parent", fields={"milestone": "MVP"})
        self.assertFalse(err, made)
        err, parent = self.call(mcp, "read_project", path="alpha")
        self.assertEqual({m["name"]: m for m in parent["milestones"]}["MVP"]["progress"]["tasks"], 5)

    def test_scoped_endpoint_includes_sub_projects(self):
        self.plan()
        for name in ("alpha-api", "alpha-api-deep", "gamma"):
            self.write({"%s/README.md" % name: "# %s\n" % name})
            os.makedirs(os.path.join(self.root, name, "tasks"), exist_ok=True)
        for name, parent in (("alpha-api", "alpha"), ("alpha-api-deep", "alpha-api")):
            self.list_sub_project(parent, name, "../%s/" % name)
        ws = server.Workspace(self.root)
        self.assertEqual(ws.narrowed("alpha").projects, ("alpha", "alpha-api", "alpha-api-deep"))
        self.assertEqual(ws.narrowed("alpha-api").projects, ("alpha-api", "alpha-api-deep"))
        self.assertEqual(ws.narrowed("gamma").projects, ("gamma",))
        # only allowed projects count: a workspace limited to alpha and gamma does not reach the sub-projects
        self.assertEqual(server.Workspace(self.root, ["alpha", "gamma"]).narrowed("alpha").projects, ("alpha",))
        err, root = self.call(server.McpServer(ws.narrowed("alpha")), "read_project")
        self.assertEqual(self.tree(root["projects"]), {"alpha": "", "alpha-api": "alpha", "alpha-api-deep": "alpha-api"})
        err, root = self.call(server.McpServer(ws.narrowed("alpha-api")), "read_project")
        self.assertEqual(self.tree(root["projects"]), {"alpha-api": "", "alpha-api-deep": "alpha-api"})

    def test_read_project_and_task(self):
        self.plan()
        mcp = self.scoped()
        err, project = self.call(mcp, "read_project", path="alpha")
        self.assertFalse(err)
        # an older workflow reads as the two lists
        self.assertEqual((project["task_statuses_open"], project["task_statuses_closed"], project["task_labels"]),
                         (["backlog", "doing", "review"], ["done"], ["bug", "idea"]))
        ms = {m["name"]: m for m in project["milestones"]}
        self.assertEqual((ms["MVP"]["due"], ms["MVP"]["progress"]["tasks"], ms["MVP"]["progress"]["done"], ms["MVP"]["progress"]["open"]),
                         ("2026-12-01", 2, 1, 1))
        self.assertEqual((ms["Beta"]["progress"]["tasks"], "listed" in ms["Beta"]), (0, False))
        self.assertEqual((ms["Later"]["progress"]["tasks"], ms["Later"]["listed"]), (1, False))
        self.assertEqual((project["progress"]["tasks"], project["progress"]["open"]), (3, 2))
        self.assertEqual((project["file"], project["revision"] is not None), ("alpha/README.md", True))
        self.assertEqual([t["title"] for t in project["tasks"]], ["Three", "Two", "One"])  # board order
        one, two = project["tasks"][2], project["tasks"][1]
        self.assertEqual((one["kind"], one["progress"], one["milestone"]), ("closed", {"done": 1, "total": 2}, "MVP"))
        self.assertEqual((two["path"], two["labels"]), ("alpha/two", ["bug", "idea"]))
        err, task = self.call(mcp, "read_task", path="alpha/two")
        self.assertEqual((task["file"], task["project"], task["title"]), ("alpha/tasks/two/README.md", "alpha", "Two"))
        self.assertEqual(self.call(mcp, "read_task", path="alpha/tasks/two/README.md")[1]["path"], "alpha/two")
        err, one = self.call(mcp, "read_task", path="alpha/one")
        self.assertEqual((one["checklist"], one["notes"], one["files"]),
                         ([{"index": 1, "state": "done", "text": "a"}, {"index": 2, "state": "open", "text": "b"}], "- [x] a\n- [ ] b", []))
        for bad in ("alpha/nope", "nope/one", "alpha", "alpha/README.md", "", "../x/y"):
            self.assertTrue(self.call(mcp, "read_task", path=bad)[0], bad)
        self.assertTrue(self.call(mcp, "read_project", path="nope")[0])
        self.assertTrue(self.call(mcp, "read_project", path="../x")[0])
        # a bare project (no README, no tasks folder) uses the default workflow
        beta = self.call(self.scoped(), "read_project", path="beta")[1]
        self.assertEqual((beta["task_statuses_open"], beta["task_statuses_closed"]), (["todo", "doing", "blocked"], ["done", "cancelled"]))
        # the root: its own fields and every project
        err, root = self.call(mcp, "read_project", path="")
        self.assertEqual((root["path"], root["title"], root["parent"], root["file"], root["tasks"]), ("", "Taski", None, None, []))
        self.assertEqual(self.tree(root["projects"]), {"alpha": "", "beta": ""})

    def test_root_is_a_project(self):
        """--root may be any project's folder: the root with tasks of its own is the project "", the top-level
        projects' parent; its tasks/ folder is never a project."""
        self.write({
            "README.md": "---\nmilestones: v1 (2027-01-01)\nepics: Build\n---\n# Homelab\n\n## Projects\n\n- [Lights](./lights/)\n\n"
                         "## Tasks\n\n- [Cluster](./tasks/cluster.md)\n",
            "tasks/cluster.md": "---\nstatus: doing\nmilestone: v1\n---\n# Cluster\n",
            "lights/README.md": "# Lights\n",
            "lights/tasks/bulbs.md": "---\nmilestone: v1\nblocked-by: cluster\n---\n# Bulbs\n",
        })
        mcp = self.scoped()
        err, root = self.call(mcp, "read_project")
        self.assertFalse(err, root)
        self.assertEqual((root["title"], root["parent"], [t["path"] for t in root["tasks"]]), ("Homelab", None, ["cluster"]))
        self.assertEqual(self.tree(root["projects"]), {"alpha": "", "beta": "", "lights": ""})  # not tasks/
        v1 = {m["name"]: m for m in root["milestones"]}["v1"]["progress"]
        self.assertEqual((v1["tasks"], v1["from_sub_projects"]), (2, 1))
        err, lights = self.call(mcp, "read_project", path="lights")
        self.assertEqual((lights["parent"], [(m["name"], m["inherited_from"]) for m in lights["milestones"]]), ("", [("v1", "")]))
        # root tasks are named by their name alone, and are read, created and changed like any other
        err, cluster = self.call(mcp, "read_task", path="cluster")
        self.assertEqual((cluster["path"], cluster["file"], cluster["project"]), ("cluster", "tasks/cluster.md", ""))
        err, made = self.call(mcp, "create_task", project="", title="Backups", fields={"epic": "Build"})
        self.assertFalse(err, made)
        self.assertEqual((made["path"], made["file"]), ("backups", "tasks/backups.md"))
        self.assertIn("- [Backups](./tasks/backups.md)\n", self.slurp(os.path.join(self.root, "README.md")))
        err, task = self.call(mcp, "update_task", path="tasks/backups.md", fields={"status": "doing"})
        self.assertFalse(err, task)
        self.assertEqual(self.call(mcp, "read_project", review=True, today="2026-12-05")[1]["review"]["projects"][0]["path"], "")
        # a scoped endpoint does not see the root as a project
        self.assertTrue(self.call(self.scoped("alpha"), "read_task", path="cluster")[0])

    def test_errors_have_codes(self):
        self.plan()
        mcp = self.scoped()

        def error(tool, **args):
            result = self.rpc(mcp, "tools/call", {"name": tool, "arguments": args})["result"]
            self.assertTrue(result["isError"], args)
            return result["structuredContent"]["error"]
        e = error("update_task", path="alpha/one", fields={"status": "nope"})
        self.assertEqual((e["code"], e["allowed"]), ("unknown_value", ["backlog", "doing", "review", "done"]))
        self.assertEqual(error("update_task", path="alpha/one", fields={"milestone": "Nope"})["allowed"], ["MVP", "Beta"])
        self.assertEqual(error("update_task", path="alpha/one", fields={"status": "done"}, revision='"1-1"')["code"], "stale_revision")
        e = error("read_task", path="alpha/nope")
        self.assertEqual((e["code"], e["allowed"]), ("not_found", ["alpha/one", "alpha/three", "alpha/two"]))
        self.assertEqual(error("read_project", path="nope")["code"], "not_found")
        self.assertEqual(error("update_task", path="alpha/one", fields={"due": "soon"})["code"], "invalid")
        self.assertEqual(error("create_project", path="alpha", title="Again")["code"], "conflict")

    def test_dry_runs_show_diffs(self):
        self.plan()
        mcp = self.scoped()
        err, r = self.call(mcp, "update_task", path="alpha/one", fields={"status": "review"}, dry_run=True)
        self.assertFalse(err, r)
        (d,) = r["diffs"]
        self.assertEqual((d["file"], d["revision"]), ("alpha/tasks/one.md", self.call(mcp, "read_task", path="alpha/one")[1]["revision"]))
        self.assertIn("-status: done\n+status: review\n", d["diff"])
        err, r = self.call(mcp, "create_task", project="alpha", title="New", dry_run=True)
        self.assertEqual([(d["file"], d["revision"] is None) for d in r["diffs"]], [("alpha/tasks/new.md", True), ("alpha/README.md", False)])
        self.assertIn("+# New\n", r["diffs"][0]["diff"])
        self.assertIn("+- [New](./tasks/new.md)", r["diffs"][1]["diff"])
        err, r = self.call(mcp, "update_project", path="alpha", fields={"task_labels": ["x"]}, dry_run=True)
        self.assertIn("-task-labels: bug, idea\n+task-labels: x\n", r["diffs"][0]["diff"])
        err, r = self.call(mcp, "delete_task", path="alpha/one", dry_run=True)
        self.assertIn("-- [One](tasks/one.md)", r["diffs"][0]["diff"])
        err, r = self.call(mcp, "create_project", path="gamma", title="Gamma", dry_run=True)
        self.assertEqual([d["file"] for d in r["diffs"]], ["gamma/README.md", "README.md"])

    def test_edit_single_items(self):
        self.plan()
        mcp = self.scoped()
        readme = os.path.join(self.root, "alpha", "README.md")
        # milestones: change one date, add one, remove one; the rest stay with their notes
        with open(readme, "a") as f:
            f.write("\n## Milestones\n\n- MVP: waitlist open\n")
        err, r = self.call(mcp, "update_project", path="alpha", fields={
            "milestones_set": ["MVP (2027-02-01)", {"name": "GA", "due": "2027-06-01", "notes": "public"}],
            "milestones_remove": ["Beta"]})
        self.assertFalse(err, r)
        text = self.slurp(readme)
        self.assertIn("milestones: MVP (2027-02-01), GA (2027-06-01)\n", text)
        self.assertIn("## Milestones\n\n- MVP: waitlist open\n- GA: public\n", text)
        err, r = self.call(mcp, "update_project", path="alpha", fields={"milestones_set": [{"name": "MVP", "due": ""}]})
        self.assertIn("milestones: MVP, GA (2027-06-01)\n", self.slurp(readme))
        for bad in ({"milestones_remove": ["Nope"]}, {"milestones": ["A"], "milestones_set": ["B"]}, {"milestones_set": "MVP"},
                    {"epics_set": [{"name": "E", "due": "2027-01-01"}]}):
            self.assertTrue(self.call(mcp, "update_project", path="alpha", fields=bad)[0], bad)
        err, r = self.call(mcp, "update_project", path="alpha", fields={"epics_set": ["Auth: login", "Billing"]})
        err, r = self.call(mcp, "update_project", path="alpha", fields={"epics_remove": ["Billing"]})
        self.assertEqual([(e["name"], e["notes"]) for e in r["epics"]], [("Auth", "login")])
        # labels: add and remove, keeping the others
        err, task = self.call(mcp, "update_task", path="alpha/two", fields={"labels_add": ["ux", "bug"], "labels_remove": ["idea"]})
        self.assertFalse(err, task)
        self.assertEqual(task["labels"], ["bug", "ux"])
        self.assertTrue(self.call(mcp, "update_task", path="alpha/two", fields={"labels": ["a"], "labels_add": ["b"]})[0])

    def test_task_notes(self):
        self.plan()
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "one.md")
        with open(path, "a") as f:
            f.write("\n## Files\n\n- [Log](./log.md)\n")
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"notes_append": "Waiting on parts."})
        self.assertFalse(err, task)
        self.assertEqual(task["notes"], "- [x] a\n- [ ] b\n\nWaiting on parts.")
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"notes": "New plan.\n\n- [ ] c"})
        self.assertEqual(self.slurp(path), "---\nstatus: done\nmilestone: MVP\nextra: keep me\n---\n# One\n\nNew plan.\n\n- [ ] c\n\n"
                                           "## Files\n\n- [Log](./log.md)\n")
        self.assertEqual(([i["text"] for i in task["checklist"]], task["files"][0]["href"]), (["c"], "./log.md"))
        for bad in ({"notes": 3}, {"notes": "x", "checklist_set": [{"index": 1, "state": "done"}]}):
            self.assertTrue(self.call(mcp, "update_task", path="alpha/one", fields=bad)[0], bad)
        # notes may not hold a field's section heading or an open code fence: either would change how the file reads
        before = self.slurp(path)
        for bad in ({"notes": "x\n\n## Related\n\n- [One](./one.md)"}, {"notes_append": "## files\n\n- a.md"},
                    {"notes": "```\nno end"}, {"notes_append": "~~~sh\nls"}):
            err, r = self.call(mcp, "update_task", path="alpha/one", fields=bad)
            self.assertTrue(err, bad)
        self.assertEqual(self.slurp(path), before)
        # the same words below another level, or inside a closed code block, are just notes
        err, task = self.call(mcp, "update_task", path="alpha/one",
                              fields={"notes": "### Related\n\n```\n## Files\n```\n\n- [ ] c"})
        self.assertFalse(err, task)
        self.assertEqual((task["related"], task["files"][0]["href"]), ([], "./log.md"))
        # replacing the notes warns about the checklist items they leave out
        err, r = self.call(mcp, "update_task", path="alpha/one", fields={"notes": "Done thinking."}, dry_run=True)
        self.assertIn("warning: the new notes leave out 1 checklist item: c", r["changes"])
        # a repeated item counts each time; a kept item with another state is named too
        self.write({"alpha/tasks/list.md": "---\nstatus: backlog\n---\n# List\n\n- [ ] Test\n- [ ] Test\n- [x] Deploy\n"})
        err, r = self.call(mcp, "update_task", path="alpha/list", fields={"notes": "- [ ] Test\n- [ ] Deploy"}, dry_run=True)
        self.assertEqual([c for c in r["changes"] if c.startswith("warning")],
                         ["warning: the new notes leave out 1 checklist item: Test",
                          "warning: the new notes change the state of 1 checklist item: Deploy: done → open"])
        err, r = self.call(mcp, "update_task", path="alpha/list", fields={"notes_append": "More."}, dry_run=True)
        self.assertFalse([c for c in r["changes"] if c.startswith("warning")])
        # in a task without a title, a "# " line in the notes would become the title: refused; deeper headings are fine
        self.write({"alpha/tasks/plain.md": "---\nstatus: backlog\n---\nSome text\n",
                    "alpha/tasks/named.md": "---\ntitle: Named\nstatus: backlog\n---\nSome text\n"})
        for fields in ({"notes": "# Plan\n\nsteps"}, {"notes_append": "# Plan"}, {"title": "Plain", "notes": "# Plan"}):
            err, message = self.call(mcp, "update_task", path="alpha/plain", fields=fields)
            self.assertTrue(err, fields)
        self.assertIn("no title", message)
        err, task = self.call(mcp, "update_task", path="alpha/plain", fields={"notes": "## Plan\n\n```sh\n# a comment\n```"})
        self.assertEqual((err, task["title"]), (False, "plain"))
        err, task = self.call(mcp, "update_task", path="alpha/named", fields={"notes": "# Plan"})  # `title:` wins anyway
        self.assertEqual((err, task["title"]), (False, "Named"))

    def test_find_tasks_and_include(self):
        self.plan()
        self.write({"alpha/tasks/late.md": "---\nstatus: doing\ndue: 2026-01-10\nlabels: bug\n---\n# Late\n",
                    "beta/tasks/old.md": "---\nstatus: todo\ndue: 2026-02-01\n---\n# Old\n",
                    "beta/tasks/shipped.md": "---\nstatus: done\nfinished: 2026-12-01\n---\n# Shipped\n"})
        mcp = self.scoped()
        titles = lambda **a: [t["title"] for t in self.call(mcp, "find_tasks", **a)[1]["tasks"]]
        self.assertEqual(titles(kind=["open", "active"], due_before="2026-12-05", sort="due"), ["Late", "Old"])
        self.assertEqual(titles(project="beta", kind="open", due_before="2026-12-05"), ["Old"])
        self.assertEqual(titles(finished_since="2026-11-28"), ["Shipped"])
        self.assertEqual(titles(label="bug", project="alpha"), ["Late", "Two"])
        self.assertEqual(titles(milestone="MVP", kind="closed"), ["One"])
        err, r = self.call(mcp, "find_tasks", limit=2)
        self.assertEqual((r["count"], r["truncated"], len(r["tasks"])), (6, True, 2))
        self.assertEqual(r["tasks"][0]["project"], "alpha")
        self.assertIn("finished", r["tasks"][0])  # dates come in the list
        for bad in ({"kind": "late"}, {"due_before": "soon"}, {"limit": 0}, {"sort": "random"}, {"project": "nope"}):
            self.assertTrue(self.call(mcp, "find_tasks", **bad)[0], bad)
        # include: only the parts asked for
        err, p = self.call(mcp, "read_project", path="alpha", include=["milestones"])
        self.assertEqual(sorted(p), ["created", "file", "milestones", "parent", "path", "progress", "revision", "status", "title"])
        err, p = self.call(mcp, "read_project", include=["review"], today="2026-12-05")
        line = p["review"]["projects"][0]
        for key in ("motivation_importance", "motivation_confidence", "on_track", "traction", "next_milestone"):
            self.assertIn(key, line)
        self.assertTrue(self.call(mcp, "read_project", include=["everything"])[0])

    def test_update_task(self):
        self.plan()
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "one.md")
        err, task = self.call(mcp, "update_task", path="alpha/one",
                              fields={"status": "review", "due": "2026-12-24", "labels": ["bug"], "priority": "high"})
        self.assertFalse(err, task)
        self.assertEqual((task["status"], task["kind"], task["due"], task["labels"]), ("review", "active", "2026-12-24", ["bug"]))
        # moving to an active status stamps `started` (done -> review also reopens it: no `finished` to clear here)
        self.assertEqual(self.slurp(path), "---\nstatus: review\nmilestone: MVP\nextra: keep me\npriority: high\n"
                                           "labels: bug\ndue: 2026-12-24\nstarted: %s\n---\n# One\n\n- [x] a\n- [ ] b\n" % TODAY)
        # clearing removes the line and keeps the rest
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"milestone": None, "due": ""}, revision=task["revision"])
        self.assertFalse(err, task)
        self.assertNotIn("milestone", self.slurp(path))
        self.assertNotIn("due:", self.slurp(path))
        # the title, where the file keeps it; files, as a section
        err, task = self.call(mcp, "update_task", path="alpha/one", fields={"title": "One, renamed", "files": ["notes.md", "https://x.example/a"]})
        self.assertFalse(err, task)
        self.assertIn("---\n# One, renamed\n\n- [x] a\n- [ ] b\n\n## Files\n\n- [notes.md](notes.md)\n- [a](https://x.example/a)\n", self.slurp(path))
        self.assertEqual((task["title"], [f["href"] for f in task["files"]]), ("One, renamed", ["notes.md", "https://x.example/a"]))
        # the project's own rules are enforced, and nothing is written on a refusal
        before = self.slurp(path)
        for fields in ({"status": "todo"}, {"status": None}, {"priority": "urgent"}, {"due": "2026-13-40"}, {"due": "tomorrow"},
                       {"milestone": "Nope"}, {"labels": "a\nb"}, {"tags": ["x"]}, {"title": ""}, {"files": ["a b"]}, {}):
            self.assertTrue(self.call(mcp, "update_task", path="alpha/one", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/one", fields={"milestone": "Nope"})
        self.assertIn("MVP, Beta", message)
        self.assertEqual(self.slurp(path), before)
        # a stale revision is refused with a hint
        err, message = self.call(mcp, "update_task", path="alpha/one", fields={"status": "done"}, revision='"1-1"')
        self.assertTrue(err)
        self.assertEqual(message, "file changed since it was read. Read the file again to get its current revision, "
                                  "redo your change on that, and retry.")
        self.assertEqual(self.slurp(path), before)
        # only tasks
        for bad in ("alpha/README.md", "alpha/tasks/missing.md", "alpha/missing"):
            self.assertTrue(self.call(mcp, "update_task", path=bad, fields={"status": "done"})[0], bad)
        # scoped to another project: refused
        self.assertTrue(self.call(self.scoped("beta"), "update_task", path="alpha/one", fields={"status": "done"})[0])

    def test_project_priorities(self):
        self.plan()
        mcp = self.scoped()
        # no `task-priorities:` line: the default list, highest first
        self.assertEqual(self.call(mcp, "read_project", path="alpha")[1]["task_priorities"], ["high", "normal", "low"])
        # a task without a priority has none (empty), it is not "normal"
        self.assertEqual(self.call(mcp, "read_project", path="alpha")[1]["tasks"][0]["priority"], "")
        path = os.path.join(self.root, "alpha", "README.md")
        text = self.slurp(path)
        with open(path, "w") as f:
            f.write(text.replace("task-labels: bug, idea\n", "task-labels: bug, idea\ntask-priorities: urgent, high, medium, low, high\n"))
        # the project's own list, in order, without duplicates
        self.assertEqual(self.call(mcp, "read_project", path="alpha")[1]["task_priorities"], ["urgent", "high", "medium", "low"])
        task = os.path.join(self.root, "alpha", "tasks", "one.md")
        err, result = self.call(mcp, "update_task", path="alpha/one", fields={"priority": "urgent"})
        self.assertFalse(err, result)
        self.assertEqual(result["priority"], "urgent")
        self.assertIn("priority: urgent\n", self.slurp(task))
        # a value outside the project's list is refused, with the list in the hint, and nothing is written
        before = self.slurp(task)
        err, message = self.call(mcp, "update_task", path="alpha/one", fields={"priority": "normal"})
        self.assertTrue(err)
        self.assertIn("urgent, high, medium, low", message)
        self.assertEqual(self.slurp(task), before)
        # clearing means no priority
        err, result = self.call(mcp, "update_task", path="alpha/one", fields={"priority": None})
        self.assertFalse(err, result)
        self.assertEqual(result["priority"], "")
        self.assertNotIn("priority", self.slurp(task))
        # a task that already holds a value the list lacks is still reported as written, never rewritten
        with open(task, "w") as f:
            f.write("---\nstatus: backlog\npriority: normal\n---\n# One\n")
        listed = {t["title"]: t["priority"] for t in self.call(mcp, "read_project", path="alpha")[1]["tasks"]}
        self.assertEqual(listed["One"], "normal")
        # new tasks: no priority when the list lacks "normal", the line is left out
        err, created = self.call(mcp, "create_task", project="alpha", title="Fresh", fields={"priority": "medium"})
        self.assertFalse(err, created)
        self.assertIn("priority: medium\n", self.slurp(os.path.join(self.root, "alpha", "tasks", "fresh.md")))
        err, created = self.call(mcp, "create_task", project="alpha", title="Plain")
        self.assertFalse(err, created)
        self.assertNotIn("priority", self.slurp(os.path.join(self.root, "alpha", "tasks", "plain.md")))
        self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Bad", fields={"priority": "normal"})[0])

    def test_create_task(self):
        self.plan()
        mcp = self.scoped()
        err, task = self.call(mcp, "create_task", project="alpha", title="Write  docs [now]",
                              fields={"milestone": "Beta", "labels": ["idea"], "due": "2027-01-02", "checklist_add": ["Outline"]})
        self.assertFalse(err, task)
        self.assertEqual((task["path"], task["file"], task["status"], task["milestone"]),
                         ("alpha/write-docs-now", "alpha/tasks/write-docs-now.md", "backlog", "Beta"))
        text = self.slurp(os.path.join(self.root, "alpha", "tasks", "write-docs-now.md"))
        self.assertIn("---\nstatus: backlog\npriority: normal\ncreated: ", text)
        self.assertIn("labels: idea\nmilestone: Beta\ndue: 2027-01-02\n---\n\n# Write docs [now]\n\n- [ ] Outline\n", text)
        readme = self.slurp(os.path.join(self.root, "alpha", "README.md"))
        self.assertIn("- [One](tasks/one.md)\n- [Write docs now](./tasks/write-docs-now.md)\n", readme)
        self.assertTrue(readme.startswith("---\ntask-statuses-open: backlog"))
        # same title again gets a new name; folder tasks work and a chosen status is honoured
        err, again = self.call(mcp, "create_task", project="alpha", title="Write docs now", single_file=False, fields={"status": "doing"})
        self.assertEqual((again["path"], again["file"], again["status"]),
                         ("alpha/write-docs-now-2", "alpha/tasks/write-docs-now-2/README.md", "doing"))
        self.assertIn("(./tasks/write-docs-now-2/README.md)", self.slurp(os.path.join(self.root, "alpha", "README.md")))
        # a dry run shows the file and writes nothing; invalid input creates nothing
        count = len(os.listdir(os.path.join(self.root, "alpha", "tasks")))
        err, dry = self.call(mcp, "create_task", project="alpha", title="Maybe", dry_run=True)
        self.assertEqual((dry["dry_run"], dry["path"]), (True, "alpha/maybe"))
        self.assertIn("# Maybe\n", dry["content"])
        for bad in ({"title": "  "}, {"title": "x", "fields": {"status": "todo"}}, {"title": "x", "fields": {"milestone": "Nope"}},
                    {"title": "x", "single_file": "yes"}, {"title": "x", "fields": {"title": "y"}}, {"title": "x", "fields": []}):
            self.assertTrue(self.call(mcp, "create_task", project="alpha", **bad)[0], bad)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "alpha", "tasks"))), count)
        self.assertTrue(self.call(mcp, "create_task", project="", title="Root task")[0])  # the root has no tasks here
        # an unlisted folder without a tasks/ folder is not a project; a listed one without README or tasks/ gets both
        os.makedirs(os.path.join(self.root, "gamma"))
        self.assertTrue(self.call(self.scoped(), "create_task", project="gamma", title="First")[0])
        self.write({"README.md": "# WS\n\n## Projects\n\n- [Gamma](./gamma/)\n"})
        mcp = self.scoped()
        err, first = self.call(mcp, "create_task", project="gamma", title="First")
        self.assertFalse(err, first)
        self.assertEqual(first["status"], "todo")
        self.assertIn("## Tasks\n\n- [First](./tasks/first.md)\n", self.slurp(os.path.join(self.root, "gamma", "README.md")))
        # the project filter applies
        self.assertTrue(self.call(self.scoped("beta"), "create_task", project="gamma", title="Nope")[0])

    def test_delete_task(self):
        self.plan()
        self.write({"alpha/files/three/scan.txt": "x", "alpha/tasks/four.md": "---\nstatus: backlog\nblocked-by: three\n---\n# Four\n"})
        readme = os.path.join(self.root, "alpha", "README.md")
        text = self.slurp(readme)
        with open(readme, "w") as f:
            f.write(text + "- [Two](./tasks/two/README.md)\n- [Three](tasks/three.md)\n")
        mcp = self.scoped()
        # a dry run says what goes, and which tasks still name it
        err, r = self.call(mcp, "delete_task", path="alpha/three", dry_run=True)
        self.assertFalse(err, r)
        self.assertEqual((r["files"], r["unlisted"], r["referenced_by"]),
                         (["alpha/tasks/three.md", "alpha/files/three/scan.txt"], True, ["alpha/four"]))
        self.assertTrue(os.path.exists(os.path.join(self.root, "alpha", "tasks", "three.md")))
        err, r = self.call(mcp, "delete_task", path="alpha/three")
        self.assertFalse(err, r)
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "tasks", "three.md")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "files", "three")))
        # soft: both went to the trash, where they can be moved back
        stamp = r["trash"][0].split("/")[1]
        self.assertEqual(r["trash"], ["_trash/%s/alpha/tasks/three.md" % stamp, "_trash/%s/alpha/files/three" % stamp])
        self.assertIn("# Three", self.slurp(os.path.join(self.root, "_trash", stamp, "alpha", "tasks", "three.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "_trash", stamp, "alpha", "files", "three", "scan.txt")))
        self.assertNotIn("three", self.slurp(readme))
        self.assertEqual(self.call(mcp, "read_task", path="alpha/four")[1]["missing_relations"], ["three"])
        # a folder task goes with its folder
        err, r = self.call(mcp, "delete_task", path="alpha/two")
        self.assertFalse(err, r)
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "tasks", "two")))
        self.assertEqual(self.slurp(readme).split("## Tasks")[1], "\n\n- [One](tasks/one.md)\n")
        # a stale revision and unknown tasks are refused
        self.assertTrue(self.call(mcp, "delete_task", path="alpha/one", revision='"1-1"')[0])
        self.assertTrue(self.call(mcp, "delete_task", path="alpha/nope")[0])
        self.assertTrue(os.path.exists(os.path.join(self.root, "alpha", "tasks", "one.md")))

    def test_create_update_delete_project(self):
        self.plan()
        mcp = self.scoped()
        alpha_readme = os.path.join(self.root, "alpha", "README.md")
        # created in its folder and listed by the nearest project above it
        err, p = self.call(mcp, "create_project", path="alpha/api", title="Alpha API",
                           fields={"task_labels": ["rest"], "motivation_importance": 3})
        self.assertFalse(err, p)
        self.assertEqual((p["path"], p["parent"], p["title"], p["task_labels"], p["motivation_importance"]),
                         ("alpha/api", "alpha", "Alpha API", ["rest"], 3))
        self.assertEqual(self.slurp(os.path.join(self.root, "alpha", "api", "README.md")),
                         "---\ncreated: %s\ntask-labels: rest\nmotivation-importance: 3\n---\n\n# Alpha API\n\n## Tasks\n" % TODAY)
        self.assertTrue(os.path.isdir(os.path.join(self.root, "alpha", "api", "tasks")))
        self.assertIn("## Projects\n\n- [Alpha API](./api/)\n", self.slurp(alpha_readme))
        for bad in ({"path": "alpha/api", "title": "Again"}, {"path": "", "title": "Root"}, {"path": "x", "title": " "},
                    {"path": "alpha/tasks/x", "title": "X"}, {"path": "y", "title": "Y", "fields": {"projects": ["alpha"]}},
                    {"path": "y", "title": "Y", "fields": {"task_efforts": ["M=20"]}}, {"path": "../y", "title": "Y"}):
            self.assertTrue(self.call(mcp, "create_project", **bad)[0], bad)
        err, dry = self.call(mcp, "create_project", path="gamma", title="Gamma", dry_run=True)
        self.assertEqual((dry["dry_run"], dry["parent"]), (True, ""))
        self.assertFalse(os.path.exists(os.path.join(self.root, "gamma")))
        err, gamma = self.call(mcp, "create_project", path="gamma", title="Gamma")
        self.assertFalse(err, gamma)
        self.assertEqual(self.slurp(os.path.join(self.root, "README.md")), "# Taski\n\n## Projects\n\n- [Gamma](./gamma/)\n")
        # a project listed by another moves: off its old list, onto the new one
        err, r = self.call(mcp, "update_project", path="beta", fields={"projects": ["alpha/api"]})
        self.assertFalse(err, r)
        self.assertEqual(r["changes"], ["projects: listed alpha/api", "alpha: took off alpha/api"])
        self.assertNotIn("api", self.slurp(alpha_readme))
        self.assertIn("- [Alpha API](../alpha/api/)", self.slurp(os.path.join(self.root, "beta", "README.md")))
        self.assertEqual(self.tree(self.call(mcp, "read_project")[1]["projects"])["alpha/api"], "beta")
        # one taken off that sits in a nested folder is listed at the root, so it stays a project
        err, r = self.call(mcp, "update_project", path="beta", fields={"projects": []})
        self.assertFalse(err, r)
        self.assertIn("- [Alpha API](./alpha/api/)", self.slurp(os.path.join(self.root, "README.md")))
        self.assertEqual(self.call(mcp, "read_project", path="alpha/api")[1]["parent"], "")
        for fields in ({"projects": ["alpha/api"]}, {"projects": ["nope"]}):
            self.assertTrue(self.call(mcp, "update_project", path="alpha/api", fields=fields)[0], fields)
        self.call(mcp, "update_project", path="alpha", fields={"projects": ["alpha/api"]})
        self.assertTrue(self.call(mcp, "update_project", path="alpha/api", fields={"projects": ["alpha"]})[0], "a cycle")
        # the status lists, in place
        err, r = self.call(mcp, "update_project", path="alpha", fields={"task_statuses_open": ["backlog", "doing", "review", "testing"]})
        self.assertFalse(err, r)
        text = self.slurp(alpha_readme)
        self.assertIn("---\ntask-statuses-open: backlog, doing, review, testing\ntask-statuses-closed: done\n", text)
        err, r = self.call(mcp, "update_project", path="alpha", fields={"task_statuses_open": ["doing", "review"]}, dry_run=True)
        self.assertIn("warning: tasks still use backlog", r["changes"][-1])
        for fields in ({"task_statuses_closed": ["doing"]}, {"task_efforts": ["XL=13"]}, {"status": "gone"},
                       {"motivation_importance": 0}, {"created": "soon"}, {"title": ""}, {"files": "x.md"}):
            self.assertTrue(self.call(mcp, "update_project", path="alpha", fields=fields)[0], fields)
        # the title, files and epics with notes, each where the file keeps them; the root too
        err, r = self.call(mcp, "update_project", path="alpha", fields={
            "title": "Alpha!", "files": ["docs/spec.md"], "epics": [{"name": "Auth", "notes": "login and tokens"}, "Billing"],
            "task_efforts": ["XS=1", {"name": "L", "points": 5}]})
        self.assertFalse(err, r)
        text = self.slurp(alpha_readme)
        self.assertIn("task-efforts: XS=1, L=5\nepics: Auth, Billing\n---\n# Alpha!\n", text)
        self.assertIn("## Files\n\n- [spec.md](docs/spec.md)\n", text)
        self.assertIn("## Epics\n\n- Auth: login and tokens\n", text)
        self.assertEqual(([e["notes"] for e in r["epics"]], r["files"]), (["login and tokens", ""], [{"href": "docs/spec.md", "text": "spec.md"}]))
        err, root = self.call(mcp, "update_project", path="", fields={"title": "Workspace"})
        self.assertFalse(err, root)
        self.assertTrue(self.slurp(os.path.join(self.root, "README.md")).startswith("# Workspace\n"))
        # delete: refused while projects are below it or inside its folder; a dry run first
        err, message = self.call(mcp, "delete_project", path="alpha")
        self.assertIn("alpha/api", message)
        err, r = self.call(mcp, "delete_project", path="alpha/api", dry_run=True)
        self.assertEqual((r["files"], r["unlisted_from"]), (["alpha/api/README.md"], ["alpha/README.md"]))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "alpha", "api")))
        err, r = self.call(mcp, "delete_project", path="alpha/api")
        self.assertFalse(err, r)
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "api")))
        # soft: the folder is in the trash, by time and its old path, and the trash is never a project
        self.assertRegex(r["trash"], r"^_trash/\d{4}-\d{2}-\d{2}T\d{6}Z/alpha/api$")
        self.assertEqual(self.slurp(os.path.join(self.root, *r["trash"].split("/"), "README.md"))[:4], "---\n")
        self.assertNotIn("_trash", server.Workspace(self.root).project_parents())
        self.assertNotIn("api", self.slurp(alpha_readme))
        for bad in ("", "nope", "alpha/api"):
            self.assertTrue(self.call(mcp, "delete_project", path=bad)[0], bad)
        err, r = self.call(mcp, "delete_project", path="gamma")
        self.assertFalse(err, r)
        self.assertNotIn("gamma", self.slurp(os.path.join(self.root, "README.md")))
        # inside a --project scope the scope's own folder cannot go
        self.assertTrue(self.call(self.scoped("alpha"), "delete_project", path="alpha")[0])

    def relations_plan(self):
        """alpha: a, b, c, d; beta: x. a is blocked by b (written on b), c is blocked by a, d relates to x."""
        self.write({
            "alpha/README.md": "---\ntask-statuses-open: todo, doing\ntask-statuses-closed: done\n---\n# Alpha\n\n## Tasks\n\n",
            "alpha/tasks/a.md": "---\nstatus: todo\n---\n# A\n",
            "alpha/tasks/b.md": "---\nstatus: doing\nblocks: a\n---\n# B\n",
            "alpha/tasks/c/README.md": "---\nstatus: todo\nblocked-by: a, gone\n---\n# C\n",
            "alpha/tasks/d.md": "---\nstatus: done\nrelated: beta/x\n---\n# D\n",
            "beta/tasks/x.md": "---\nstatus: todo\nblocks: alpha/d\n---\n# X\n",
        })

    def test_relations_are_read_from_both_sides(self):
        self.relations_plan()
        mcp = self.scoped()
        tasks = {t: self.call(mcp, "read_task", path="alpha/" + t)[1] for t in "abcd"}
        names = lambda t, kind: [(r["path"], r["written_here"], r["closed"]) for r in tasks[t][kind]]
        self.assertEqual(names("a", "blocked_by"), [("alpha/b", False, False)])
        self.assertEqual(names("a", "blocks"), [("alpha/c", False, False)])
        self.assertEqual(names("b", "blocks"), [("alpha/a", True, False)])
        self.assertEqual(names("c", "blocked_by"), [("alpha/a", True, False)])
        self.assertEqual(tasks["c"]["missing_relations"], ["gone"])
        self.assertEqual(names("d", "related"), [("beta/x", True, False)])
        self.assertEqual({s: t["blocked"] for s, t in tasks.items()}, {"a": True, "b": False, "c": True, "d": True})  # d: x blocks it
        self.assertNotIn("_own", tasks["a"])
        listed = {t["path"]: t for t in self.call(mcp, "read_project", path="alpha")[1]["tasks"]}
        self.assertEqual((listed["alpha/a"]["blocked_by"], listed["alpha/a"]["blocks"]), (["alpha/b"], ["alpha/c"]))
        self.assertEqual(self.call(mcp, "read_project", path="alpha")[1]["progress"]["blocked"], 2)
        # the other project sees the inverse of a relation written in alpha
        x = self.call(mcp, "read_task", path="beta/x")[1]
        self.assertEqual([(r["path"], r["written_here"]) for r in x["related"]], [("alpha/d", False)])
        # a closed blocker no longer blocks
        self.call(mcp, "update_task", path="alpha/b", fields={"status": "done"})
        self.assertFalse(self.call(mcp, "read_task", path="alpha/a")[1]["blocked"])

    def test_update_task_relations(self):
        self.relations_plan()
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "a.md")
        err, task = self.call(mcp, "update_task", path="alpha/a", fields={"related": ["d", "beta/x"], "blocks": "c", "status": "doing"})
        self.assertFalse(err, task)
        self.assertEqual(self.slurp(path), "---\nstatus: doing\nstarted: %s\nblocks: c\nrelated: d, beta/x\n---\n# A\n" % TODAY)
        self.assertEqual([r["path"] for r in task["related"]], ["alpha/d", "beta/x"])
        self.assertEqual([(r["path"], r["written_here"]) for r in task["blocked_by"]], [("alpha/b", False)])
        self.assertTrue(task["blocked"])
        # task paths and file paths work too, and are stored as names; clearing removes the line, other sides stay
        err, task = self.call(mcp, "update_task", path="alpha/a", fields={"blocked_by": ["alpha/tasks/d.md"], "related": None})
        self.assertFalse(err, task)
        self.assertEqual(self.slurp(path), "---\nstatus: doing\nstarted: %s\nblocks: c\nblocked-by: d\n---\n# A\n" % TODAY)
        self.assertEqual([r["path"] for r in task["blocked_by"]], ["alpha/d", "alpha/b"])  # d here, b written on b
        # refusals write nothing
        before = self.slurp(path)
        bad = [{"blocked_by": ["nope"]}, {"blocks": ["a"]}, {"related": ["beta/nope"]}, {"related": "a\nb"},
               {"blocked_by": ["c"]},          # c is blocked by a: a cycle
               {"blocks": ["b"]},              # b already blocks a
               {"blocks": ["d"], "blocked_by": ["d"]}]
        for fields in bad:
            self.assertTrue(self.call(mcp, "update_task", path="alpha/a", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/a", fields={"blocked_by": ["nope"]})
        self.assertIn("Tasks here:", message)
        err, message = self.call(mcp, "update_task", path="alpha/a", fields={"blocks": None, "blocked_by": ["c"]})
        self.assertIn("cannot also block", message)
        self.assertEqual(self.slurp(path), before)
        # a stale dangling name in the file does not stop unrelated edits
        err, task = self.call(mcp, "update_task", path="alpha/c", fields={"status": "doing", "related": ["d"]})
        self.assertFalse(err, task)
        self.assertEqual(task["missing_relations"], ["gone"])

    def test_create_task_with_relations(self):
        self.relations_plan()
        mcp = self.scoped()
        err, task = self.call(mcp, "create_task", project="alpha", title="New one", fields={"blocked_by": ["a"], "related": ["beta/x"]})
        self.assertFalse(err, task)
        text = self.slurp(os.path.join(self.root, "alpha", "tasks", "new-one.md"))
        self.assertIn("status: todo\npriority: normal", text)
        self.assertIn("blocked-by: a\nrelated: beta/x\n---", text)
        self.assertEqual((task["path"], task["blocked"], [r["path"] for r in task["blocked_by"]]), ("alpha/new-one", True, ["alpha/a"]))
        a = self.call(mcp, "read_task", path="alpha/a")[1]
        self.assertEqual(sorted(r["path"] for r in a["blocks"]), ["alpha/c", "alpha/new-one"])
        count = len(os.listdir(os.path.join(self.root, "alpha", "tasks")))
        for bad in ({"blocked_by": ["nope"]}, {"blocks": ["b"], "blocked_by": ["b"]}):
            self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Never", fields=bad)[0], bad)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "alpha", "tasks"))), count)
        # inside a --project scope other projects are invisible, so their tasks cannot be named
        self.assertTrue(self.call(self.scoped("alpha"), "create_task", project="alpha", title="Scoped", fields={"related": ["beta/x"]})[0])

    def test_handshake_and_tool_list(self):
        mcp = self.scoped()
        result = self.rpc(mcp, "initialize", {"protocolVersion": "2024-11-05"})["result"]
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertIn("tools", result["capabilities"])
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in self.rpc(mcp, "tools/list")["result"]["tools"]]
        self.assertIn("write_file", names)
        self.assertEqual(self.rpc(mcp, "nope")["error"]["code"], -32601)
        self.assertEqual(self.rpc(mcp, "tools/call", {"name": "rm_rf"})["error"]["code"], -32602)

    def test_read_write_with_revisions(self):
        mcp = self.scoped()
        err, made = self.call(mcp, "write_file", path="alpha/tasks/a.md", content="one")
        self.assertFalse(err)
        self.assertTrue(made["created"])
        self.assertTrue(self.call(mcp, "write_file", path="alpha/tasks/a.md", content="again")[0], "create must not overwrite")
        err, read = self.call(mcp, "read_file", path="alpha/tasks/a.md")
        self.assertEqual((read["content"], read["revision"]), ("one", made["revision"]))
        err, updated = self.call(mcp, "write_file", path="alpha/tasks/a.md", content="two", revision=read["revision"])
        self.assertFalse(err)
        self.assertTrue(self.call(mcp, "write_file", path="alpha/tasks/a.md", content="x", revision=read["revision"])[0], "stale")
        self.assertTrue(self.call(mcp, "write_file", path="alpha/x.html", content="<b>")[0])
        self.assertTrue(self.call(mcp, "read_file", path="alpha/nope.md")[0])
        self.assertTrue(self.call(mcp, "delete_file", path="alpha/tasks/a.md", revision=read["revision"])[0], "stale")
        err, gone = self.call(mcp, "delete_file", path="alpha/tasks/a.md", revision=updated["revision"])
        self.assertFalse(err, gone)
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "tasks", "a.md")))
        self.assertEqual(self.slurp(os.path.join(self.root, *gone["trash"].split("/"))), "two")  # soft: in the trash

    def test_project_limit(self):
        mcp = self.scoped("alpha")
        _, root = self.call(mcp, "read_project")
        self.assertEqual(self.tree(root["projects"]), {"alpha": ""})
        _, root = self.call(mcp, "list_files", path="")
        self.assertEqual({e["name"] for e in root["entries"]}, {"alpha", "AGENTS.md"})

        self.assertEqual(self.call(mcp, "read_file", path="AGENTS.md")[1]["content"], "rules")
        self.assertFalse(self.call(mcp, "read_file", path="alpha/README.md")[0])
        for path in ("beta/README.md", "alpha/to-beta/README.md", "alpha/../beta/README.md"):
            self.assertTrue(self.call(mcp, "read_file", path=path)[0], path)
        self.assertTrue(self.call(mcp, "list_files", path="beta")[0])
        # root files are read-only, no new projects, no moving across projects
        self.assertTrue(self.call(mcp, "write_file", path="AGENTS.md", content="x", revision="r")[0])
        self.assertTrue(self.call(mcp, "write_file", path="new.md", content="x")[0])
        self.assertTrue(self.call(mcp, "make_folder", path="gamma")[0])
        self.assertTrue(self.call(mcp, "move_file", path="alpha/README.md", to="beta/README2.md")[0])
        self.assertTrue(self.call(mcp, "move_file", path="alpha", to="alpha2")[0])
        self.assertTrue(self.call(mcp, "delete_file", path="AGENTS.md")[0])
        self.assertFalse(self.call(mcp, "make_folder", path="alpha/files")[0])
        self.assertEqual(sorted(os.listdir(self.root)), ["AGENTS.md", "alpha", "beta"])

    def test_stdio(self):
        import io
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        stdin = io.StringIO("\n".join(json.dumps(m) for m in lines) + "\nnot json\n")
        stdout = io.StringIO()
        server.serve_stdio(self.scoped(), stdin, stdout)
        replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, None])
        self.assertEqual(replies[2]["error"]["code"], -32700)

    def test_http_endpoint(self):
        httpd = server.make_server(self.root, port=0, quiet=True, projects=["alpha", "beta"])
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]

        def post(route, message, headers=None):
            req = Request(base + route, data=json.dumps(message).encode(), method="POST", headers=headers or {})
            try:
                with urlopen(req) as res:
                    body = res.read().decode()
                    return res.status, json.loads(body) if body else None
            except HTTPError as e:
                return e.code, e.read().decode()

        read = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "beta/README.md"}}}
        status, reply = post("/mcp", read)
        self.assertEqual(status, 200)
        self.assertFalse(reply["result"]["isError"])
        # /mcp/PROJECT narrows further
        status, reply = post("/mcp/alpha", read)
        self.assertEqual(status, 200)
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(post("/mcp/gamma", read)[0], 403)
        self.assertEqual(post("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        # other sites and rebound host names are refused
        self.assertEqual(post("/mcp", read, {"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(post("/mcp", read, {"Host": "evil.example"})[0], 403)
        # a Host name is accepted only when allowed with --allow-host
        self.assertEqual(post("/mcp", read, {"Host": "taski.lan"})[0], 403)
        lan = server.make_server(self.root, port=0, quiet=True, allow_hosts=["taski.lan"])
        threading.Thread(target=lan.serve_forever, daemon=True).start()
        self.addCleanup(lan.server_close)
        self.addCleanup(lan.shutdown)
        lan_url = "/mcp"
        req = Request("http://127.0.0.1:%d%s" % (lan.server_address[1], lan_url), data=json.dumps(read).encode(),
                      method="POST", headers={"Host": "taski.lan"})
        with urlopen(req) as res:
            self.assertEqual(res.status, 200)
        with self.assertRaises(HTTPError) as ctx:
            urlopen(base + "/mcp")  # GET without Accept: text/event-stream
        self.assertEqual(ctx.exception.code, 406)
        # a project limit set with --project applies to the shared endpoint
        limited = server.make_server(self.root, port=0, quiet=True, projects=["alpha"])
        threading.Thread(target=limited.serve_forever, daemon=True).start()
        self.addCleanup(limited.server_close)
        self.addCleanup(limited.shutdown)
        base = "http://127.0.0.1:%d" % limited.server_address[1]
        self.assertTrue(post("/mcp", read)[1]["result"]["isError"])
        self.assertEqual(post("/mcp/beta", read)[0], 403)
        # the browser API is limited the same way
        with urlopen(base + "/api/list?path=") as res:
            self.assertEqual({e["name"] for e in json.loads(res.read())["entries"]}, {"alpha", "AGENTS.md"})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(base + "/api/files?path=beta/README.md")
        self.assertEqual(ctx.exception.code, 403)
        put = Request(base + "/api/files?path=beta/x.md", data=b"x", method="PUT", headers={"X-Taski": "1"})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(put)
        self.assertEqual(ctx.exception.code, 403)


class SubProjectLinksTest(unittest.TestCase):
    """Sub-projects listed in a project README (`## Projects`), in any folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        files = {
            "AGENTS.md": "rules",
            "README.md": "# WS\n\n## Projects\n\n- [Workshop](./workshop/)\n",
            "workshop/README.md": "---\nmilestones: v1\nepics: Build\n---\n# Workshop\n\n## Projects\n\n"
                                  "Sub-projects, see [the old task](./tasks/bench.md):\n\n"
                                  "- [RC airplane](./rc-airplane/README.md)\n- [Boat](../hobby/boat/)\n"
                                  "- [Shop](https://example.com/shop/)\n\n## Tasks\n\n- [Bench](tasks/bench.md)\n",
            "workshop/notes.md": "parent's notes",
            "workshop/tasks/bench.md": "---\nstatus: todo\nmilestone: v1\n---\n# Bench\n",
            "workshop/rc-airplane/README.md": "---\nmilestones: maiden\n---\n# RC airplane\n\n"
                                              "## Projects\n\n- [ESC](/workshop/rc-airplane/esc/)\n",
            "workshop/rc-airplane/tasks/esc-setup.md": "---\nstatus: done\nmilestone: v1\nepic: Build\n---\n# ESC setup\n",
            "workshop/rc-airplane/tasks/wing/README.md": "---\nstatus: todo\n---\n# Wing\n",
            "workshop/rc-airplane/esc/README.md": "# ESC\n",
            "workshop/rc-airplane/esc/tasks/solder.md": "---\nstatus: todo\nmilestone: maiden\n"
                                                        "blocked-by: workshop/rc-airplane/esc-setup\n---\n# Solder\n",
            "workshop/stray/README.md": "# Not listed anywhere\n",
            "workshop/stray/tasks/x.md": "# X\n",
            "hobby/boat/README.md": "# Boat\n",
            "hobby/boat/tasks/hull.md": "---\nstatus: todo\nmilestone: v1\nrelated: bench\n---\n# Hull\n",
            "other/README.md": "# Other\n",
            "other/tasks/o.md": "# O\n",
        }
        for rel, text in files.items():
            full = os.path.join(self.root, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)
        self.next_id = 0

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def call(self, mcp, tool, **args):
        self.next_id += 1
        reply = mcp.handle({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        text = reply["result"]["content"][0]["text"]
        return reply["result"]["isError"], (text if reply["result"]["isError"] else json.loads(text))

    def slurp(self, rel):
        with open(os.path.join(self.root, *rel.split("/"))) as f:
            return f.read()

    def test_list_and_get(self):
        mcp = server.McpServer(server.Workspace(self.root))
        err, root = self.call(mcp, "read_project")
        self.assertFalse(err, root)
        # listed sub-projects wherever they are (relative, `../`, root-absolute); a folder that is only nested is not one,
        # nor an unlisted top-level one without a tasks/ folder (hobby)
        self.assertEqual(McpTest.tree(root["projects"]), {
            "hobby/boat": "workshop", "other": "", "workshop": "",
            "workshop/rc-airplane": "workshop", "workshop/rc-airplane/esc": "workshop/rc-airplane"})
        err, project = self.call(mcp, "read_project", path="workshop")
        self.assertFalse(err, project)
        self.assertEqual([(s["path"], s["progress"]["tasks"], s["progress"]["done"]) for s in project["projects"]],
                         [("hobby/boat", 1, 0), ("workshop/rc-airplane", 2, 1)])
        self.assertEqual(project["progress"]["tasks"], 1)  # its own tasks/ only, never a nested sub-project's
        v1 = {m["name"]: m for m in project["milestones"]}["v1"]["progress"]
        self.assertEqual((v1["tasks"], v1["done"], v1["from_sub_projects"]), (3, 1, 2))
        err, esc = self.call(mcp, "read_project", path="workshop/rc-airplane/esc")
        self.assertEqual(esc["parent"], "workshop/rc-airplane")
        self.assertEqual(sorted((m["name"], m.get("inherited_from")) for m in esc["milestones"]),
                         [("maiden", "workshop/rc-airplane"), ("v1", "workshop")])
        self.assertTrue(self.call(mcp, "read_project", path="workshop/stray")[0])

    def test_parent_field_is_not_read_and_cycles_are_ignored(self):
        with open(os.path.join(self.root, "hobby", "boat", "README.md"), "w") as f:
            f.write("---\nparent: other\n---\n# Boat\n")
        with open(os.path.join(self.root, "workshop", "rc-airplane", "esc", "README.md"), "w") as f:
            f.write("# ESC\n\n## Projects\n\n- [Up](../)\n")
        parents = server.Workspace(self.root).project_parents()
        self.assertEqual(parents["hobby/boat"], "workshop")  # the list decides; a README's own `parent:` is not read
        self.assertEqual((parents["workshop/rc-airplane"], parents["workshop/rc-airplane/esc"]), ("workshop", "workshop/rc-airplane"))

    def test_tasks(self):
        mcp = server.McpServer(server.Workspace(self.root))
        titles = lambda path: sorted(t["title"] for t in self.call(mcp, "read_project", path=path)[1]["tasks"])
        self.assertEqual(titles("workshop"), ["Bench"])
        self.assertEqual(titles("workshop/rc-airplane"), ["ESC setup", "Wing"])
        # relations across nested projects resolve on both sides
        err, solder = self.call(mcp, "read_task", path="workshop/rc-airplane/esc/solder")
        self.assertFalse(err, solder)
        self.assertEqual((solder["blocked"], [r["path"] for r in solder["blocked_by"]], solder["missing_relations"]),
                         (False, ["workshop/rc-airplane/esc-setup"], []))
        err, hull = self.call(mcp, "read_task", path="hobby/boat/hull")
        self.assertEqual(hull["missing_relations"], ["bench"])  # a bare name is this project's own
        # create and update in a nested project; a relation is written as project-path/name
        err, made = self.call(mcp, "create_task", project="workshop/rc-airplane", title="Prop",
                              fields={"milestone": "v1", "blocked_by": ["wing", "workshop/rc-airplane/esc/solder"]})
        self.assertFalse(err, made)
        self.assertEqual((made["path"], made["file"]), ("workshop/rc-airplane/prop", "workshop/rc-airplane/tasks/prop.md"))
        self.assertIn("blocked-by: wing, workshop/rc-airplane/esc/solder\n", self.slurp(made["file"]))
        self.assertIn("- [Prop](./tasks/prop.md)", self.slurp("workshop/rc-airplane/README.md"))
        err, task = self.call(mcp, "update_task", path="workshop/rc-airplane/esc/solder",
                              fields={"status": "done", "related": ["hobby/boat/hull"]})
        self.assertFalse(err, task)
        self.assertEqual(task["related"][0]["path"], "hobby/boat/hull")
        err, message = self.call(mcp, "update_task", path="workshop/rc-airplane/wing", fields={"blocked_by": ["prop"]})
        self.assertTrue(err)  # prop is already blocked by wing
        err, wing = self.call(mcp, "update_task", path="workshop/rc-airplane/wing", fields={"checklist_add": ["Cut ribs"]})
        self.assertFalse(err, wing)
        for bad in ("workshop/stray/x", "workshop/rc-airplane/esc"):
            self.assertTrue(self.call(mcp, "update_task", path=bad, fields={"status": "todo"})[0], bad)

    def test_engine_tools(self):
        mcp = server.McpServer(server.Workspace(self.root))
        err, project = self.call(mcp, "read_project", path="workshop/rc-airplane", review=True, today="2026-12-13")
        self.assertFalse(err, project)
        self.assertEqual((project["path"], project["review"]["today"]), ("workshop/rc-airplane", "2026-12-13"))
        err, root = self.call(mcp, "read_project", review=True, today="2026-12-13")
        self.assertFalse(err, root)
        self.assertIn("workshop/rc-airplane/esc", [p["path"] for p in root["review"]["projects"]])
        err, dry = self.call(mcp, "update_project", path="workshop/rc-airplane", fields={"motivation_importance": 4}, dry_run=True)
        self.assertFalse(err, dry)
        err, dry = self.call(mcp, "update_project", path="workshop/rc-airplane", fields={"milestones": ["maiden (2027-01-10)"]}, dry_run=True)
        self.assertEqual(dry["changes"], ["milestones: maiden (2027-01-10)"])

    def test_scope(self):
        ws = server.Workspace(self.root)
        self.assertEqual(ws.narrowed("workshop").projects,
                         ("workshop", "hobby/boat", "workshop/rc-airplane", "workshop/rc-airplane/esc"))
        sub = ws.narrowed("workshop/rc-airplane")
        self.assertEqual(sub.projects, ("workshop/rc-airplane", "workshop/rc-airplane/esc"))
        with self.assertRaises(server.ApiError):
            ws.narrowed("workshop/stray")
        with self.assertRaises(server.ApiError):
            sub.narrowed("workshop")  # not allowed: a narrowed sub-project cannot widen to its parent
        mcp = server.McpServer(sub)
        err, root = self.call(mcp, "read_project")
        self.assertEqual(McpTest.tree(root["projects"]), {"workshop/rc-airplane": "", "workshop/rc-airplane/esc": "workshop/rc-airplane"})
        # the way to the sub-project is listed, but not the parent's other files
        err, root = self.call(mcp, "list_files")
        self.assertEqual([e["name"] for e in root["entries"]], ["AGENTS.md", "README.md", "workshop"])
        err, folder = self.call(mcp, "list_files", path="workshop")
        self.assertEqual([e["name"] for e in folder["entries"]], ["rc-airplane"])
        for path in ("workshop/notes.md", "workshop/README.md", "workshop/tasks/bench.md", "hobby/boat/README.md"):
            self.assertTrue(self.call(mcp, "read_file", path=path)[0], path)
        self.assertFalse(self.call(mcp, "read_file", path="workshop/rc-airplane/README.md")[0])
        self.assertTrue(self.call(mcp, "write_file", path="workshop/new.md", content="x")[0])
        self.assertTrue(self.call(mcp, "make_folder", path="workshop/rc-airplane/esc")[0])  # a project folder itself
        self.assertTrue(self.call(mcp, "move_file", path="workshop/rc-airplane/esc", to="workshop/rc-airplane/x")[0])
        self.assertFalse(self.call(mcp, "write_file", path="workshop/rc-airplane/esc/notes.md", content="x")[0])
        self.assertTrue(self.call(mcp, "read_project", path="workshop")[0])
        err, solder = self.call(mcp, "read_task", path="workshop/rc-airplane/esc/solder")
        self.assertEqual(solder["blocked_by"][0]["path"], "workshop/rc-airplane/esc-setup")
        # a symlink inside the sub-project that points at the parent's files stays out
        os.symlink(os.path.join(self.root, "workshop", "tasks"), os.path.join(self.root, "workshop", "rc-airplane", "up"))
        self.assertTrue(self.call(mcp, "read_file", path="workshop/rc-airplane/up/bench.md")[0])
        # a parent narrowed through the endpoint reaches a listed sub-project in another folder
        err, boat = self.call(server.McpServer(ws.narrowed("workshop")), "read_project", path="hobby/boat")
        self.assertFalse(err, boat)
        # events of nested projects reach a subscription limited to the parent
        self.assertTrue(server.event_matches({"projects": ("workshop",), "filters": {}}, {"project": "workshop/rc-airplane"}))
        self.assertFalse(server.event_matches({"projects": ("workshop/rc-airplane",), "filters": {}}, {"project": "workshop"}))

    def test_cli_project_paths(self):
        with self.assertRaises(SystemExit):
            server.main(["--root", self.root, "--project", "workshop/stray", "--mcp"])


class ListFilesTest(unittest.TestCase):
    """list_files with times and hashes: what a client needs to catch up after it was away."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        files = {
            "AGENTS.md": "rules",
            "alpha/README.md": "# alpha\n",
            "alpha/notes.md": "notes",
            "alpha/tasks/one.md": "---\nstatus: todo\n---\n# One\n",
            "alpha/tasks/two/README.md": "# Two\n",
            "alpha/tasks/two/log.md": "log",
            "alpha/.hidden/secret.md": "no",
            "beta/README.md": "# beta\n",
        }
        for rel, text in files.items():
            full = os.path.join(self.root, *rel.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)
        os.symlink(os.path.join(self.root, "beta"), os.path.join(self.root, "alpha", "to-beta"))
        self.mcp = server.McpServer(server.Workspace(self.root))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def full(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def listing(self, mcp=None, **args):
        result = (mcp or self.mcp).call_tool("list_files", args)
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return result["structuredContent"]

    def files(self, **args):
        return {e["path"]: e for e in self.listing(**args)["entries"] if e["kind"] == "file"}

    def set_mtime(self, rel, seconds):
        os.utime(self.full(rel), ns=(seconds * 10**9, seconds * 10**9))

    def test_default_lists_one_level_with_details(self):
        reply = self.listing(path="alpha")
        self.assertEqual([e["name"] for e in reply["entries"]], ["README.md", "notes.md", "tasks", "to-beta"])
        notes = reply["entries"][1]
        st = os.stat(self.full("alpha/notes.md"))
        self.assertEqual((notes["kind"], notes["size"], notes["revision"]), ("file", 5, server.revision(self.full("alpha/notes.md"))))
        self.assertEqual(notes["updated_at"], server.iso_time(st.st_mtime_ns))
        self.assertTrue(notes["updated_at"].endswith("Z"))
        self.assertNotIn("sha256", notes, "hashing is opt-in")
        self.assertNotIn("size", reply["entries"][2], "folders have no size")
        self.assertEqual(reply["path"], "alpha")
        self.assertFalse(reply["truncated"])

    def test_recursive_lists_the_tree_once(self):
        paths = [e["path"] for e in self.listing(recursive=True)["entries"]]
        self.assertEqual(paths, [
            "AGENTS.md", "alpha", "alpha/README.md", "alpha/notes.md", "alpha/tasks", "alpha/tasks/one.md",
            "alpha/tasks/two", "alpha/tasks/two/README.md", "alpha/tasks/two/log.md", "alpha/to-beta",
            "beta", "beta/README.md"])
        # hidden folders are skipped; the symlinked folder is listed but not entered, so beta is not listed twice
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual([e["path"] for e in self.listing(path="alpha/tasks", recursive=True)["entries"]],
                         ["alpha/tasks/one.md", "alpha/tasks/two", "alpha/tasks/two/README.md", "alpha/tasks/two/log.md"])

    def test_hashes_match_content_and_read_file(self):
        files = self.files(recursive=True, hash=True)
        for path, entry in files.items():
            with open(self.full(path), "rb") as f:
                self.assertEqual(entry["sha256"], hashlib.sha256(f.read()).hexdigest(), path)
        read = self.mcp.call_tool("read_file", {"path": "alpha/tasks/one.md"})["structuredContent"]
        self.assertEqual(files["alpha/tasks/one.md"]["revision"], read["revision"])
        task = self.mcp.call_tool("read_task", {"path": "alpha/one"})["structuredContent"]
        self.assertEqual((task["file"], task["sha256"]), ("alpha/tasks/one.md", files["alpha/tasks/one.md"]["sha256"]))

    def test_since_filters_files_and_keeps_folders(self):
        self.set_mtime("alpha/notes.md", 1_800_000_000)  # 2027-01-15T08:00:00Z
        self.set_mtime("alpha/tasks/one.md", 1_800_000_001)
        reply = self.listing(recursive=True, since="2027-01-15T08:00:00Z")
        self.assertEqual(sorted(e["path"] for e in reply["entries"] if e["kind"] == "file"),
                         ["alpha/notes.md", "alpha/tasks/one.md"], "a file updated exactly at since is included")
        self.assertIn("alpha/tasks/two", [e["path"] for e in reply["entries"]], "folders are always listed")
        self.assertEqual(list(self.files(recursive=True, since="2027-01-15T08:00:00.500+00:00")), ["alpha/tasks/one.md"])
        self.assertEqual(list(self.files(recursive=True, since="2027-01-15T09:00:00+01:00")), ["alpha/notes.md", "alpha/tasks/one.md"])
        self.assertEqual(list(self.files(recursive=True, since="2099-01-01")), [])
        for bad in ("yesterday", "2027-13-01", ""):
            result = self.mcp.call_tool("list_files", {"since": bad, "recursive": True})
            if bad:
                self.assertTrue(result["isError"], bad)
                self.assertIn("ISO 8601", result["content"][0]["text"])
            else:
                self.assertFalse(result["isError"], "an empty since means no filter")
        for key in ("recursive", "hash"):
            self.assertTrue(self.mcp.call_tool("list_files", {key: "yes"})["isError"], key)

    def test_hash_and_time_tell_different_things(self):
        self.set_mtime("alpha/notes.md", 1_800_000_000)  # whole seconds: some filesystems drop sub-second times
        before = self.files(recursive=True, hash=True)["alpha/notes.md"]
        # same size, mtime set back: updated_at is the same, only the hash shows the edit
        with open(self.full("alpha/notes.md"), "w") as f:
            f.write("NOTES")
        self.set_mtime("alpha/notes.md", 1_800_000_000)
        edited = self.files(recursive=True, hash=True)["alpha/notes.md"]
        self.assertEqual((edited["updated_at"], edited["size"], edited["revision"]), (before["updated_at"], 5, before["revision"]))
        self.assertNotEqual(edited["sha256"], before["sha256"])
        # touch: a new time, the same content
        self.set_mtime("alpha/notes.md", 1_900_000_000)
        touched = self.files(recursive=True, hash=True)["alpha/notes.md"]
        self.assertNotEqual(touched["updated_at"], edited["updated_at"])
        self.assertEqual(touched["sha256"], edited["sha256"])

    def test_hash_cache_reads_only_changed_files(self):
        self.files(recursive=True, hash=True)
        opened = []
        real_open = open

        def counting_open(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        server.open = counting_open  # module-level name lookups find this before the builtin
        try:
            self.files(recursive=True, hash=True)
            self.assertEqual(opened, [], "nothing changed, nothing read")
            with real_open(self.full("alpha/notes.md"), "w") as f:
                f.write("changed!")
            files = self.files(recursive=True, hash=True)
            self.assertEqual(opened, [self.full("alpha/notes.md")])
            self.assertEqual(files["alpha/notes.md"]["sha256"], hashlib.sha256(b"changed!").hexdigest())
        finally:
            del server.open

    def test_scope_limits_the_tree(self):
        for mcp in (server.McpServer(server.Workspace(self.root, ["alpha"])),
                    server.McpServer(server.Workspace(self.root).narrowed("alpha"))):
            reply = self.listing(mcp, recursive=True, hash=True)
            paths = [e["path"] for e in reply["entries"]]
            self.assertIn("AGENTS.md", paths, "root files stay listed")
            self.assertFalse([p for p in paths if p.startswith("beta")], paths)
            self.assertNotIn("alpha/to-beta", paths, "a symlink into another project is out of scope")
            self.assertEqual(reply["scope"], ["alpha"])
        self.assertIsNone(self.listing()["scope"])

    def test_limits(self):
        saved = server.MAX_BODY
        server.MAX_BODY = 4  # notes.md (5 bytes) is now too large to hash
        try:
            files = self.files(recursive=True, hash=True)
            self.assertIsNone(files["alpha/notes.md"]["sha256"])
            self.assertIsNotNone(files["alpha/tasks/two/log.md"]["sha256"])
        finally:
            server.MAX_BODY = saved
        entries, truncated = server.Workspace(self.root).details("", recursive=True, limit=3)
        self.assertEqual((len(entries), truncated), (3, True))

    def test_sync_fields(self):
        saved = server.STREAMS
        server.STREAMS = server.EventStreams()
        try:
            first = self.listing()
            self.mcp.call_tool("update_task", {"path": "alpha/tasks/one.md", "fields": {"status": "done"}})
            second = self.listing()
        finally:
            server.STREAMS = saved
        self.assertEqual(second["event_seq"], first["event_seq"] + 1)
        self.assertEqual((first["instance"], first["workspace"]), (second["instance"], second["workspace"]))
        self.assertEqual(len(first["workspace"]), 16)
        now = time.time_ns()
        served = server.parse_time(first["server_time"], "t")
        self.assertLess(abs(now - served), 5 * 10**9)
        self.assertEqual(served - server.parse_time(first["next_since"], "t"), server.SINCE_MARGIN_NS)
        other = tempfile.mkdtemp(dir=self.tmp)
        self.assertNotEqual(self.listing(server.McpServer(server.Workspace(other)))["workspace"], first["workspace"])


class EventsTest(unittest.TestCase):
    SECRET = "whsec_" + "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        for project in ("alpha", "beta"):
            os.makedirs(os.path.join(self.root, project, "tasks"))
            with open(os.path.join(self.root, project, "README.md"), "w") as f:
                f.write("# %s\n" % project)
        self.saved = (server.WEBHOOK_ALLOW_PRIVATE, server.WEBHOOK_BACKOFF, server.WEBHOOK_ATTEMPTS)
        server.WEBHOOK_ALLOW_PRIVATE, server.WEBHOOK_BACKOFF, server.WEBHOOK_ATTEMPTS = True, 0.01, 3
        server.EVENTS.items.clear()
        self.hits = []  # (headers, body) of every non-challenge POST
        self.fail_first = 0
        self.echo = True
        test = self

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                data = json.loads(body)
                status, reply = 200, b""
                if data.get("type") == "url_verification":
                    reply = json.dumps({"challenge": data["challenge"] if test.echo else "nope"}).encode()
                else:
                    test.hits.append(({k.lower(): v for k, v in self.headers.items()}, body))
                    if test.fail_first > 0:
                        test.fail_first -= 1
                        status = 500
                self.send_response(status)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self.receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=self.receiver.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/hook" % self.receiver.server_address[1]

    def tearDown(self):
        self.receiver.shutdown()
        self.receiver.server_close()
        server.WEBHOOK_ALLOW_PRIVATE, server.WEBHOOK_BACKOFF, server.WEBHOOK_ATTEMPTS = self.saved
        server.EVENTS.items.clear()
        shutil.rmtree(self.tmp)

    def rpc(self, mcp, method, params=None):
        return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def mcp(self, *projects):
        return server.McpServer(server.Workspace(self.root, projects or None))

    def subscribe(self, mcp, name="task.created", params=None, secret=None, url=None):
        return self.rpc(mcp, "events/subscribe", {
            "eventName": name, "params": params or {},
            "webhook": {"url": url or self.url, "secret": secret or self.SECRET}})

    def wait_for(self, count):
        deadline = time.time() + 5
        while len(self.hits) < count and time.time() < deadline:
            time.sleep(0.01)

    def test_capabilities_and_list(self):
        mcp = self.mcp()
        for method in ("initialize", "server/discover"):
            caps = self.rpc(mcp, method, {"protocolVersion": "2026-07-28"})["result"]["capabilities"]
            self.assertEqual(caps["events"], {})
            self.assertEqual(caps["experimental"], {"events": {}})
        self.assertEqual(self.rpc(mcp, "initialize", {"protocolVersion": "2026-07-28"})["result"]["protocolVersion"], "2026-07-28")
        # an unknown (e.g. newer) version gets a widely supported one, never 2026-07-28 unasked
        self.assertEqual(self.rpc(mcp, "initialize", {"protocolVersion": "2099-01-01"})["result"]["protocolVersion"], "2025-06-18")
        events = self.rpc(mcp, "events/list")["result"]["events"]
        self.assertEqual([e["name"] for e in events], ["task.created", "task.updated", "task.deleted"])
        for event in events:
            self.assertTrue(event["description"])
            self.assertEqual(event["inputSchema"]["type"], "object")
        for method in ("events/stream", "events/poll"):
            self.assertEqual(self.rpc(mcp, method)["error"]["code"], -32601)

    def test_subscribe_verifies_and_unsubscribe(self):
        mcp = self.mcp()
        sub = self.subscribe(mcp)["result"]["subscriptionId"]
        self.assertIn(sub, server.EVENTS.items)
        self.assertEqual(self.rpc(mcp, "events/unsubscribe", {"subscriptionId": sub})["result"], {})
        self.assertNotIn(sub, server.EVENTS.items)
        self.assertEqual(self.rpc(mcp, "events/unsubscribe", {"subscriptionId": sub})["error"]["code"], -32602)
        # a url that does not echo the challenge saves nothing
        self.echo = False
        self.assertEqual(self.subscribe(mcp)["error"]["code"], -32602)
        self.assertEqual(server.EVENTS.items, {})

    def test_subscribe_validation(self):
        mcp = self.mcp("alpha")
        for bad in (
            dict(secret="plain"), dict(secret="whsec_!!!"), dict(secret="whsec_AAAA"),
            dict(url="ftp://example.com/x"), dict(url="http://user:pw@127.0.0.1/x"),
            dict(name="task.moved"), dict(params={"colour": "red"}), dict(params={"project": "beta"}),
        ):
            self.assertEqual(self.subscribe(mcp, **bad)["error"]["code"], -32602, bad)
        # private hosts are refused unless allowed
        server.WEBHOOK_ALLOW_PRIVATE = False
        self.assertEqual(self.subscribe(mcp)["error"]["code"], -32602)
        self.assertEqual(server.EVENTS.items, {})

    def test_delivery_is_signed_and_filtered(self):
        mcp = self.mcp()
        self.subscribe(mcp, "task.created", {"project": "alpha"})
        self.subscribe(mcp, "task.updated")
        call = lambda tool, **a: mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": tool, "arguments": a}})["result"]
        self.assertFalse(call("create_task", project="beta", title="Other")["isError"])
        self.assertFalse(call("create_task", project="alpha", title="Mine", fields={"labels": ["x"]})["isError"])
        self.wait_for(1)
        time.sleep(0.1)
        self.assertEqual(len(self.hits), 1, "beta's task must not match the project filter")
        headers, body = self.hits[0]
        event = json.loads(body)
        self.assertEqual((event["type"], event["data"]["title"], event["data"]["project"]), ("task.created", "Mine", "alpha"))
        key = base64.b64decode(self.SECRET[len("whsec_"):])
        signed = ("%s.%s." % (headers["webhook-id"], headers["webhook-timestamp"])).encode() + body
        expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        self.assertEqual(headers["webhook-signature"], expected)
        self.assertLess(abs(int(headers["webhook-timestamp"]) - time.time()), 10)

        path = event["data"]["path"]
        self.assertFalse(call("update_task", path=path, fields={"status": "doing"})["isError"])
        self.wait_for(2)
        updated = json.loads(self.hits[1][1])
        self.assertEqual((updated["type"], updated["data"]["status"], updated["data"]["changed"]), ("task.updated", "doing", ["status"]))

    def test_project_scoped_endpoint_only_sees_its_project(self):
        self.subscribe(self.mcp("alpha"))
        self.assertEqual(server.emit_mcp_event("task.created", {"project": "beta"}), 0)
        self.assertEqual(server.emit_mcp_event("task.created", {"project": "alpha"}), 1)

    def test_retries_with_the_same_id_then_succeeds(self):
        self.subscribe(self.mcp())
        self.fail_first = 2
        server.emit_mcp_event("task.created", {"project": "alpha"})
        self.wait_for(3)
        self.assertEqual(len(self.hits), 3)
        self.assertEqual(len({h["webhook-id"] for h, _ in self.hits}), 1)

    def test_gives_up_after_the_last_attempt(self):
        self.subscribe(self.mcp())
        self.fail_first = 99
        server.emit_mcp_event("task.created", {"project": "alpha"})
        self.wait_for(3)
        time.sleep(0.2)
        self.assertEqual(len(self.hits), 3)

    def test_oversized_payload_is_not_sent(self):
        self.subscribe(self.mcp())
        self.assertEqual(server.emit_mcp_event("task.created", {"project": "alpha", "title": "x" * server.MAX_EVENT_BYTES}), 0)
        self.assertEqual(server.emit_mcp_event("task.created", {"project": "alpha", "title": "small"}), 1)


class EventStreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        for project in ("alpha", "beta"):
            os.makedirs(os.path.join(self.root, project, "tasks"))
            with open(os.path.join(self.root, project, "README.md"), "w") as f:
                f.write("# %s\n" % project)
        self.saved = (server.STREAM_HEARTBEAT, server.STREAMS)
        server.STREAM_HEARTBEAT = 0.05
        server.STREAMS = server.EventStreams()
        self.httpd = server.make_server(self.root, port=0, quiet=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.STREAM_HEARTBEAT, server.STREAMS = self.saved
        shutil.rmtree(self.tmp)

    def open(self, route="/mcp", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", route, headers=dict({"Accept": "text/event-stream"}, **(headers or {})))
        return conn.getresponse()

    @staticmethod
    def next_event(res):
        """The next SSE message with data, as (id, parsed JSON-RPC notification)."""
        fields = {}
        while True:
            line = res.fp.readline().decode("utf-8")
            if not line:
                raise EOFError("stream closed")
            line = line.rstrip("\n")
            if line:
                if not line.startswith(":"):
                    key, _, value = line.partition(": ")
                    fields[key] = value
            elif "data" in fields:
                return int(fields["id"]), json.loads(fields["data"])
            else:
                fields = {}

    def call(self, tool, **args):
        req = Request("http://127.0.0.1:%d/mcp" % self.port, method="POST", data=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}).encode())
        with urlopen(req) as res:
            result = json.loads(res.read())["result"]
        self.assertFalse(result["isError"], result)
        return result

    def test_streams_tool_changes_as_notifications(self):
        res = self.open("/mcp?project=alpha")
        self.assertEqual(res.status, 200)
        self.assertTrue(res.getheader("Content-Type").startswith("text/event-stream"))
        self.call("create_task", project="beta", title="Other")
        self.call("create_task", project="alpha", title="Mine")
        seq, note = self.next_event(res)
        self.assertEqual((note["jsonrpc"], note["method"]), ("2.0", "notifications/events/event"))
        self.assertNotIn("id", note)
        self.assertEqual((note["params"]["type"], note["params"]["data"]["title"]), ("task.created", "Mine"))
        self.call("update_task", path=note["params"]["data"]["path"], fields={"status": "doing"})
        seq2, note = self.next_event(res)
        self.assertGreater(seq2, seq)
        self.assertEqual((note["params"]["type"], note["params"]["data"]["changed"]), ("task.updated", ["status"]))
        self.call("delete_task", path="alpha/mine")
        _, note = self.next_event(res)
        self.assertEqual((note["params"]["type"], note["params"]["data"]["path"]), ("task.deleted", "alpha/mine"))

    def put(self, path, text, headers):
        """Save a file the way the browser app does; returns the new ETag."""
        req = Request("http://127.0.0.1:%d/api/files?path=%s" % (self.port, path), method="PUT", data=text.encode(),
                      headers=dict({"X-Taski": "1"}, **headers))
        with urlopen(req) as res:
            return res.headers["ETag"]

    def test_streams_saves_from_the_browser_app_and_write_file(self):
        res = self.open("/mcp?project=alpha")
        task = "---\nstatus: todo\npriority: normal\n---\n\n# Saved\n"
        etag = self.put("alpha/tasks/saved.md", task, {"If-None-Match": "*"})
        _, note = self.next_event(res)
        self.assertEqual((note["params"]["type"], note["params"]["data"]["title"], note["params"]["data"]["via"]),
                         ("task.created", "Saved", "http-api"))
        # a notes file next to the tasks, a task saved unchanged: no events; a status change: one
        self.put("alpha/notes.md", "# Notes\n", {"If-None-Match": "*"})
        etag = self.put("alpha/tasks/saved.md", task, {"If-Match": etag})
        etag = self.put("alpha/tasks/saved.md", task.replace("status: todo", "status: doing"), {"If-Match": etag})
        _, note = self.next_event(res)
        data = note["params"]["data"]
        self.assertEqual((note["params"]["type"], data["status"], data["changed"], data["via"]),
                         ("task.updated", "doing", ["status"], "http-api"))
        # write_file reports the same way, and says what else changed
        self.call("write_file", path="alpha/tasks/saved.md", revision=etag,
                  content=task.replace("status: todo", "status: done").replace("# Saved", "# Renamed"))
        _, note = self.next_event(res)
        data = note["params"]["data"]
        self.assertEqual((note["params"]["type"], data["title"], data["changed"], data["via"]),
                         ("task.updated", "Renamed", ["content", "status", "title"], "write_file"))

    def test_event_and_project_scope(self):
        created_only = self.open("/mcp?event=task.created")
        alpha_endpoint = self.open("/mcp/alpha")
        server.emit_mcp_event("task.updated", {"project": "alpha", "title": "u"})
        server.emit_mcp_event("task.created", {"project": "beta", "title": "b"})
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "a", "labels": ["x"]})
        self.assertEqual(self.next_event(created_only)[1]["params"]["data"]["title"], "b")
        self.assertEqual(self.next_event(created_only)[1]["params"]["data"]["title"], "a")
        self.assertEqual(self.next_event(alpha_endpoint)[1]["params"]["data"]["title"], "u")
        self.assertEqual(self.next_event(alpha_endpoint)[1]["params"]["data"]["title"], "a")
        labelled = self.open("/mcp?label=x")
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "unlabelled"})
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "labelled", "labels": ["x"]})
        self.assertEqual(self.next_event(labelled)[1]["params"]["data"]["title"], "labelled")

    def test_last_event_id_replays_what_was_missed(self):
        res = self.open()
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "one"})
        seen, _ = self.next_event(res)
        res.close()
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "two"})
        server.emit_mcp_event("task.created", {"project": "beta", "title": "three"})
        again = self.open("/mcp?project=alpha", {"Last-Event-ID": str(seen)})
        self.assertEqual(self.next_event(again)[1]["params"]["data"]["title"], "two")
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "four"})
        self.assertEqual(self.next_event(again)[1]["params"]["data"]["title"], "four")

    def test_refusals(self):
        self.assertEqual(self.open(headers={"Accept": "application/json"}).status, 406)
        for route in ("/mcp?event=task.moved", "/mcp?colour=red"):
            self.assertEqual(self.open(route).status, 400, route)
        self.assertEqual(self.open("/mcp/gamma").status, 404)  # no such project
        self.assertEqual(self.open(headers={"Origin": "https://evil.example"}).status, 403)
        self.assertEqual(self.open(headers={"Host": "evil.example"}).status, 403)
        limited = server.make_server(self.root, port=0, quiet=True, projects=["alpha"])
        threading.Thread(target=limited.serve_forever, daemon=True).start()
        self.addCleanup(limited.server_close)
        self.addCleanup(limited.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", limited.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/mcp?project=beta", headers={"Accept": "text/event-stream"})
        self.assertEqual(conn.getresponse().status, 400)
        self.assertEqual(server.STREAMS.streams, [])

    def test_limits_and_cleanup(self):
        saved = server.MAX_STREAMS
        server.MAX_STREAMS = 1
        self.addCleanup(setattr, server, "MAX_STREAMS", saved)
        first = self.open()
        self.assertEqual(self.open().status, 503)
        first.close()
        deadline = time.time() + 5  # the next ping notices the closed connection
        while server.STREAMS.streams and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(server.STREAMS.streams, [])
        self.assertEqual(self.open().status, 200)

    def test_slow_client_is_dropped(self):
        saved = server.STREAM_QUEUE
        server.STREAM_QUEUE = 2
        self.addCleanup(setattr, server, "STREAM_QUEUE", saved)
        stream = {"events": {"task.created"}, "filters": {}, "projects": None,
                  "queue": server.queue.Queue(maxsize=server.STREAM_QUEUE)}
        server.STREAMS.open(stream)
        for i in range(3):
            server.emit_mcp_event("task.created", {"project": "alpha", "title": str(i)})
        self.assertEqual(server.STREAMS.streams, [])
        self.assertIsNone(stream["queue"].get_nowait())


if __name__ == "__main__":
    unittest.main()
