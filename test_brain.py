#!/usr/bin/env python3
"""Tests for the Living Brain. Run: python3 test_brain.py
Uses a temporary database and the sample notes in examples/notes, so it never touches
your real index or your own notes."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
TMP = tempfile.mkdtemp(prefix="brain-test-")
os.environ["BRAIN_ROOT"] = str(HERE / "examples" / "notes")
os.environ["BRAIN_SOURCES"] = str(HERE / "sources.txt")
os.environ["BRAIN_SYNC_DIR"] = os.path.join(TMP, "synced")
os.environ.pop("BRAIN_LOCAL_WORDS", None)
os.environ.pop("BRAIN_AUDIENCE", None)
os.environ["BRAIN_DB"] = os.path.join(TMP, "brain.db")
os.environ["BRAIN_INBOX"] = os.path.join(TMP, "inbox")
os.environ["BRAIN_NO_WAL"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(HERE))
import brain  # noqa: E402


def atom_count():
    conn = brain.connect()
    n = conn.execute("SELECT COUNT(*) FROM atoms").fetchone()[0]
    conn.close()
    return n


class BrainTests(unittest.TestCase):
    def test_01_reindex_is_repeatable_and_clean(self):
        s1 = brain.reindex()
        self.assertEqual(s1["files"], 10)
        self.assertGreaterEqual(s1["atoms"], 10)
        self.assertEqual(s1["skipped_secret"], 0, "a sample note tripped the secret scanner")
        s2 = brain.reindex()
        self.assertEqual(s1["atoms"], s2["atoms"])

    def test_02_known_questions_find_the_right_file(self):
        cases = {
            "null socket E042": "widgetc-null-socket-error",
            "database lock timeout network drive": "gizmo-db-lock-timeout",
            "sprocket push retry timeout": "sprocket-cli-retry-flag",
            "rename fast flag quick": "widgetc-upgrade-notes",
            "build hangs warming cache": "acme-widgets-setup",
            "embeddings meaning search": "semantic-search-later",
        }
        for query, expected in cases.items():
            hits = brain.recall(query, k=5)
            self.assertTrue(any(expected in h["source"] for h in hits),
                            "%r: expected %s in %s" % (query, expected, [h["source"] for h in hits]))

    def test_03_cloud_audience_excludes_local_only(self):
        q = "vendor release date NDA Client Alpha audit"
        cloud = brain.recall(q, k=10, audience="cloud")
        self.assertTrue(all(not h["local_only"] for h in cloud))
        local = brain.recall(q, k=10, audience="local")
        srcs = {h["source"] for h in local if h["local_only"]}
        self.assertIn("private/client-alpha-notes.md", srcs)  # whole file held back by its rule
        self.assertIn("guides/vendor-roadmap.md", srcs)       # one section held back by LOCAL_PATTERNS
        public = brain.recall("public changelog incremental builds", audience="cloud")
        self.assertTrue(any(h["source"] == "guides/vendor-roadmap.md" for h in public))

    def test_03b_status_from_rules_and_front_matter(self):
        by_src = {}
        for q in ("null socket", "sprocket retry", "warming cache", "dashboard plugin build times"):
            for h in brain.recall(q, k=3):
                by_src[h["source"]] = h["status"]
        self.assertEqual(by_src["findings/widgetc-null-socket-error.md"], "verified")
        self.assertEqual(by_src["findings/sprocket-cli-retry-flag.md"], "verified")
        self.assertEqual(by_src["guides/acme-widgets-setup.md"], "unverified")
        self.assertEqual(by_src["ideas/widget-dashboard-plugin.md"], "idea")

    def test_04_version_matching(self):
        self.assertTrue(brain.ver_matches(">=0.22", "0.23"))
        self.assertFalse(brain.ver_matches(">=0.24", "0.23"))
        self.assertTrue(brain.ver_matches("0.23.0", "0.23"))
        self.assertFalse(brain.ver_matches("0.22", "0.23"))
        v = brain.extract_versions("needs python >= 3.11, tested on widgetc 1.4.2 and node v22.4.0")
        self.assertIn(">=3.11", v["python"])
        self.assertEqual(v["widgetc"], ["1.4.2"])
        self.assertEqual(v["node"], ["22.4.0"])
        self.assertEqual(brain.parse_version_list("sprocket 0.9.3, node >=22"),
                         {"sprocket": ["0.9.3"], "node": [">=22"]})
        self.assertEqual(brain.parse_tool_version("widgetc 1.3"), ("widgetc", "1.3"))
        hits = brain.recall("null socket sprocket section", tool_version="widgetc 1.3")
        top = [h for h in hits if h["source"] == "findings/widgetc-null-socket-error.md"][0]
        self.assertTrue(top["version_mismatch"])
        hits = brain.recall("null socket sprocket section", tool_version="widgetc 1.4")
        top = [h for h in hits if h["source"] == "findings/widgetc-null-socket-error.md"][0]
        self.assertFalse(top["version_mismatch"])

    def test_05_remember_recall_retire(self):
        path, n = brain.remember("The frobnicator widget needs the zebra flag.", title="zebra flag test",
                                 versions="widgetc 1.4.2")
        self.assertIn("versions: widgetc 1.4.2", path.read_text())
        self.assertTrue(path.exists())
        self.assertEqual(n, 1)
        hits = brain.recall("frobnicator zebra")
        self.assertTrue(hits and hits[0]["source"].startswith("inbox/"))
        self.assertEqual(hits[0]["status"], "unverified")
        brain.retire(hits[0]["id"], "test")
        self.assertFalse(brain.recall("frobnicator zebra"))
        brain.reindex()  # the note is re-read from disk but must stay retired
        self.assertFalse(brain.recall("frobnicator zebra"))
        self.assertEqual(brain.sync_inbox(), 1)
        self.assertTrue((Path(os.environ["BRAIN_SYNC_DIR"]) / path.name).exists())

    def test_06_remember_refuses_secrets(self):
        words = " ".join("word%d" % i for i in range(12))
        with self.assertRaises(ValueError):
            brain.remember("mnemonic: " + words)

    def test_07_mcp_handshake_and_tools(self):
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "recall", "arguments": {"query": "null socket E042", "k": 2}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        ]
        proc = subprocess.run([sys.executable, "-I", str(HERE / "brain.py"), "serve"],
                              input="\n".join(json.dumps(m) for m in msgs) + "\n",
                              capture_output=True, text=True, timeout=60, env=os.environ.copy())
        out = {}
        for line in proc.stdout.splitlines():
            r = json.loads(line)  # every stdout line must be valid JSON-RPC
            out[r["id"]] = r
        self.assertEqual(out[1]["result"]["serverInfo"]["name"], "living-brain")
        self.assertEqual(out[1]["result"]["protocolVersion"], "2025-03-26")
        names = {t["name"] for t in out[2]["result"]["tools"]}
        self.assertEqual(names, {"recall", "remember", "retire", "reindex", "stats"})
        self.assertFalse(out[3]["result"]["isError"])
        self.assertIn("null socket", out[3]["result"]["content"][0]["text"].lower())
        self.assertIn("error", out[4])
        self.assertEqual(out[5]["result"], {})
        self.assertEqual(len(out), 5)

    def test_08_missing_notes_folder_leaves_index_alone(self):
        before = atom_count()
        env = os.environ.copy()
        env["BRAIN_ROOT"] = os.path.join(TMP, "no-such-drive")
        proc = subprocess.run([sys.executable, "-I", str(HERE / "brain.py"), "reindex"],
                              capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not reachable", proc.stderr)
        self.assertEqual(atom_count(), before)
        # search still works with the notes folder gone
        env2 = env.copy()
        proc2 = subprocess.run([sys.executable, "-I", str(HERE / "brain.py"), "recall", "null socket E042"],
                               capture_output=True, text=True, timeout=60, env=env2)
        self.assertEqual(proc2.returncode, 0)
        self.assertIn("null socket", proc2.stdout.lower())

    def test_09_access_log_records_recalls(self):
        conn = brain.connect()
        n = conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
        conn.close()
        self.assertGreater(n, 5)


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        import dashboard
        cls.dash = dashboard
        cls.srv = dashboard.make_server(brain, "127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()
        if atom_count() == 0:
            brain.reindex()
        brain.recall("null socket E042")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path, host=None, method="GET"):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host or "127.0.0.1:%d" % self.port)
        c.endheaders()
        r = c.getresponse()
        body = r.read().decode("utf-8")
        c.close()
        return r.status, body

    def j(self, path):
        code, body = self.get(path)
        self.assertEqual(code, 200, body)
        return json.loads(body)

    def test_page(self):
        code, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("Living Brain", body)
        self.assertNotIn("innerHTML", body)
        self.assertNotIn("https://", body)
        self.assertIn('id="themeBtn"', body)
        self.assertIn("data-theme=hud", body)

    def test_stats_add_up(self):
        s = self.j("/api/stats")
        self.assertEqual(sum(s["by_status"].values()), s["total"])
        self.assertEqual(s["total"], atom_count())
        self.assertGreater(s["recalls"], 0)

    def test_atoms_filters(self):
        r = self.j("/api/atoms?q=socket")
        self.assertGreater(r["total"], 0)
        self.assertTrue(any("ocket" in (a["title"] + a["snippet"]) for a in r["items"]))
        v = self.j("/api/atoms?status=verified")
        self.assertTrue(all(a["status"] == "verified" for a in v["items"]))
        self.assertEqual(self.j("/api/atoms?local=1")["total"], self.j("/api/stats")["local_only"])
        self.assertEqual(self.j("/api/atoms?undated=1")["total"], self.j("/api/stats")["undated"])
        self.assertLessEqual(len(self.j("/api/atoms?limit=9999")["items"]), 200)
        self.assertEqual(self.j("/api/atoms?q=%22%27--")["total"], 0)

    def test_atom_detail(self):
        a = self.j("/api/atoms?limit=1")["items"][0]
        d = self.j("/api/atom?id=" + a["id"])
        self.assertTrue(d["body"])
        code, _ = self.get("/api/atom?id=nope")
        self.assertEqual(code, 404)

    def test_inbox_and_log(self):
        i = self.j("/api/inbox")
        for k in ("root_reachable", "ssd_files", "unsynced", "items"):
            self.assertIn(k, i)
        log = self.j("/api/log")
        self.assertTrue(any(x["query"] == "null socket E042" for x in log["items"]))

    def test_graph_and_charts(self):
        g = self.j("/api/graph")
        self.assertGreater(len(g["nodes"]), 0)
        ids = {n["id"] for n in g["nodes"]}
        for e in g["edges"]:
            self.assertIn(e["a"], ids)
            self.assertIn(e["b"], ids)
            self.assertIn(e["type"], ("ref", "co"))
        self.assertEqual(sum(n["n"] for n in g["nodes"]), self.j("/api/stats")["total"] - self.j("/api/stats")["retired"])
        c = self.j("/api/charts")
        self.assertEqual(len(c["recalls_by_day"]), 30)
        self.assertEqual(sum(x["n"] for x in c["added"]), sum(self.j("/api/stats")["by_status"].values()) - self.j("/api/stats")["retired"])
        for f in c["folders"]:
            self.assertEqual(f["total"], f["verified"] + f["unverified"] + f["idea"])

    def test_folder_filter(self):
        c = self.j("/api/charts")
        f = c["folders"][0]
        r = self.j("/api/atoms?folder=" + f["folder"].replace(" ", "%20") + "&limit=200")
        self.assertEqual(r["total"], f["total"])
        self.assertTrue(all(a["source"].startswith(f["folder"] + "/") or f["folder"] == "(top level)" for a in r["items"]))

    def test_locked_down(self):
        self.assertEqual(self.get("/api/stats", host="evil.example")[0], 403)
        self.assertEqual(self.get("/api/stats", host="evil.example:80")[0], 403)
        self.assertEqual(self.get("/api/stats", host="localhost:%d" % self.port)[0], 200)
        self.assertEqual(self.get("/api/stats", method="POST")[0], 405)
        self.assertEqual(self.get("/api/stats", method="DELETE")[0], 405)
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")
        with self.assertRaises(ValueError):
            self.dash.make_server(brain, "0.0.0.0", 0)

    def test_read_only(self):
        conn = brain.connect()
        before = conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
        conn.close()
        for p in ("/", "/api/stats", "/api/atoms?q=socket", "/api/inbox", "/api/log", "/api/graph", "/api/charts"):
            self.get(p)
        conn = brain.connect()
        after = conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
        conn.close()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
