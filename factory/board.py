import json
import sqlite3
from contextlib import contextmanager, closing
from uuid import uuid4


ACTIVE = ("designing", "planning", "coding", "checking", "reviewing", "publishing")
SUCCESS = {"verified", "pr_open", "merged"}
TERMINAL = SUCCESS | {"blocked", "stalled", "withdrawn"}
ALLOWED = {
    "queued": {"designing", "planning", "coding", "withdrawn"},
    "designing": {"planning", "coding", "blocked", "stalled"},
    "planning": {"coding", "blocked", "stalled"},
    "coding": {"checking", "blocked", "stalled"},
    "checking": {"reviewing", "coding", "blocked", "stalled"},
    "reviewing": {"verified", "publishing", "coding", "blocked", "stalled"},
    "publishing": {"pr_open", "merged", "blocked", "stalled"},
}


class Board:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS tickets(
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    project TEXT NOT NULL, goal TEXT NOT NULL, criteria TEXT NOT NULL,
                    state TEXT NOT NULL, sha TEXT, branch TEXT);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY, ticket TEXT NOT NULL,
                    ts TEXT DEFAULT CURRENT_TIMESTAMP, state TEXT NOT NULL, detail TEXT NOT NULL);
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {r[1] for r in db.execute("PRAGMA table_info(tickets)")}
                for name, default in (("priority", 0), ("planning", 0), ("attempt", 1)):
                    if name not in columns:
                        db.execute(f"ALTER TABLE tickets ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")
                for name in ("delivery", "target", "pr_url", "merge_sha", "design_reason"):
                    if name not in columns:
                        default = " NOT NULL DEFAULT 'verify'" if name == "delivery" else ""
                        db.execute(f"ALTER TABLE tickets ADD COLUMN {name} TEXT{default}")

    @contextmanager
    def transaction(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def submit(self, project, goal, criteria, request_key, priority=0, planning=False,
               *, delivery="verify", target=None, design_reason=None):
        if not -100 <= priority <= 100:
            raise ValueError("priority must be between -100 and 100")
        if not goal.strip() or not request_key.strip() or not criteria or not all(c.strip() for c in criteria):
            raise ValueError("Provide a goal, observable acceptance criteria and a stable request_key.")
        encoded = json.dumps(criteria, ensure_ascii=False)
        with self.transaction(True) as db:
            existing = db.execute("SELECT * FROM tickets WHERE request_key=?", (request_key,)).fetchone()
            if existing:
                if (project, goal, encoded, priority, planning, design_reason) != tuple(
                        existing[k] for k in ("project", "goal", "criteria", "priority", "planning", "design_reason")):
                    raise ValueError("This request_key already identifies a different brief.")
                ticket = existing["id"]
            else:
                ticket = uuid4().hex
                db.execute("""INSERT INTO tickets(id,request_key,project,goal,criteria,state,priority,planning,
                              delivery,target,design_reason) VALUES(?,?,?,?,?,'queued',?,?,?,?,?)""",
                           (ticket, request_key, project, goal, encoded, priority, planning, delivery, target, design_reason))
                self.event(db, ticket, "queued", "Brief recorded")
        return self.status(ticket)

    @staticmethod
    def event(db, ticket, state, detail):
        db.execute("INSERT INTO events(ticket,state,detail) VALUES(?,?,?)", (ticket, state, detail))

    def transition(self, ticket, previous, state, detail, *, sha=None, branch=None, merge_sha=None):
        if state not in ALLOWED.get(previous, set()):
            raise ValueError("Invalid transition")
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tickets SET state=?,sha=?,branch=COALESCE(?,branch),merge_sha=?
                                WHERE id=? AND state=?""", (state, sha, branch, merge_sha, ticket, previous))
            if row.rowcount != 1:
                raise ValueError("Ticket has moved or does not exist")
            self.event(db, ticket, state, detail)

    def record_pr(self, ticket, sha, url):
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tickets SET pr_url=? WHERE id=? AND sha=? AND state='publishing'
                                AND (pr_url IS NULL OR pr_url=?)""", (url, ticket, sha, url))
            if row.rowcount != 1:
                raise ValueError("Unexpected PR or ticket revision")
            self.event(db, ticket, "publishing", f"PR for {sha}: {url}")

    def claim(self):
        with self.transaction(True) as db:
            row = db.execute("""SELECT id,attempt,planning,design_reason FROM tickets WHERE state='queued'
                                ORDER BY priority DESC,rowid LIMIT 1""").fetchone()
            if row is None:
                return None
            ticket = row["id"]
            suffix = "" if row["attempt"] == 1 else f"-r{row['attempt']}"
            branch = f"task/{ticket}{suffix}"
            state = "planning" if row["planning"] else "coding"
            if row["design_reason"]:
                state = "designing"
            db.execute("UPDATE tickets SET state=?,branch=? WHERE id=?", (state, branch, ticket))
            self.event(db, ticket, state, f"Claimed attempt {row['attempt']} on {branch}" +
                       (f". {row['design_reason']}" if row["design_reason"] else ""))
        return self.status(ticket)

    def retry(self, ticket, attempt, note=""):
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tickets SET state='queued',attempt=attempt+1,sha=NULL,branch=NULL,
                                pr_url=NULL,merge_sha=NULL
                                WHERE id=? AND attempt=? AND state IN ('blocked','stalled')""", (ticket, attempt))
            if row.rowcount != 1:
                raise ValueError("Retry requires the current blocked or stalled attempt")
            self.event(db, ticket, "queued", f"Operator retried attempt {attempt}. {note}")
        return self.status(ticket)

    def withdraw(self, ticket):
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tickets SET state='withdrawn'
                                WHERE id=? AND state IN ('queued','blocked','stalled')""", (ticket,))
            if row.rowcount != 1:
                raise ValueError("Only queued, blocked or stalled tickets can be withdrawn")
            self.event(db, ticket, "withdrawn", "Withdrawn by client")
        return self.status(ticket)

    def recover(self, reason="Runner restarted. Inspect previous work before retrying."):
        with self.transaction(True) as db:
            marks = ",".join("?" for _ in ACTIVE)
            for row in db.execute(f"SELECT id,state FROM tickets WHERE state IN ({marks})", ACTIVE).fetchall():
                db.execute("UPDATE tickets SET state='stalled' WHERE id=?", (row["id"],))
                note = " Confirm the base branch and any remote PR before retrying." if row["state"] == "publishing" else ""
                self.event(db, row["id"], "stalled", reason + note)

    def status(self, ticket):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket,)).fetchone()
            if row is None:
                raise ValueError("Unknown ticket")
            result = dict(row)
            result["criteria"] = json.loads(result["criteria"])
            result["events"] = [dict(e) for e in db.execute(
                "SELECT ts,state,detail FROM events WHERE ticket=? ORDER BY seq", (ticket,))]
            return result

    def digest(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,project,goal,state,branch,sha,priority,attempt,delivery,target,pr_url,merge_sha,design_reason "
                "FROM tickets ORDER BY rowid DESC LIMIT 50")]
