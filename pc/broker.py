"""Hermes MCP and a short-lived SSH exchange for a single PC. Runs on the VPS."""
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid


ROOT = Path(__file__).resolve().parent
TTL = 900
CONTACT = 160
PICKUP = 150


@contextmanager
def db():
    conn = sqlite3.connect(ROOT / "pc.sqlite", timeout=5)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS pc(id INTEGER PRIMARY KEY, seen INTEGER, projects TEXT);
        CREATE TABLE IF NOT EXISTS capacity(id INTEGER PRIMARY KEY, seen INTEGER, ready INTEGER);
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, request_key TEXT UNIQUE, project TEXT, action TEXT,
            payload TEXT, state TEXT, created INTEGER, started INTEGER, result TEXT);
        CREATE TABLE IF NOT EXISTS routes(
            id TEXT PRIMARY KEY, sha TEXT, digest TEXT, heartbeat INTEGER, expires INTEGER);
    """)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE jobs SET state='stalled' WHERE state='running' AND started < ?",
                 (int(time.time()) - TTL,))
    now = int(time.time())
    conn.execute("UPDATE jobs SET state='stalled' WHERE state='vps' AND started<?", (now - 240,))
    conn.execute("""UPDATE jobs SET state='cancelled',payload='{}'
                    WHERE state IN ('queued','waiting','declined') AND action='verify'
                    AND id IN (SELECT id FROM routes WHERE heartbeat<?)""", (now - 30,))
    conn.execute("""UPDATE jobs SET state='waiting',payload='{}'
                    WHERE action='verify' AND state='queued'
                    AND id IN (SELECT id FROM routes WHERE expires<=?)""", (now,))
    with closing(conn), conn:
        yield conn


def pc_overview() -> dict:
    """PC availability, approved projects and recent jobs. Times are Unix seconds."""
    with db() as c:
        pc = c.execute("SELECT * FROM pc").fetchone()
        recent = c.execute("SELECT id,project,action,state,created FROM jobs ORDER BY rowid DESC LIMIT 10")
        return dict(recently_seen=bool(pc and time.time() - pc["seen"] < CONTACT),
                    last_seen=pc["seen"] if pc else None,
                    projects=json.loads(pc["projects"]) if pc else [],
                    recent=[dict(row) for row in recent])


def pc_submit(project: str, action: str, request_key: str, path: str = "",
              text: str = "", expected: str = "") -> dict:
    """Queue list, read, write, build or test. For write set expected to 'new' or a SHA256
    returned by read. Use a unique request_key, keeping it unchanged on redelivery.
    No commands, credentials or absolute paths. Runs only on the designated PC."""
    if action not in ("list", "read", "write", "build", "test"):
        raise ValueError("Unknown PC action")
    if not request_key.strip() or len(request_key) > 128:
        raise ValueError("Provide a short stable request_key")
    if bool(path) != (action in ("read", "write")) or len(path) > 180:
        raise ValueError("Provide a relative file path only for read/write")
    if action == "write":
        if not re.fullmatch("new|[a-f0-9]{64}", expected) or len(text.encode()) > 65536:
            raise ValueError("Check file revision and 64 KiB limit")
    elif text or expected:
        raise ValueError("Only write accepts file content or revision")
    payload = json.dumps(dict(path=path, text=text, expected=expected), ensure_ascii=False)
    with db() as c:
        row = c.execute("SELECT * FROM jobs WHERE request_key=?", (request_key,)).fetchone()
        if row:
            if (row["project"], row["action"], row["payload"]) != (project, action, payload):
                raise ValueError("Request key already in use")
            return dict(id=row["id"], state=row["state"])
        pc = c.execute("SELECT projects FROM pc").fetchone()
        if not pc or project not in json.loads(pc[0]):
            raise ValueError("Project not registered on PC")
        if c.execute("SELECT count(*) FROM jobs WHERE state='queued'").fetchone()[0] >= 32:
            raise ValueError("PC queue is full")
        ticket = uuid.uuid4().hex
        c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,'queued',?,NULL,NULL)",
                  (ticket, request_key, project, action, payload, int(time.time())))
        return dict(id=ticket, state="queued")


def pc_result(ticket: str) -> dict:
    """Read the status and result of a PC ticket. Check the exit code of builds and tests."""
    with db() as c:
        row = c.execute("SELECT id,project,action,state,result FROM jobs WHERE id=?", (ticket,)).fetchone()
        if not row:
            raise ValueError("Unknown PC ticket")
        return dict(dict(row), result=json.loads(row["result"]) if row["result"] else None)


def pc_cancel(ticket: str) -> dict:
    """Cancel a PC ticket before it is picked up."""
    with db() as c:
        if not c.execute("""UPDATE jobs SET state='cancelled',
                         payload=CASE WHEN action='verify' THEN '{}' ELSE payload END
                         WHERE id=? AND state IN ('queued','waiting')""", (ticket,)).rowcount:
            raise ValueError("Only queued tickets can be cancelled")
        return dict(id=ticket, state="cancelled")


def pc_ready(c, project, now):
    row = c.execute("SELECT pc.projects,capacity.ready,capacity.seen FROM pc JOIN capacity USING(id)").fetchone()
    return bool(row and row["ready"] and 0 <= now - row["seen"] < CONTACT
                and project in json.loads(row["projects"]))


def exchange(message):
    now = int(time.time())
    with db() as c:
        c.execute("INSERT OR REPLACE INTO pc VALUES(1,?,?)", (now, json.dumps(message["projects"])))
        # A lost acknowledgement must not cause another execution.
        if "finished" in message:
            route = c.execute("SELECT * FROM routes WHERE id=?", (message["finished"],)).fetchone()
            if route:
                data = message["result"]
                if (data.get("sha"), data.get("digest"), data.get("executor")) != (
                        route["sha"], route["digest"], "pc"):
                    data = dict(ok=False, error="Invalid PC receipt")
                if data.get("declined") is True:
                    c.execute("UPDATE capacity SET ready=0 WHERE id=1")
                    c.execute("UPDATE jobs SET state='declined' WHERE id=? AND state='running'",
                              (message["finished"],))
                else:
                    ok = data.get("ok") is True and type(data.get("exit_code")) is int and data["exit_code"] == 0
                    if data.get("executor") == "pc":
                        c.execute("UPDATE capacity SET seen=? WHERE id=1", (now,))
                    c.execute("UPDATE jobs SET state=?,result=? WHERE id=? AND state IN ('running','stalled')",
                              ("done" if ok else "failed", json.dumps(data), message["finished"]))
                return {"ack": message["finished"]}
            status = "done" if message["result"].get("ok") else "failed"
            c.execute("UPDATE jobs SET state=?,result=? WHERE id=? AND state IN ('running','stalled')",
                      (status, json.dumps(message["result"]), message["finished"]))
            return {"ack": message["finished"]}
        capable = message.get("snapshot_v1") is True
        c.execute("INSERT OR REPLACE INTO capacity VALUES(1,?,?)", (now, int(capable)))
        if c.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
            return {}
        task = c.execute("""SELECT * FROM jobs WHERE state='queued'
                            AND (action!='verify' OR (? AND project IN (SELECT value FROM json_each(?))))
                            ORDER BY rowid LIMIT 1""", (capable, json.dumps(message["projects"]))).fetchone()
        if not task:
            return {}
        c.execute("""UPDATE jobs SET state='running',started=?,
                     payload=CASE WHEN action='verify' THEN '{}' ELSE payload END WHERE id=?""",
                  (now, task["id"]))
        return dict(id=task["id"], project=task["project"], action=task["action"], **json.loads(task["payload"]))


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["exchange"]:
        print(json.dumps(exchange(json.load(sys.stdin))))
    elif sys.argv[1:] == ["mcp"]:
        from mcp.server.fastmcp import FastMCP
        api = FastMCP("Factory PC")
        for fn in (pc_overview, pc_submit, pc_result, pc_cancel):
            api.tool()(fn)
        api.run(transport="stdio")
    else:
        raise SystemExit("Expected mcp or exchange")
