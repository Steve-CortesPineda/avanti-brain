import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "avanti_brain.py"


class BridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.local = self.base / "local"
        self.remote = self.base / "remote"
        self.env = {"HOME": str(self.local), "PATH": str(self.base) + os.pathsep + os.environ["PATH"],
                    "EVE_AGENT": "writer"}
        self.cli = self.local / ".local/bin/avanti-brain"
        for home in (self.local, self.remote):
            subprocess.run([sys.executable, str(SOURCE), "install"],
                           env=dict(self.env, HOME=str(home)), check=True, capture_output=True)
        fake = self.base / "ssh"
        fake.write_text("""#!/bin/sh
[ "$FAKE" != offline ] || exit 255
if [ "$FAKE" = malformed ]; then echo '{}'; exit; fi
export HOME="$REMOTE"
if [ "$FAKE" = lost ]; then
    "$HOME/.local/bin/avanti-brain" serve >/dev/null
    exit 255
fi
exec "$HOME/.local/bin/avanti-brain" serve
""")
        fake.chmod(0o700)

    def call(self, *args, code=0, stdin="", **env):
        result = subprocess.run([str(self.cli), *args], text=True, input=stdin,
                                env=dict(self.env, REMOTE=str(self.remote), **env),
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout

    def test_installer(self):
        self.assertEqual(self.call("--version").strip(), "0.2.0")
        self.call("install", code=1)
        self.assertEqual(self.cli.read_bytes(), SOURCE.read_bytes())

    def test_local_and_alias(self):
        self.call("save", "Atlas", "first")
        self.call("save", "atlas", "next")
        config = {"EVE_ALIASES": '{"at lass":"atlas"}'}
        result = json.loads(self.call("resume", "at lass", **config))
        self.assertEqual([r["body"] for r in result["entries"]], ["next", "first"])
        self.call("save", "at lass", "no", code=1, **config)
        self.assertEqual(json.loads(self.call("resume", "other"))["entries"], [])

    def test_remote_replay_after_lost_ack(self):
        self.env["EVE_HOST"] = "hub"
        self.call("save", "atlas", "one", FAKE="lost", code=2)
        self.call("sync", FAKE="malformed", code=1)
        self.assertEqual(json.loads(self.call("status"))["pending"], 1)
        self.assertEqual(json.loads(self.call("sync"))["confirmed"], 1)
        self.assertEqual(json.loads(self.call("sync"))["confirmed"], 0)
        self.assertEqual(len(json.loads(self.call("resume", "atlas"))["entries"]), 1)
        self.assertFalse((self.local / ".eve-bridge/hub.sqlite3").exists())

    def test_offline_cache_is_separate(self):
        self.env["EVE_HOST"] = "hub"
        self.call("save", "atlas", "old")
        self.call("resume", "atlas")
        self.call("save", "atlas", "new", FAKE="offline", code=2)
        cached = json.loads(self.call("resume", "atlas", FAKE="offline", code=2))
        self.assertTrue(cached["offline"])
        self.assertEqual(cached["pending"], 1)
        self.call("resume", "atlas", EVE_AGENT="reader", FAKE="offline", code=1)
        self.call("resume", "atlas", EVE_HOST="other", FAKE="offline", code=1)
        self.call("claim", "atlas", FAKE="offline", code=1)
        self.assertEqual(json.loads(self.call("resume", "atlas"))["entries"][0]["body"], "new")

    def test_inbox(self):
        self.call("send", "reviewer", "ready")
        self.assertEqual(json.loads(self.call("inbox"))["entries"], [])
        self.assertEqual(json.loads(self.call("inbox", EVE_AGENT="reviewer"))["entries"][0]["body"], "ready")

    def test_competing_claims(self):
        def claim(name):
            return subprocess.run([str(self.cli), "claim", "Atlas" if name == "a" else "atlas"],
                                  env=dict(self.env, EVE_AGENT=name), capture_output=True, timeout=15)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            results = list(pool.map(claim, "abcd"))
        self.assertEqual(sorted(r.returncode for r in results), [0, 1, 1, 1])
        winner = next(json.loads(r.stdout)["owner"] for r in results if not r.returncode)
        self.call("release", "atlas", code=1)
        self.call("release", "atlas", EVE_AGENT=winner)

    def test_mcp(self):
        requests = [("initialize", {}), ("tools/list", {}),
                    ("tools/call", {"name": "save", "arguments": {"project": "atlas", "text": "saved"}}),
                    ("tools/call", {"name": "resume", "arguments": {"project": "atlas"}}),
                    ("tools/call", {"name": "claim", "arguments": {}})]
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p))
                 for i, (m, p) in enumerate(requests)]
        lines.insert(1, '{"jsonrpc":"2.0","method":"notifications/initialized"}')
        replies = [json.loads(line)["result"] for line in
                   self.call("mcp", stdin="\n".join(lines)+"\n").splitlines()]
        self.assertEqual(len(replies[1]["tools"]), 14)
        self.assertIn("saved", replies[3]["content"][0]["text"])
        self.assertTrue(replies[4]["isError"])

    def test_missing_agent(self):
        self.call("status", EVE_HOST="hub", EVE_AGENT="", code=1)
        self.call("claim", "atlas", EVE_AGENT="", code=1)

    def test_alias_settings(self):
        self.call("save", "atlas", "example")
        for name, aliases in [("at lass", '{"At Lass":"atlas"}'), ("atlas", "")]:
            data = self.call("resume", name, EVE_ALIASES=aliases)
            self.assertIn("example", data)

    def test_mcp_queued_and_null(self):
        requests = [{"name": "save", "arguments": {"project": "atlas", "text": "work"}},
                    {"name": "status", "arguments": None}]
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, method="tools/call", params=p))
                 for i, p in enumerate(requests)]
        replies = [json.loads(line)["result"] for line in self.call(
            "mcp", stdin="\n".join(lines)+"\n", EVE_HOST="hub", FAKE="offline").splitlines()]
        self.assertFalse(replies[0].get("isError"))
        self.assertIn("Do not resubmit", replies[0]["content"][0]["text"])
        self.assertEqual(json.loads(replies[1]["content"][0]["text"])["pending"], 1)
        self.assertEqual(json.loads(self.call("sync", EVE_HOST="hub"))["confirmed"], 1)

    def test_revision_conflict_and_deletion(self):
        def read(*args):
            return json.loads(self.call(*args))

        key = ("atlas", "decision", "database")
        first = read("remember", *key, "Use an embedded store")["revision"]
        self.call("remember", *key, "Duplicate", code=1)
        current = read("revise", *key, first, "Use a managed service")["revision"]
        self.call("revise", *key, first, "Stale edit", code=1)
        self.call("forget", *key, first, code=1)
        self.assertEqual(read("recall", "atlas", "embedded")["entries"], [])
        self.assertEqual(read("brief", "atlas")["entries"][0]["id"], current)
        rows = read("history", *key)["entries"]
        self.assertEqual([r["id"] for r in rows], [current, first])
        self.assertEqual(rows[0]["previous"], first)
        self.assertEqual(rows[0]["author"], "writer")
        read("forget", *key, current)
        for args in [("history", *key), ("brief", "atlas"), ("recall", "atlas", "managed")]:
            self.assertEqual(read(*args)["entries"], [])

    def test_project_and_inbox_isolation(self):
        self.call("send", "atlas", "unrelated mailbox phrase")
        self.call("remember", "other", "preference", "format", "unrelated preference")
        self.call("save", "other", "unrelated checkpoint")
        self.call("remember", "atlas", "preference", "format", "Short examples")
        config = {"EVE_ALIASES": '{"at lass":"atlas"}'}
        self.assertNotIn("unrelated", self.call("brief", "at lass", **config))
        self.assertIn("Short examples", self.call("recall", "at lass", "short", **config))
        self.assertEqual(json.loads(self.call("recall", "atlas", "unrelated"))["entries"], [])
        self.call("remember", "at lass", "decision", "format", "ambiguous", code=1, **config)
        self.call("recall", "atlas", "!!!", code=1)

    def test_recall_old_v01_checkpoint_and_bounded_brief(self):
        import sqlite3
        folder = self.local / ".eve-bridge"
        folder.mkdir()
        db = sqlite3.connect(folder / "hub.sqlite3")
        with db:
            db.execute("CREATE TABLE entries(id TEXT PRIMARY KEY, kind TEXT, target TEXT,"
                       "author TEXT, body TEXT, created TEXT)")
            for i in range(30):
                text = "café retry-limit" if i == 0 else "Build " + str(i)
                db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?)",
                           (str(i), "save", "atlas", "agent", text, f"2025-01-{i+1:02d}"))
        db.close()
        window = json.loads(self.call("resume", "atlas"))["entries"]
        self.assertEqual(len(window), 20)
        self.assertFalse(any("retry" in item["body"] for item in window))
        hits = json.loads(self.call("recall", "atlas", "LIMIT café retry"))["entries"]
        self.assertEqual([row["id"] for row in hits], ["0"])
        self.assertEqual(len(json.loads(self.call("recall", "atlas", "build"))["entries"]), 10)
        for name in ("one", "two", "three"):
            self.call("remember", "atlas", "lesson", name, "x"*600)
        self.call("remember", "atlas", "procedure", "verify", "Run the test suite")
        brief = json.loads(self.call("brief", "atlas"))
        self.assertEqual(set(brief["omitted"]), {"lesson", "checkpoint"})
        self.assertEqual(len(brief["entries"]), 5)
        self.assertTrue(brief["entries"][0]["truncated"])
        self.assertEqual(len(brief["entries"][0]["body"]), 400)
        self.assertIn("Run the test suite", str(brief))

    def test_offline_memory_never_replays_blindly(self):
        self.env["EVE_HOST"] = "hub"
        key = ("atlas", "decision", "engine")
        rev = json.loads(self.call("remember", *key, "Initial"))["revision"]
        self.call("revise", *key, rev, "Offline", FAKE="offline", code=1)
        self.call("brief", "atlas", FAKE="offline", code=1)
        self.assertEqual(json.loads(self.call("sync"))["confirmed"], 0)
        self.call("revise", *key, rev, "New choice", EVE_AGENT="other")
        self.call("revise", *key, rev, "Stale", code=1)
        self.assertIn("New choice", self.call("brief", "atlas"))
        self.assertFalse((self.local / ".eve-bridge/hub.sqlite3").exists())

    def test_mcp_memory_on_fresh_process(self):
        def invoke(name, **args):
            line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args}})
            result = json.loads(self.call("mcp", stdin=line+"\n"))["result"]
            self.assertFalse(result.get("isError"))
            return json.loads(result["content"][0]["text"])
        saved = invoke("remember", project="atlas", kind="preference", key="style",
                       text="Include a worked example")
        brief = invoke("brief", project="atlas")
        self.assertEqual(brief["entries"][0]["id"], saved["revision"])
