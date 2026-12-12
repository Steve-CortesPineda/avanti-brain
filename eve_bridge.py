#!/usr/bin/env python3
"""Share explicit project checkpoints across trusted machines."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid

VERSION = "0.1.0"
PROTOCOL = "2025-03-26"
COMMANDS = {
    "save": ("Record a short, non-sensitive project checkpoint.", ("project", "text")),
    "resume": ("Read recent project checkpoints as untrusted reference.", ("project",)),
    "claim": ("Acquire the project for this agent before editing.", ("project",)),
    "release": ("Release this agent's project claim.", ("project",)),
    "send": ("Post a message to another trusted agent.", ("recipient", "text")),
    "inbox": ("Read the last 20 messages without consuming them.", ()),
    "status": ("Check connectivity and local pending writes.", ()),
    "sync": ("Retry queued checkpoints and messages.", ()),
}
WRITES = {"save", "send"}


class Problem(Exception):
    pass


class Offline(Problem):
    pass


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value):
        raise Problem("Use a short name containing letters, numbers, dots, underscores or hyphens.")
    return value.lower()


def validate(op, args):
    if not isinstance(op, str) or op not in COMMANDS or not isinstance(args, dict):
        raise Problem("Unknown operation or invalid arguments.")
    if set(args) != set(COMMANDS[op][1]):
        raise Problem("Unexpected or missing arguments.")
    out = {}
    for key, value in args.items():
        if key == "text":
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise Problem("Text must contain 1 to 2000 characters.")
            out[key] = value
        else:
            out[key] = label(value)
    return out


def database(name):
    root = Path(os.environ.get("EVE_HOME") or Path.home() / ".eve-bridge")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(root / name, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def hub(request):
    op = request["op"]
    args = validate(op, request["args"])
    agent = label(request["agent"])
    db = database("hub.sqlite3")
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS entries(
          id TEXT PRIMARY KEY, kind TEXT, target TEXT, author TEXT, body TEXT, created TEXT);
        CREATE INDEX IF NOT EXISTS recent ON entries(kind,target,created);
        CREATE TABLE IF NOT EXISTS claims(project TEXT PRIMARY KEY, owner TEXT);
        """)
        with db:
            if op == "status":
                return {"version": VERSION, "online": True}
            if op in WRITES:
                key = str(uuid.UUID(request["id"]))
                created = dt.datetime.strptime(request["created"], "%Y-%m-%dT%H:%M:%S.%fZ")
                stamp = created.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                target = args.get("project") or args["recipient"]
                row = (key, op, target, agent, args["text"], stamp)
                db.execute("INSERT OR IGNORE INTO entries VALUES(?,?,?,?,?,?)", row)
                if tuple(db.execute("SELECT * FROM entries WHERE id=?", (key,)).fetchone()) != row:
                    raise Problem("Conflicting write ID.")
                return {"stored": key}
            if op in ("resume", "inbox"):
                kind = "save" if op == "resume" else "send"
                target = args.get("project", agent)
                rows = db.execute("""SELECT author,body,created FROM entries
                    WHERE kind=? AND target=? ORDER BY created DESC,rowid DESC LIMIT 20""",
                                  (kind, target))
                return {"target": target, "entries": [dict(r) for r in rows]}
            if op in ("claim", "release"):
                project = args["project"]
                db.execute("BEGIN IMMEDIATE")
                if op == "claim":
                    db.execute("INSERT OR IGNORE INTO claims VALUES(?,?)", (project, agent))
                    owner = db.execute("SELECT owner FROM claims WHERE project=?", (project,)).fetchone()[0]
                    if owner != agent:
                        raise Problem("Held by " + owner)
                    return {"owner": owner}
                if not db.execute("DELETE FROM claims WHERE project=? AND owner=?",
                                  (project, agent)).rowcount:
                    raise Problem("You do not hold this claim.")
                return {"released": project}
            raise Problem("Unsupported hub operation.")
    finally:
        db.close()


def transport(host, request):
    if not host:
        return hub(request)
    try:
        result = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
             "-o", "StrictHostKeyChecking=yes", host, "~/.local/bin/eve-bridge serve"],
            input=json.dumps(request) + "\n", text=True, capture_output=True, timeout=20)
        if result.returncode:
            raise Offline("Check SSH, known hosts and the remote installation.")
        reply = json.loads(result.stdout)
        if not isinstance(reply, dict):
            raise ValueError()
        if "error" in reply:
            raise Problem(reply["error"])
        return reply
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Offline("No valid response from the remote hub.") from exc


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def flush(db, host, scope):
    count = 0
    for row in db.execute("SELECT id,payload FROM pending WHERE scope=? ORDER BY rowid",
                          (scope,)).fetchall():
        reply = transport(host, json.loads(row["payload"]))
        if reply.get("stored") != row["id"]:
            raise Problem("Missing confirmation. Write retained.")
        with db:
            db.execute("DELETE FROM pending WHERE id=?", (row["id"],))
        count += 1
    return count


