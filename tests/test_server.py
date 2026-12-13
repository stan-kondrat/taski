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
        for name in ("list_projects", "get_project", "list_tasks", "whats_next", "review_project", "goal_review", "list_files", "read_file"):
            self.assertTrue(by_name[name]["annotations"]["readOnlyHint"], name)
        for name in ("write_file", "move_file", "delete_file"):
            self.assertTrue(by_name[name]["annotations"]["destructiveHint"], name)
        self.assertFalse(by_name["create_task"]["annotations"]["destructiveHint"])

    def test_structured_content(self):
        mcp = self.scoped()
        result = self.rpc(mcp, "tools/call", {"name": "list_projects", "arguments": {}})["result"]
        self.assertEqual(result["structuredContent"], json.loads(result["content"][0]["text"]))
        failed = self.rpc(mcp, "tools/call", {"name": "read_file", "arguments": {"path": "nope.md"}})["result"]
        self.assertTrue(failed["isError"])
        self.assertNotIn("structuredContent", failed)
        self.assertIn("list_files", failed["content"][0]["text"])
        self.assertEqual(self.rpc(mcp, "tools/call", {"name": "read_file", "arguments": ["x"]})["error"]["code"], -32602)

    @staticmethod
    def slurp(path):
        with open(path) as f:
            return f.read()

    def plan(self):
        """Project 'alpha' with its own workflow, two milestones and three tasks."""
        base = os.path.join(self.root, "alpha")
        with open(os.path.join(base, "README.md"), "w") as f:
            f.write("---\ntype: project\nstatuses: backlog, doing, review, done\nactive-statuses: doing, review\n"
                    "closed-statuses: done\nlabels: bug, idea\nmilestones: MVP (2026-12-01), Beta\n---\n"
                    "# Alpha\n\n## Tasks\n\n- [One](tasks/one.md)\n")
        files = {
            "tasks/one.md": "---\ntype: task\nstatus: done\nmilestone: MVP\nextra: keep me\n---\n# One\n\n- [x] a\n- [ ] b\n",
            "tasks/two/README.md": "---\nstatus: doing\nmilestone: MVP\ntags: bug, idea\n---\n# Two\n",
            "tasks/three.md": "---\nstatus: backlog\nmilestone: Later\n---\n# Three\n",
        }
        for rel, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(base, rel)), exist_ok=True)
            with open(os.path.join(base, rel), "w") as f:
                f.write(text)

    def momo(self):
        """Project 'momo' for the engine tools: as of 2026-12-05, MVP is late and two tasks were done lately."""
        base = os.path.join(self.root, "momo")
        files = {
            "README.md": "---\ntype: project\nvalue: 4\nmilestones: MVP (2026-12-14), Beta\n---\n# Momo\n\n"
                         "## Milestones\n\n- MVP: waitlist open\n",
            "tasks/a.md": "---\nstatus: done\neffort: M\nmilestone: MVP\ncreated: 2026-11-20\nfinished: 2026-12-01\n---\n# A\n",
            "tasks/b.md": "---\nstatus: done\neffort: S\nmilestone: MVP\nfinished: 2026-11-28\n---\n# B\n",
            "tasks/c.md": "---\nstatus: todo\npriority: high\neffort: L\nmilestone: MVP\ncreated: 2026-11-20\n---\n# C\n",
            "tasks/d.md": "---\nstatus: doing\neffort: S\nmilestone: MVP\nstarted: 2026-11-01\n---\n# D\n",
            "tasks/e.md": "---\nstatus: todo\nblocked-by: c\n---\n# E\n",
            "tasks/f.md": "---\nstatus: cancelled\nmilestone: MVP\nfinished: 2026-12-02\n---\n# F\n",
        }
        for rel, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(base, rel)), exist_ok=True)
            with open(os.path.join(base, rel), "w") as f:
                f.write(text)
        self.addCleanup(shutil.rmtree, base, True)
        return base

    def test_insight_tools(self):
        """The motivation engine over MCP: the same rules as taski_src/motivation.js, as of a given day."""
        self.momo()
        mcp = self.scoped("momo")
        err, p = self.call(mcp, "review_project", project="momo", today="2026-12-05")
        self.assertFalse(err, p)
        self.assertEqual((p["health"], p["health_reason"]), ("moving", "1 finished this week"))
        self.assertEqual((p["counts"]["open"], p["counts"]["ready"], p["counts"]["blocked"]), (3, 2, 1))
        self.assertEqual((p["pace_per_week"], p["traction"]), (1.0, {"recent": 4, "previous": 0, "trend": "up"}))
        mvp = p["milestones"][0]
        # the cancelled task is left out; 10 points, 4 done
        self.assertEqual((mvp["total"], mvp["done"], mvp["points"], mvp["points_done"], mvp["reward"]), (4, 2, 10, 4, "waitlist open"))
        self.assertEqual((mvp["state"], mvp["fit"]), ("late", 0.21))
        # 6 points left, 9 days at 1/7 a day makes 1.3: move 5 out (C, the only open task not started), or move the date
        self.assertEqual(mvp["fix"], {"move_to": "2027-01-16", "cut_points": 5, "cut_tasks": ["momo/tasks/c.md"]})
        self.assertEqual([b["points"] for b in mvp["burnup"]], [1, 4])
        self.assertEqual(p["milestones"][1]["state"], "empty")
        self.assertEqual([i["id"] for i in p["insights"]],
                         ["milestone-late", "large-without-steps", "stuck-in-progress", "reward-unclear", "goal-check-in"])
        self.assertEqual(p["insights"][0]["suggestion"], "Move 5 points out (1 task), or move the date to 2027-01-16.")
        # C: high 40 + MVP 20 × (0.5 + 0.4) + due in 9 days 10 + unblocks 8 + large, no steps -8 = 68, × 1.1 (value 4)
        self.assertEqual([(t["title"], t["score"]) for t in p["next"]], [("C", 75), ("D", 50)])
        self.assertEqual(p["next"][0]["reasons"], ["high priority", "moves MVP (2 of 4)", "MVP due in 9 days"])
        self.assertEqual([t["title"] for t in p["stuck"]], ["D"])
        err, w = self.call(mcp, "whats_next", today="2026-12-05", limit=1)
        self.assertFalse(err, w)
        self.assertEqual([(t["project"], t["title"], t["score"]) for t in w["next"]], [("momo", "C", 75)])
        self.assertEqual((w["projects"][0]["health"], w["totals"]["points7"]), ("moving", 3))
        err, g = self.call(mcp, "goal_review", today="2026-12-05")
        self.assertFalse(err, g)
        row = g["projects"][0]
        self.assertEqual((row["value"], row["confidence"], row["streak_weeks"], [t["title"] for t in row["wins"]]), (4, None, 2, ["A"]))
        self.assertEqual(row["motivation"]["lever"], "expectancy")
        self.assertTrue(row["motivation"]["lever_hint"])
        self.assertEqual((row["check_in_due"], row["check_in_reasons"]), (True, ["milestone-late", "reward-unclear", "goal-check-in"]))
        self.assertNotIn("burnup", row["next_milestone"])
        # later with nothing done: the milestone goes overdue, then the project looks abandoned
        self.assertEqual(self.call(mcp, "review_project", project="momo", today="2026-12-20")[1]["health"], "overdue-milestone")
        later = self.call(mcp, "review_project", project="momo", today="2027-02-01")[1]
        self.assertEqual(later["health"], "abandoned")
        # D: no priority 5, MVP 18, MVP overdue 15, in progress 12, small win 12 = 62, × 1.1
        self.assertEqual([(t["title"], t["score"]) for t in later["next"]], [("C", 80), ("D", 68)])
        for args in ({"today": "soon"}, {"today": "2026-02-30"}, {"limit": 0}, {"limit": "5"}):
            self.assertTrue(self.call(mcp, "whats_next", **args)[0], args)
        self.assertTrue(self.call(mcp, "review_project", project="nope")[0])

    def test_action_tools(self):
        base = self.momo()
        mcp = self.scoped("momo")
        readme = os.path.join(base, "README.md")
        today = TODAY
        # set_goal: a dry run writes nothing; a change is set and logged; an unchanged value is a confirmed check-in
        before = self.slurp(readme)
        err, r = self.call(mcp, "set_goal", project="momo", confidence=2, note="unsure about pricing", dry_run=True)
        self.assertFalse(err, r)
        self.assertEqual((r["dry_run"], r["changes"]), (True, ["confidence: none → 2"]))
        self.assertEqual(self.slurp(readme), before)
        err, r = self.call(mcp, "set_goal", project="momo", confidence=2, reward="Launch party", note="unsure about pricing")
        self.assertFalse(err, r)
        text = self.slurp(readme)
        self.assertIn("confidence: 2\n", text)
        self.assertIn("reward: Launch party\n", text)
        self.assertIn("## Goal log\n\n- %s confidence: none → 2 — unsure about pricing\n- %s reward: none → Launch party "
                      "— unsure about pricing\n" % (today, today), text)
        err, r = self.call(mcp, "set_goal", project="momo", value=4)
        self.assertEqual(r["changes"], ["check-in: confirmed value 4"])
        for bad in ({"value": 6}, {"confidence": "3"}, {"reward": "a\nb"}, {}):
            self.assertTrue(self.call(mcp, "set_goal", project="momo", **bad)[0], bad)
        g = self.call(mcp, "goal_review", project="momo", today=today)[1]["projects"][0]
        self.assertEqual(g["last_check_in"], today)
        self.assertFalse(g["check_in_due"], "a check-in quiets the questions for a week")
        self.assertIn("goal-check-in", self.call(mcp, "goal_review", project="momo", today="2027-03-01")[1]["projects"][0]["check_in_reasons"])
        later = self.call(mcp, "goal_review", project="momo", today=(datetime.date.fromisoformat(today) + datetime.timedelta(days=8)).isoformat())[1]
        self.assertTrue(later["projects"][0]["check_in_due"] or not later["projects"][0]["check_in_reasons"], "after a week the reasons count again")
        self.assertEqual(g["goal_log"][0]["note"], "confirmed value 4")
        # plan_milestone: a new date (logged as a slip when later) and tasks moved out
        err, r = self.call(mcp, "plan_milestone", project="momo", milestone="MVP", due="2027-01-16", move_tasks=["c"],
                           to_milestone="Beta", note="fit the pace")
        self.assertFalse(err, r)
        text = self.slurp(readme)
        self.assertIn("milestones: MVP (2027-01-16), Beta\n", text)
        self.assertIn("- %s MVP due: 2026-12-14 → 2027-01-16 — fit the pace\n" % today, text)
        self.assertIn("milestone: Beta\n", self.slurp(os.path.join(base, "tasks", "c.md")))
        for bad in ({"milestone": "Nope", "due": "2027-01-01"}, {"milestone": "MVP", "due": "soon"},
                    {"milestone": "MVP", "move_tasks": ["e"]}, {"milestone": "MVP"}):
            self.assertTrue(self.call(mcp, "plan_milestone", project="momo", **bad)[0], bad)
        # split_task: steps after the last checklist item, or at the end
        path = os.path.join(base, "tasks", "c.md")
        err, r = self.call(mcp, "split_task", path="momo/tasks/c.md", steps=["Sketch", "Build  it"], dry_run=True)
        self.assertEqual(r["changes"], ["add step: - [ ] Sketch", "add step: - [ ] Build it"])
        self.assertNotIn("- [ ]", self.slurp(path))
        err, r = self.call(mcp, "split_task", path="momo/tasks/c.md", steps=["Sketch", "Build  it"])
        self.assertFalse(err, r)
        self.assertTrue(self.slurp(path).endswith("# C\n\n- [ ] Sketch\n- [ ] Build it\n"))
        self.call(mcp, "split_task", path="momo/tasks/c.md", steps=["Ship"])
        self.assertTrue(self.slurp(path).endswith("- [ ] Build it\n- [ ] Ship\n"))
        self.assertTrue(self.call(mcp, "split_task", path="momo/tasks/c.md", steps=[])[0])
        # update_task dry run: the change, nothing written
        before = self.slurp(path)
        err, r = self.call(mcp, "update_task", path="momo/tasks/c.md", fields={"status": "doing"}, dry_run=True)
        self.assertEqual((r["dry_run"], r["fields"]["status"], r["fields"]["started"]), (True, "doing", today))
        self.assertEqual(self.slurp(path), before)

    def test_tool_layers(self):
        names = lambda mcp: [t["name"] for t in self.rpc(mcp, "tools/list")["result"]["tools"]]
        coach = server.McpServer(server.Workspace(self.root), server.tool_layers("insight"))
        self.assertEqual(names(coach), ["whats_next", "review_project", "goal_review"])
        self.assertEqual(self.rpc(coach, "tools/call", {"name": "read_file", "arguments": {"path": "README.md"}})["error"]["code"], -32602)
        self.assertEqual(len(names(self.scoped())), 17)
        with self.assertRaises(ValueError):
            server.tool_layers("insight, magic")
        self.assertIsNone(server.tool_layers(""))

    def test_dates_effort_and_goal(self):
        self.plan()
        readme = os.path.join(self.root, "alpha", "README.md")
        with open(readme) as f:
            text = f.read()
        with open(readme, "w") as f:
            f.write(text.replace("labels: bug, idea\n", "labels: bug, idea\nefforts: 1, 2, 3, 5, 8\nvalue: 4\nconfidence: 9\nreward: 20 users\n")
                    + "\n## Milestones\n\n- **MVP**: waitlist open\n- Beta \u2014 first payment\n")
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "three.md")
        # backlog -> doing stamps started; doing -> done stamps finished; done -> backlog clears finished, keeps started
        err, task = self.call(mcp, "update_task", path="alpha/tasks/three.md", fields={"status": "doing", "effort": "5"})
        self.assertFalse(err, task)
        self.assertEqual((task["started"], task["finished"], task["effort"], task["points"]), (TODAY, "", "5", 5))
        err, task = self.call(mcp, "update_task", path="alpha/tasks/three.md", fields={"status": "done"})
        self.assertEqual((task["started"], task["finished"]), (TODAY, TODAY))
        err, task = self.call(mcp, "update_task", path="alpha/tasks/three.md", fields={"status": "backlog"})
        self.assertEqual((task["started"], task["finished"]), (TODAY, ""))
        self.assertNotIn("finished:", self.slurp(path))
        # dates the caller gives win over the automatic ones
        err, task = self.call(mcp, "update_task", path="alpha/tasks/three.md", fields={"status": "done", "finished": "2026-11-02"})
        self.assertEqual(task["finished"], "2026-11-02")
        # checks: effort must be one of the project's, dates must be real
        before = self.slurp(path)
        for fields in ({"effort": "XL"}, {"started": "soon"}, {"finished": "2026-02-30"}):
            self.assertTrue(self.call(mcp, "update_task", path="alpha/tasks/three.md", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/tasks/three.md", fields={"effort": "XL"})
        self.assertIn("1 (1 points), 2 (2 points)", message)
        self.assertEqual(self.slurp(path), before)
        # a task created straight into a closed status is finished but never started; into an active one, started
        err, task = self.call(mcp, "create_task", project="alpha", title="Quick win", status="done", effort="1")
        self.assertFalse(err, task)
        self.assertEqual((task["created"], task["started"], task["finished"], task["points"]), (TODAY, "", TODAY, 1))
        err, task = self.call(mcp, "create_task", project="alpha", title="Going", status="review")
        self.assertEqual((task["started"], task["finished"]), (TODAY, ""))
        # the project's goal fields, effort sizes and milestone rewards and points
        project = self.call(mcp, "get_project", project="alpha")[1]
        self.assertEqual((project["value"], project["confidence"], project["reward"]), (4, None, "20 users"))
        self.assertEqual([e["points"] for e in project["efforts"]], [1, 2, 3, 5, 8])
        mvp, beta = project["milestones"][:2]
        self.assertEqual((mvp["reward"], beta["reward"]), ("waitlist open", "first payment"))
        self.assertEqual((mvp["points"], mvp["points_done"]), (0, 0))
        # without `efforts` a project uses S, M, L
        self.assertEqual([(e["name"], e["points"]) for e in server.efforts_from("")], [("S", 1), ("M", 3), ("L", 5)])
        self.assertEqual(server.efforts_from("XS, S=2, M"), [{"name": "XS", "points": 1}, {"name": "S", "points": 2}, {"name": "M", "points": 3}])

    def test_epics_and_sub_projects(self):
        self.plan()
        with open(os.path.join(self.root, "alpha", "README.md")) as f:
            readme = f.read()
        with open(os.path.join(self.root, "alpha", "README.md"), "w") as f:
            f.write(readme.replace("milestones: MVP (2026-12-01), Beta\n", "milestones: MVP (2026-12-01), Beta\nepics: Auth, Billing\n"))
        with open(os.path.join(self.root, "alpha", "tasks", "two", "README.md"), "w") as f:
            f.write("---\nstatus: doing\nmilestone: MVP\nepic: Auth\n---\n# Two\n")
        os.makedirs(os.path.join(self.root, "alpha-api", "tasks"))
        with open(os.path.join(self.root, "alpha-api", "README.md"), "w") as f:
            f.write("---\ntype: project\nparent: alpha\n---\n# Alpha API\n")
        with open(os.path.join(self.root, "alpha-api", "tasks", "t.md"), "w") as f:
            f.write("---\nstatus: done\n---\n# T\n")
        mcp = self.scoped()
        err, project = self.call(mcp, "get_project", project="alpha")
        self.assertFalse(err, project)
        epics = {e["name"]: e for e in project["epics"]}
        self.assertEqual((epics["Auth"]["total"], epics["Auth"]["open"], epics["Billing"]["total"]), (1, 1, 0))
        self.assertIsNone(project["parent"])
        self.assertEqual([(s["name"], s["total"], s["done"]) for s in project["sub_projects"]], [("alpha-api", 1, 1)])
        err, sub = self.call(mcp, "get_project", project="alpha-api")
        self.assertEqual((sub["parent"], sub["sub_projects"]), ("alpha", []))
        err, listed = self.call(mcp, "list_projects")
        self.assertEqual({p["name"]: p["parent"] for p in listed["projects"]}["alpha-api"], "alpha")
        err, tasks = self.call(mcp, "list_tasks", project="alpha", epic="Auth")
        self.assertEqual([t["title"] for t in tasks["tasks"]], ["Two"])
        # a task joins a listed epic, keeps other lines, and the epic can be cleared
        err, task = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"epic": "Billing"})
        self.assertFalse(err, task)
        self.assertEqual(task["epic"], "Billing")
        self.assertIn("epic: Billing", self.slurp(os.path.join(self.root, "alpha", "tasks", "one.md")))
        err, message = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"epic": "Nope"})
        self.assertTrue(err)
        self.assertIn("epics:", message)
        err, task = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"epic": None})
        self.assertNotIn("epic", self.slurp(os.path.join(self.root, "alpha", "tasks", "one.md")))
        err, created = self.call(mcp, "create_task", project="alpha", title="Login", epic="Auth")
        self.assertFalse(err, created)
        self.assertIn("epic: Auth\n", self.slurp(os.path.join(self.root, "alpha", "tasks", "login.md")))
        self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Bad", epic="Nope")[0])

    def test_sub_projects_inherit_milestones_and_epics(self):
        self.plan()
        os.makedirs(os.path.join(self.root, "alpha-api", "tasks"))
        with open(os.path.join(self.root, "alpha-api", "README.md"), "w") as f:
            f.write("---\ntype: project\nparent: alpha\nmilestones: v1\n---\n# Alpha API\n")
        for name, fields in (("a", "milestone: MVP"), ("b", "milestone: MVP\nstatus: done"), ("c", "milestone: v1"), ("d", "")):
            with open(os.path.join(self.root, "alpha-api", "tasks", name + ".md"), "w") as f:
                f.write("---\n%s\n---\n# Task %s\n" % (fields, name))
        mcp = self.scoped()
        # the child sees MVP and Beta from its parent, and keeps its own v1
        err, child = self.call(mcp, "get_project", project="alpha-api")
        self.assertFalse(err, child)
        inherited = {m["name"]: m for m in child["milestones"] if m.get("inherited_from")}
        self.assertEqual((sorted(inherited), inherited["MVP"]["inherited_from"]), (["Beta", "MVP"], "alpha"))
        self.assertEqual([m["name"] for m in child["milestones"] if not m.get("inherited_from")], ["v1"])
        # the parent's MVP counts its own two tasks and the child's two: 4 in total, 2 done (one, b)
        err, parent = self.call(mcp, "get_project", project="alpha")
        mvp = {m["name"]: m for m in parent["milestones"]}["MVP"]
        self.assertEqual((mvp["total"], mvp["done"], mvp["from_sub_projects"]), (4, 2, 2))
        self.assertNotIn("v1", [m["name"] for m in parent["milestones"] if m["listed"]])
        # a child task may use an inherited name; unknown names are refused and say where they looked
        err, task = self.call(mcp, "update_task", path="alpha-api/tasks/d.md", fields={"milestone": "Beta"})
        self.assertFalse(err, task)
        err, message = self.call(mcp, "update_task", path="alpha-api/tasks/d.md", fields={"milestone": "Nope"})
        self.assertTrue(err)
        self.assertIn("parent projects", message)
        err, made = self.call(mcp, "create_task", project="alpha-api", title="Via parent", milestone="MVP")
        self.assertFalse(err, made)
        # list_tasks: the parent's own tasks, or with the flag those of its sub-projects that count for the milestone
        err, own = self.call(mcp, "list_tasks", project="alpha", milestone="MVP")
        self.assertEqual(own["count"], 2)
        err, rolled = self.call(mcp, "list_tasks", project="alpha", milestone="MVP", include_sub_projects=True)
        self.assertEqual(sorted(t["title"] for t in rolled["tasks"]), ["One", "Task a", "Task b", "Two", "Via parent"])
        err, rolled = self.call(mcp, "list_tasks", project="alpha", milestone="v1", include_sub_projects=True)
        self.assertEqual(rolled["count"], 0)

    def test_scoped_endpoint_includes_sub_projects(self):
        self.plan()
        for name, parent in (("alpha-api", "alpha"), ("alpha-api-deep", "alpha-api"), ("gamma", "")):
            os.makedirs(os.path.join(self.root, name, "tasks"), exist_ok=True)
            with open(os.path.join(self.root, name, "README.md"), "w") as f:
                f.write("---\ntype: project\n%s---\n# %s\n" % ("parent: %s\n" % parent if parent else "", name))
        ws = server.Workspace(self.root)
        self.assertEqual(ws.narrowed("alpha").projects, ("alpha", "alpha-api", "alpha-api-deep"))
        self.assertEqual(ws.narrowed("alpha-api").projects, ("alpha-api", "alpha-api-deep"))
        self.assertEqual(ws.narrowed("gamma").projects, ("gamma",))
        # only allowed projects count: a workspace limited to alpha and gamma does not reach the sub-projects
        self.assertEqual(server.Workspace(self.root, ["alpha", "gamma"]).narrowed("alpha").projects, ("alpha",))
        err, listed = self.call(server.McpServer(ws.narrowed("alpha")), "list_projects")
        self.assertEqual([p["name"] for p in listed["projects"]], ["alpha", "alpha-api", "alpha-api-deep"])
        # outside the scope stays out
        self.assertEqual([p for p in ws.narrowed("alpha").projects if p == "gamma"], [])

    def test_get_project_and_list_tasks(self):
        self.plan()
        mcp = self.scoped()
        err, project = self.call(mcp, "get_project", project="alpha")
        self.assertFalse(err)
        self.assertEqual(project["statuses"], ["backlog", "doing", "review", "done"])
        self.assertEqual((project["initial_status"], project["closed_statuses"], project["labels"]), ("backlog", ["done"], ["bug", "idea"]))
        ms = {m["name"]: m for m in project["milestones"]}
        self.assertEqual((ms["MVP"]["due"], ms["MVP"]["total"], ms["MVP"]["done"], ms["MVP"]["open"]), ("2026-12-01", 2, 1, 1))
        self.assertEqual((ms["Beta"]["total"], ms["Beta"]["listed"]), (0, True))
        self.assertEqual((ms["Later"]["total"], ms["Later"]["listed"]), (1, False))
        self.assertEqual((project["task_count"], project["open_task_count"]), (3, 2))

        err, listing = self.call(mcp, "list_tasks", project="alpha")
        self.assertEqual([t["title"] for t in listing["tasks"]], ["Three", "Two", "One"])  # board order
        one = listing["tasks"][2]
        self.assertEqual((one["kind"], one["progress"], one["milestone"]), ("closed", {"done": 1, "total": 2}, "MVP"))
        self.assertEqual(listing["tasks"][1]["tags"], ["bug", "idea"])
        self.assertEqual(listing["tasks"][1]["path"], "alpha/tasks/two/README.md")
        titles = lambda **a: [t["title"] for t in self.call(mcp, "list_tasks", project="alpha", **a)[1]["tasks"]]
        self.assertEqual(titles(milestone="MVP"), ["Two", "One"])
        self.assertEqual(titles(status="doing"), ["Two"])
        self.assertEqual(titles(tag="idea"), ["Two"])
        self.assertEqual(titles(open_only=True), ["Three", "Two"])
        self.assertTrue(self.call(mcp, "list_tasks", project="nope")[0])
        self.assertTrue(self.call(mcp, "list_tasks", project="../x")[0])
        self.assertTrue(self.call(mcp, "list_tasks", project="alpha", open_only="yes")[0])
        # a bare project (no README, no tasks folder) uses the default workflow
        self.assertEqual(self.call(self.scoped(), "get_project", project="beta")[1]["statuses"],
                         ["todo", "doing", "blocked", "done", "cancelled"])

    def test_update_task(self):
        self.plan()
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "one.md")
        err, task = self.call(mcp, "update_task", path="alpha/tasks/one.md",
                              fields={"status": "review", "due": "2026-12-24", "tags": ["bug"], "priority": "high"})
        self.assertFalse(err, task)
        self.assertEqual((task["status"], task["kind"], task["due"], task["tags"]), ("review", "active", "2026-12-24", ["bug"]))
        with open(path) as f:
            text = f.read()
        # moving to an active status stamps `started` (done -> review also reopens it: no `finished` to clear here)
        self.assertEqual(text, "---\ntype: task\nstatus: review\nmilestone: MVP\nextra: keep me\npriority: high\n"
                               "due: 2026-12-24\nstarted: %s\ntags: bug\n---\n# One\n\n- [x] a\n- [ ] b\n" % TODAY)
        # clearing removes the line and keeps the rest
        err, task = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"milestone": None, "due": ""},
                              revision=task["revision"])
        self.assertFalse(err, task)
        self.assertNotIn("milestone", self.slurp(path))
        self.assertNotIn("due:", self.slurp(path))
        # the project's own rules are enforced, and nothing is written on a refusal
        before = self.slurp(path)
        for fields in ({"status": "todo"}, {"status": None}, {"priority": "urgent"}, {"due": "2026-13-40"},
                       {"due": "tomorrow"}, {"milestone": "Nope"}, {"tags": "a\nb"}, {"title": "x"}, {}):
            self.assertTrue(self.call(mcp, "update_task", path="alpha/tasks/one.md", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"milestone": "Nope"})
        self.assertIn("MVP, Beta", message)
        self.assertEqual(self.slurp(path), before)
        # a stale revision is refused with a hint
        err, message = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"status": "done"}, revision='"1-1"')
        self.assertTrue(err)
        self.assertIn("revision", message)
        self.assertEqual(self.slurp(path), before)
        # only task files
        self.assertTrue(self.call(mcp, "update_task", path="alpha/README.md", fields={"status": "done"})[0])
        self.assertTrue(self.call(mcp, "update_task", path="alpha/tasks/missing.md", fields={"status": "done"})[0])
        # scoped to another project: refused
        self.assertTrue(self.call(self.scoped("beta"), "update_task", path="alpha/tasks/one.md", fields={"status": "done"})[0])

    def test_project_priorities(self):
        self.plan()
        mcp = self.scoped()
        # no `priorities:` line: the default list, highest first
        self.assertEqual(self.call(mcp, "get_project", project="alpha")[1]["priorities"], ["high", "normal", "low"])
        # a task without a priority has none (empty), it is not "normal"
        self.assertEqual(self.call(mcp, "list_tasks", project="alpha")[1]["tasks"][0]["priority"], "")
        path = os.path.join(self.root, "alpha", "README.md")
        text = self.slurp(path).replace("labels: bug, idea\n", "labels: bug, idea\npriorities: urgent, high, medium, low, high\n")
        with open(path, "w") as f:
            f.write(text)
        # the project's own list, in order, without duplicates
        self.assertEqual(self.call(mcp, "get_project", project="alpha")[1]["priorities"], ["urgent", "high", "medium", "low"])
        task = os.path.join(self.root, "alpha", "tasks", "one.md")
        err, result = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"priority": "urgent"})
        self.assertFalse(err, result)
        self.assertEqual(result["priority"], "urgent")
        self.assertIn("priority: urgent\n", self.slurp(task))
        # a value outside the project's list is refused, with the list in the hint, and nothing is written
        before = self.slurp(task)
        err, message = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"priority": "normal"})
        self.assertTrue(err)
        self.assertIn("urgent, high, medium, low", message)
        self.assertEqual(self.slurp(task), before)
        # clearing means no priority
        err, result = self.call(mcp, "update_task", path="alpha/tasks/one.md", fields={"priority": None})
        self.assertFalse(err, result)
        self.assertEqual(result["priority"], "")
        self.assertNotIn("priority", self.slurp(task))
        # a task that already holds a value the list lacks is still reported as written, never rewritten
        with open(task, "w") as f:
            f.write("---\nstatus: backlog\npriority: normal\n---\n# One\n")
        listed = {t["title"]: t["priority"] for t in self.call(mcp, "list_tasks", project="alpha")[1]["tasks"]}
        self.assertEqual(listed["One"], "normal")
        # new tasks: no priority when the list lacks "normal", the line is left out
        err, created = self.call(mcp, "create_task", project="alpha", title="Fresh", priority="medium")
        self.assertFalse(err, created)
        self.assertIn("priority: medium\n", self.slurp(os.path.join(self.root, "alpha", "tasks", "fresh.md")))
        err, created = self.call(mcp, "create_task", project="alpha", title="Plain")
        self.assertFalse(err, created)
        self.assertNotIn("priority", self.slurp(os.path.join(self.root, "alpha", "tasks", "plain.md")))
        self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Bad", priority="normal")[0])

    def test_create_task(self):
        self.plan()
        mcp = self.scoped()
        err, task = self.call(mcp, "create_task", project="alpha", title="Write  docs [now]", milestone="Beta",
                              tags=["idea"], due="2027-01-02")
        self.assertFalse(err, task)
        self.assertEqual((task["path"], task["status"], task["milestone"]), ("alpha/tasks/write-docs-now.md", "backlog", "Beta"))
        with open(os.path.join(self.root, "alpha", "tasks", "write-docs-now.md")) as f:
            text = f.read()
        self.assertIn("type: task\nstatus: backlog\npriority: normal\ncreated: ", text)
        self.assertIn("due: 2027-01-02\nmilestone: Beta\ntags: idea\n---\n\n# Write docs [now]\n\n", text)
        with open(os.path.join(self.root, "alpha", "README.md")) as f:
            readme = f.read()
        self.assertIn("- [One](tasks/one.md)\n- [Write docs now](tasks/write-docs-now.md)\n", readme)
        self.assertTrue(readme.startswith("---\ntype: project\nstatuses: backlog"))
        # same title again gets a new name; folder tasks work and a chosen status is honoured
        err, again = self.call(mcp, "create_task", project="alpha", title="Write docs now", single_file=False, status="doing")
        self.assertEqual((again["path"], again["status"]), ("alpha/tasks/write-docs-now-2/README.md", "doing"))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "alpha", "tasks", "write-docs-now-2", "README.md")))
        self.assertIn("(tasks/write-docs-now-2/README.md)", self.slurp(os.path.join(self.root, "alpha", "README.md")))
        # invalid input creates nothing
        count = len(os.listdir(os.path.join(self.root, "alpha", "tasks")))
        for bad in ({"title": "  "}, {"title": "x", "status": "todo"}, {"title": "x", "milestone": "Nope"}, {"title": "x", "single_file": "yes"}):
            self.assertTrue(self.call(mcp, "create_task", project="alpha", **bad)[0], bad)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "alpha", "tasks"))), count)
        # a project without README or tasks folder gets both
        os.makedirs(os.path.join(self.root, "gamma"))
        err, first = self.call(mcp, "create_task", project="gamma", title="First")
        self.assertFalse(err, first)
        self.assertEqual(first["status"], "todo")
        self.assertIn("## Tasks\n\n- [First](tasks/first.md)\n", self.slurp(os.path.join(self.root, "gamma", "README.md")))
        # the project filter applies
        self.assertTrue(self.call(self.scoped("beta"), "create_task", project="gamma", title="Nope")[0])

    def relations_plan(self):
        """alpha: a, b, c, d; beta: x. a is blocked by b (written on b), c is blocked by a, d relates to x."""
        self.plan_files = {
            "alpha/README.md": "---\ntype: project\nstatuses: todo, doing, done\nclosed-statuses: done\n---\n# Alpha\n\n## Tasks\n\n",
            "alpha/tasks/a.md": "---\nstatus: todo\n---\n# A\n",
            "alpha/tasks/b.md": "---\nstatus: doing\nblocks: a\n---\n# B\n",
            "alpha/tasks/c/README.md": "---\nstatus: todo\nblocked-by: a, gone\n---\n# C\n",
            "alpha/tasks/d.md": "---\nstatus: done\nrelated: beta/x\n---\n# D\n",
            "beta/tasks/x.md": "---\nstatus: todo\nblocks: alpha/d\n---\n# X\n",
        }
        for rel, text in self.plan_files.items():
            full = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(text)

    def test_relations_are_read_from_both_sides(self):
        self.relations_plan()
        mcp = self.scoped()
        _, listing = self.call(mcp, "list_tasks", project="alpha")
        tasks = {t["slug"]: t for t in listing["tasks"]}
        names = lambda t, kind: [(r["slug"], r["declared_here"], r["closed"]) for r in tasks[t][kind]]
        self.assertEqual(names("a", "blocked_by"), [("b", False, False)])
        self.assertEqual(names("a", "blocks"), [("c", False, False)])
        self.assertEqual(names("b", "blocks"), [("a", True, False)])
        self.assertEqual(names("c", "blocked_by"), [("a", True, False)])
        self.assertEqual(tasks["c"]["missing_relations"], ["gone"])
        self.assertEqual([r["project"] for r in tasks["d"]["related"]], ["beta"])
        self.assertEqual(names("d", "related"), [("x", True, False)])
        self.assertEqual({s: t["blocked"] for s, t in tasks.items()}, {"a": True, "b": False, "c": True, "d": True})  # d: x blocks it
        self.assertNotIn("_own", tasks["a"])
        # filters: ready to start = open and not blocked
        ready = lambda **a: [t["slug"] for t in self.call(mcp, "list_tasks", project="alpha", **a)[1]["tasks"]]
        self.assertEqual(ready(blocked=True), ["a", "c", "d"])
        self.assertEqual(ready(open_only=True, blocked=False), ["b"])
        self.assertTrue(self.call(mcp, "list_tasks", project="alpha", blocked="no")[0])
        self.assertEqual(self.call(mcp, "get_project", project="alpha")[1]["blocked_task_count"], 2)
        # the other project sees the inverse of a relation written in alpha
        _, beta = self.call(mcp, "list_tasks", project="beta")
        self.assertEqual([(r["slug"], r["declared_here"]) for r in beta["tasks"][0]["related"]], [("d", False)])
        # a closed blocker no longer blocks
        self.call(mcp, "update_task", path="alpha/tasks/b.md", fields={"status": "done"})
        self.assertEqual(ready(open_only=True, blocked=False), ["a"])

    def test_update_task_relations(self):
        self.relations_plan()
        mcp = self.scoped()
        path = os.path.join(self.root, "alpha", "tasks", "a.md")
        err, task = self.call(mcp, "update_task", path="alpha/tasks/a.md",
                              fields={"related": ["d", "beta/x"], "blocks": "c", "status": "doing"})
        self.assertFalse(err, task)
        self.assertEqual(self.slurp(path), "---\nstatus: doing\nstarted: %s\nblocks: c\nrelated: d, beta/x\n---\n# A\n" % TODAY)
        self.assertEqual([r["slug"] for r in task["related"]], ["d", "x"])
        self.assertEqual([(r["slug"], r["declared_here"]) for r in task["blocked_by"]], [("b", False)])
        self.assertTrue(task["blocked"])
        # paths work too, and are stored as names; clearing removes the line, other sides stay
        err, task = self.call(mcp, "update_task", path="alpha/tasks/a.md",
                              fields={"blocked_by": ["alpha/tasks/c/README.md".replace("c/README.md", "d.md")], "related": None})
        self.assertFalse(err, task)
        self.assertEqual(self.slurp(path), "---\nstatus: doing\nstarted: %s\nblocks: c\nblocked-by: d\n---\n# A\n" % TODAY)
        self.assertEqual([r["slug"] for r in task["blocked_by"]], ["d", "b"])  # d here, b written on b
        # refusals write nothing
        before = self.slurp(path)
        bad = [{"blocked_by": ["nope"]}, {"blocks": ["a"]}, {"related": ["beta/nope"]}, {"related": "a\nb"},
               {"blocked_by": ["c"]},          # c is blocked by a: a cycle
               {"blocks": ["b"]},              # b already blocks a
               {"blocks": ["d"], "blocked_by": ["d"]}]
        for fields in bad:
            self.assertTrue(self.call(mcp, "update_task", path="alpha/tasks/a.md", fields=fields)[0], fields)
        err, message = self.call(mcp, "update_task", path="alpha/tasks/a.md", fields={"blocked_by": ["nope"]})
        self.assertIn("Tasks here:", message)
        err, message = self.call(mcp, "update_task", path="alpha/tasks/a.md", fields={"blocks": None, "blocked_by": ["c"]})
        self.assertIn("cannot also block", message)
        self.assertEqual(self.slurp(path), before)
        # a stale dangling name in the file does not stop unrelated edits
        err, task = self.call(mcp, "update_task", path="alpha/tasks/c/README.md", fields={"status": "doing", "related": ["d"]})
        self.assertFalse(err, task)
        self.assertEqual(task["missing_relations"], ["gone"])

    def test_create_task_with_relations(self):
        self.relations_plan()
        mcp = self.scoped()
        err, task = self.call(mcp, "create_task", project="alpha", title="New one", blocked_by=["a"], related=["beta/x"])
        self.assertFalse(err, task)
        self.assertIn("status: todo\npriority: normal", self.slurp(os.path.join(self.root, "alpha", "tasks", "new-one.md")))
        self.assertIn("blocked-by: a\nrelated: beta/x\n---", self.slurp(os.path.join(self.root, "alpha", "tasks", "new-one.md")))
        self.assertEqual((task["slug"], task["blocked"], [r["slug"] for r in task["blocked_by"]]), ("new-one", True, ["a"]))
        _, listing = self.call(mcp, "list_tasks", project="alpha")
        a = [t for t in listing["tasks"] if t["slug"] == "a"][0]
        self.assertEqual(sorted(r["slug"] for r in a["blocks"]), ["c", "new-one"])
        count = len(os.listdir(os.path.join(self.root, "alpha", "tasks")))
        for bad in ({"blocked_by": ["nope"]}, {"blocks": ["b"], "blocked_by": ["b"]}):
            self.assertTrue(self.call(mcp, "create_task", project="alpha", title="Never", **bad)[0], bad)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "alpha", "tasks"))), count)
        # inside a --project scope other projects are invisible, so their tasks cannot be named
        self.assertTrue(self.call(self.scoped("alpha"), "create_task", project="alpha", title="Scoped", related=["beta/x"])[0])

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
        self.assertFalse(self.call(mcp, "delete_file", path="alpha/tasks/a.md", revision=updated["revision"])[0])
        self.assertFalse(os.path.exists(os.path.join(self.root, "alpha", "tasks", "a.md")))

    def test_project_limit(self):
        mcp = self.scoped("alpha")
        _, projects = self.call(mcp, "list_projects")
        self.assertEqual([p["name"] for p in projects["projects"]], ["alpha"])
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
    """Sub-projects listed in a project README (`## Sub-projects` or `## Projects`), in any folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "ws")
        files = {
            "AGENTS.md": "rules",
            "README.md": "# WS\n\n## Projects\n\n- [Workshop](./workshop/)\n",
            "workshop/README.md": "---\ntype: project\nmilestones: v1\nepics: Build\n---\n# Workshop\n\n## Projects\n\n"
                                  "Sub-projects, see [the old task](./tasks/bench.md):\n\n"
                                  "- [RC airplane](./rc-airplane/README.md)\n- [Boat](../hobby/boat/)\n"
                                  "- [Shop](https://example.com/shop/)\n\n## Tasks\n\n- [Bench](tasks/bench.md)\n",
            "workshop/notes.md": "parent's notes",
            "workshop/tasks/bench.md": "---\nstatus: todo\nmilestone: v1\n---\n# Bench\n",
            "workshop/rc-airplane/README.md": "---\ntype: project\nmilestones: maiden\n---\n# RC airplane\n\n"
                                              "## Sub-projects\n\n- [ESC](/workshop/rc-airplane/esc/)\n",
            "workshop/rc-airplane/tasks/esc-setup.md": "---\nstatus: done\nmilestone: v1\nepic: Build\n---\n# ESC setup\n",
            "workshop/rc-airplane/tasks/wing/README.md": "---\nstatus: todo\n---\n# Wing\n",
            "workshop/rc-airplane/esc/README.md": "---\ntype: project\n---\n# ESC\n",
            "workshop/rc-airplane/esc/tasks/solder.md": "---\nstatus: todo\nmilestone: maiden\n"
                                                        "blocked-by: workshop/rc-airplane/esc-setup\n---\n# Solder\n",
            "workshop/stray/README.md": "---\ntype: project\n---\n# Not listed anywhere\n",
            "workshop/stray/tasks/x.md": "# X\n",
            "hobby/boat/README.md": "---\ntype: project\n---\n# Boat\n",
            "hobby/boat/tasks/hull.md": "---\nstatus: todo\nmilestone: v1\nrelated: bench\n---\n# Hull\n",
            "other/README.md": "---\ntype: project\n---\n# Other\n",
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
        err, listed = self.call(mcp, "list_projects")
        self.assertFalse(err, listed)
        # listed sub-projects wherever they are (relative, `../`, root-absolute); a folder that is only nested is not one
        self.assertEqual({p["name"]: p["parent"] for p in listed["projects"]}, {
            "hobby": None, "hobby/boat": "workshop", "other": None, "workshop": None,
            "workshop/rc-airplane": "workshop", "workshop/rc-airplane/esc": "workshop/rc-airplane"})
        err, project = self.call(mcp, "get_project", project="workshop")
        self.assertFalse(err, project)
        self.assertEqual([(s["name"], s["total"], s["done"]) for s in project["sub_projects"]],
                         [("hobby/boat", 1, 0), ("workshop/rc-airplane", 2, 1)])
        self.assertEqual(project["task_count"], 1)  # its own tasks/ only, never a nested sub-project's
        v1 = {m["name"]: m for m in project["milestones"]}["v1"]
        self.assertEqual((v1["total"], v1["done"], v1["from_sub_projects"]), (3, 1, 2))
        err, esc = self.call(mcp, "get_project", project="workshop/rc-airplane/esc")
        self.assertEqual(esc["parent"], "workshop/rc-airplane")
        self.assertEqual(sorted((m["name"], m.get("inherited_from")) for m in esc["milestones"]),
                         [("maiden", "workshop/rc-airplane"), ("v1", "workshop")])
        self.assertTrue(self.call(mcp, "get_project", project="workshop/stray")[0])

    def test_parent_field_wins_and_cycles_are_ignored(self):
        with open(os.path.join(self.root, "hobby", "boat", "README.md"), "w") as f:
            f.write("---\ntype: project\nparent: other\n---\n# Boat\n")
        with open(os.path.join(self.root, "workshop", "rc-airplane", "esc", "README.md"), "w") as f:
            f.write("---\ntype: project\n---\n# ESC\n\n## Sub-projects\n\n- [Up](../)\n")
        parents = server.Workspace(self.root).project_parents()
        self.assertEqual(parents["hobby/boat"], "other")
        self.assertEqual((parents["workshop/rc-airplane"], parents["workshop/rc-airplane/esc"]), ("workshop", "workshop/rc-airplane"))

    def test_tasks(self):
        mcp = server.McpServer(server.Workspace(self.root))
        err, own = self.call(mcp, "list_tasks", project="workshop")
        self.assertEqual([t["title"] for t in own["tasks"]], ["Bench"])
        err, every = self.call(mcp, "list_tasks", project="workshop", include_sub_projects=True)
        self.assertEqual(sorted(t["title"] for t in every["tasks"]), ["Bench", "ESC setup", "Hull", "Solder", "Wing"])
        err, rc = self.call(mcp, "list_tasks", project="workshop/rc-airplane")
        self.assertEqual(sorted(t["title"] for t in rc["tasks"]), ["ESC setup", "Wing"])
        # relations across nested projects resolve on both sides
        err, esc = self.call(mcp, "list_tasks", project="workshop/rc-airplane/esc")
        solder = esc["tasks"][0]
        self.assertEqual((solder["blocked"], [r["path"] for r in solder["blocked_by"]]),
                         (False, ["workshop/rc-airplane/tasks/esc-setup.md"]))
        self.assertEqual(solder["missing_relations"], [])
        err, boat = self.call(mcp, "list_tasks", project="hobby/boat")
        self.assertEqual(boat["tasks"][0]["missing_relations"], ["bench"])  # a bare name is this project's own
        # create and update in a nested project; a relation is written as project-path/slug
        err, made = self.call(mcp, "create_task", project="workshop/rc-airplane", title="Prop", milestone="v1",
                              blocked_by=["wing", "workshop/rc-airplane/esc/solder"])
        self.assertFalse(err, made)
        self.assertEqual(made["path"], "workshop/rc-airplane/tasks/prop.md")
        self.assertIn("blocked-by: wing, workshop/rc-airplane/esc/solder\n", self.slurp(made["path"]))
        self.assertIn("- [Prop](tasks/prop.md)", self.slurp("workshop/rc-airplane/README.md"))
        err, task = self.call(mcp, "update_task", path="workshop/rc-airplane/esc/tasks/solder.md",
                              fields={"status": "done", "related": ["hobby/boat/hull"]})
        self.assertFalse(err, task)
        self.assertEqual(task["related"][0]["project"], "hobby/boat")
        err, message = self.call(mcp, "update_task", path="workshop/rc-airplane/tasks/wing/README.md",
                                 fields={"blocked_by": ["prop"]})
        self.assertTrue(err)  # prop is already blocked by wing
        err, split = self.call(mcp, "split_task", path="workshop/rc-airplane/tasks/wing/README.md", steps=["Cut ribs"])
        self.assertFalse(err, split)
        self.assertTrue(self.call(mcp, "update_task", path="workshop/stray/tasks/x.md", fields={"status": "todo"})[0])

    def test_engine_tools(self):
        mcp = server.McpServer(server.Workspace(self.root))
        err, review = self.call(mcp, "review_project", project="workshop/rc-airplane", today="2026-12-13")
        self.assertFalse(err, review)
        self.assertEqual(review["project"], "workshop/rc-airplane")
        err, nxt = self.call(mcp, "whats_next", today="2026-12-13")
        self.assertFalse(err, nxt)
        self.assertIn("workshop/rc-airplane/esc", [p["project"] for p in nxt["projects"]])
        err, goal = self.call(mcp, "set_goal", project="workshop/rc-airplane", value=4, dry_run=True)
        self.assertFalse(err, goal)
        err, plan = self.call(mcp, "plan_milestone", project="workshop/rc-airplane", milestone="maiden", due="2027-01-10", dry_run=True)
        self.assertFalse(err, plan)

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
        err, listed = self.call(mcp, "list_projects")
        self.assertEqual([p["name"] for p in listed["projects"]], ["workshop/rc-airplane", "workshop/rc-airplane/esc"])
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
        self.assertTrue(self.call(mcp, "get_project", project="workshop")[0])
        err, tasks = self.call(mcp, "list_tasks", project="workshop/rc-airplane/esc")
        self.assertEqual(tasks["tasks"][0]["blocked_by"][0]["path"], "workshop/rc-airplane/tasks/esc-setup.md")
        # a symlink inside the sub-project that points at the parent's files stays out
        os.symlink(os.path.join(self.root, "workshop", "tasks"), os.path.join(self.root, "workshop", "rc-airplane", "up"))
        self.assertTrue(self.call(mcp, "read_file", path="workshop/rc-airplane/up/bench.md")[0])
        # a parent narrowed through the endpoint reaches a listed sub-project in another folder
        err, boat = self.call(server.McpServer(ws.narrowed("workshop")), "list_tasks", project="hobby/boat")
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
        task = self.mcp.call_tool("list_tasks", {"project": "alpha"})["structuredContent"]["tasks"]
        self.assertEqual({t["path"]: t["sha256"] for t in task}["alpha/tasks/one.md"], files["alpha/tasks/one.md"]["sha256"])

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
        self.assertEqual([e["name"] for e in events], ["task.created", "task.updated"])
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
            dict(name="task.deleted"), dict(params={"colour": "red"}), dict(params={"project": "beta"}),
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
        self.assertFalse(call("create_task", project="alpha", title="Mine", tags=["x"])["isError"])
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

    def put(self, path, text, headers):
        """Save a file the way the browser app does; returns the new ETag."""
        req = Request("http://127.0.0.1:%d/api/files?path=%s" % (self.port, path), method="PUT", data=text.encode(),
                      headers=dict({"X-Taski": "1"}, **headers))
        with urlopen(req) as res:
            return res.headers["ETag"]

    def test_streams_saves_from_the_browser_app_and_write_file(self):
        res = self.open("/mcp?project=alpha")
        task = "---\ntype: task\nstatus: todo\npriority: normal\n---\n\n# Saved\n"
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
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "a", "tags": ["x"]})
        self.assertEqual(self.next_event(created_only)[1]["params"]["data"]["title"], "b")
        self.assertEqual(self.next_event(created_only)[1]["params"]["data"]["title"], "a")
        self.assertEqual(self.next_event(alpha_endpoint)[1]["params"]["data"]["title"], "u")
        self.assertEqual(self.next_event(alpha_endpoint)[1]["params"]["data"]["title"], "a")
        tagged = self.open("/mcp?tag=x")
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "untagged"})
        server.emit_mcp_event("task.created", {"project": "alpha", "title": "tagged", "tags": ["x"]})
        self.assertEqual(self.next_event(tagged)[1]["params"]["data"]["title"], "tagged")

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
        for route in ("/mcp?event=task.deleted", "/mcp?colour=red"):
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
