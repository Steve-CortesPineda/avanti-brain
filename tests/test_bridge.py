import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "eve_bridge.py"


class BridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.local = self.base / "local"
        self.remote = self.base / "remote"
        self.env = {"HOME": str(self.local), "PATH": str(self.base) + os.pathsep + os.environ["PATH"],
                    "EVE_AGENT": "writer"}
        self.cli = self.local / ".local/bin/eve-bridge"
        for home in (self.local, self.remote):
            subprocess.run([sys.executable, str(SOURCE), "install"],
                           env=dict(self.env, HOME=str(home)), check=True, capture_output=True)
        fake = self.base / "ssh"
        fake.write_text("""#!/bin/sh
[ "$FAKE" != offline ] || exit 255
if [ "$FAKE" = malformed ]; then echo '{}'; exit; fi
export HOME="$REMOTE"
if [ "$FAKE" = lost ]; then
    "$HOME/.local/bin/eve-bridge" serve >/dev/null
    exit 255
fi
exec "$HOME/.local/bin/eve-bridge" serve
""")
        fake.chmod(0o700)

    def call(self, *args, code=0, stdin="", **env):
        result = subprocess.run([str(self.cli), *args], text=True, input=stdin,
                                env=dict(self.env, REMOTE=str(self.remote), **env),
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout

    def test_installer(self):
        self.assertEqual(self.call("--version").strip(), "0.1.0")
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
        self.assertEqual(len(replies[1]["tools"]), 8)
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