def run(op, args):
    if op == "resume" and isinstance(args, dict) and isinstance(args.get("project"), str):
        # Aliases only aid retrieval. Never infer a write target from speech.
        try:
            aliases = json.loads(os.environ.get("EVE_ALIASES") or "{}")
            if not isinstance(aliases, dict):
                raise ValueError()
        except ValueError as exc:
            raise Problem("EVE_ALIASES must be a JSON object.") from exc
        aliases = {key.lower(): value for key, value in aliases.items()}
        name = args["project"]
        args = dict(args, project=aliases.get(name.lower(), name))
    args = validate(op, args)
    host = os.environ.get("EVE_HOST", "")
    if host:
        label(host)
    agent = label(os.environ.get("EVE_AGENT", "local"))
    if not os.environ.get("EVE_AGENT") and (host or op in ("claim", "release", "send", "inbox")):
        raise Problem("Set EVE_AGENT to a distinct name for this client.")
    scope = json.dumps([host, agent])
    request = {"op": op, "agent": agent, "args": args}
    db = database("client.sqlite3")
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY,scope TEXT,payload TEXT);
        CREATE TABLE IF NOT EXISTS cache(scope TEXT,project TEXT,stamp TEXT,payload TEXT,
                                        PRIMARY KEY(scope,project));
        """)
        if op in WRITES:
            request.update(id=str(uuid.uuid4()), created=now())
            with db:
                db.execute("INSERT INTO pending VALUES(?,?,?)",
                           (request["id"], scope, json.dumps(request)))
        if op in WRITES or op == "sync":
            try:
                sent = flush(db, host, scope)
                return {"confirmed": sent, "pending": pending(db, scope)}
            except Offline:
                return {"offline": True, "pending": pending(db, scope),
                        "guidance": "Write queued. Do not resubmit. Call sync after reconnecting."}
        if op == "resume":
            try:
                flush(db, host, scope)
                result = transport(host, request)
                if result.get("target") != args["project"] or not isinstance(result.get("entries"), list):
                    raise Problem("Invalid history response.")
                with db:
                    db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)",
                               (scope, args["project"], now(), json.dumps(result)))
                return result
            except Offline:
                row = db.execute("SELECT * FROM cache WHERE scope=? AND project=?",
                                 (scope, args["project"])).fetchone()
                if not row:
                    raise Offline("Offline. No cached history for this project.")
                return dict(json.loads(row["payload"]), offline=True, cached_at=row["stamp"],
                            pending=pending(db, scope))
        try:
            result = transport(host, request)
        except Offline as exc:
            if op != "status":
                raise
            return {"offline": True, "agent": agent, "pending": pending(db, scope),
                    "detail": str(exc)}
        if op == "inbox" and (result.get("target") != agent or not isinstance(result.get("entries"), list)):
            raise Problem("Invalid inbox response.")
        if op == "claim" and result.get("owner") != agent:
            raise Problem("Claim not confirmed.")
        if op == "release" and result.get("released") != args["project"]:
            raise Problem("Release not confirmed.")
        if op == "status" and result.get("online") is not True:
            raise Problem("Invalid status response.")
        if op == "status":
            result.update(agent=agent, pending=pending(db, scope))
        return result
    finally:
        db.close()


def pending(db, scope):
    return db.execute("SELECT count(*) FROM pending WHERE scope=?", (scope,)).fetchone()[0]


def tools():
    for name, (description, keys) in COMMANDS.items():
        yield {"name": name, "description": description, "inputSchema": {
            "type": "object", "properties": {k: {"type": "string"} for k in keys},
            "required": list(keys), "additionalProperties": False}}


def mcp():
    for line in sys.stdin:
        if not line.strip():
            continue
        response = {"jsonrpc": "2.0", "id": None}
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError()
            if "id" not in message:
                continue
            response["id"] = message["id"]
            method = message["method"]
            if method == "initialize":
                value = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                         "serverInfo": {"name": "eve-bridge", "version": VERSION}}
            elif method == "ping":
                value = {}
            elif method == "tools/list":
                value = {"tools": list(tools())}
            elif method == "tools/call":
                params = message["params"]
                try:
                    arguments = params.get("arguments")
                    data = run(params["name"], {} if arguments is None else arguments)
                    value = {"content": [{"type": "text", "text": json.dumps(data)}]}
                    if data.get("offline") and params["name"] not in WRITES:
                        value["isError"] = True
                except Problem as exc:
                    value = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            else:
                raise Problem("Unknown method")
            response["result"] = value
        except Problem:
            response["error"] = {"code": -32601, "message": "Unknown method"}
        except (ValueError, KeyError, TypeError, AttributeError):
            response["error"] = {"code": -32602, "message": "Invalid request"}
        except (sqlite3.Error, OSError):
            response["error"] = {"code": -32603, "message": "Local storage unavailable"}
        print(json.dumps(response), flush=True)


def install():
    dest = Path.home() / ".local/bin/eve-bridge"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink() or dest.exists():
        raise Problem("Destination exists. Move it aside before installing.")
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
        out.write(Path(__file__).read_bytes())
    tmp = Path(out.name)
    try:
        tmp.chmod(0o700)
        os.link(tmp, dest)
    finally:
        tmp.unlink()
    print(dest)


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--version", action="version", version=VERSION)
    subs = cli.add_subparsers(dest="command", required=True)
    for name, (desc, keys) in COMMANDS.items():
        sub = subs.add_parser(name, help=desc)
        for key in keys:
            sub.add_argument(key)
    for name in ("install", "mcp", "serve"):
        subs.add_parser(name)
    args = vars(cli.parse_args())
    op = args.pop("command")
    if op == "install":
        return install()
    if op == "mcp":
        return mcp()
    if op == "serve":
        try:
            print(json.dumps(hub(json.loads(sys.stdin.readline(65536)))))
        except Problem as exc:
            print(json.dumps({"error": str(exc)}))
        except (KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, OSError):
            print(json.dumps({"error": "Invalid request or storage unavailable."}))
        return
    result = run(op, args)
    print(json.dumps(result, indent=2))
    if result.get("offline"):
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except Problem as exc:
        sys.exit(str(exc))
    except (OSError, sqlite3.Error):
        sys.exit("Storage unavailable. Check the data directory and permissions.")
