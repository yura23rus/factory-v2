import json
import sqlite3
from contextlib import contextmanager, closing
from uuid import uuid4


ACTIVE = ("coding", "checking", "reviewing")
ALLOWED = {
    "queued": {"coding", "withdrawn"},
    "coding": {"checking", "blocked", "stalled"},
    "checking": {"reviewing", "coding", "blocked", "stalled"},
    "reviewing": {"verified", "coding", "blocked", "stalled"},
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

    @contextmanager
    def transaction(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def submit(self, project, goal, criteria, request_key):
        if not goal.strip() or not request_key.strip() or not criteria or not all(c.strip() for c in criteria):
            raise ValueError("Provide a goal, observable acceptance criteria and a stable request_key.")
        encoded = json.dumps(criteria, ensure_ascii=False)
        with self.transaction(True) as db:
            existing = db.execute("SELECT * FROM tickets WHERE request_key=?", (request_key,)).fetchone()
            if existing:
                if (project, goal, encoded) != (existing["project"], existing["goal"], existing["criteria"]):
                    raise ValueError("This request_key already identifies a different brief.")
                ticket = existing["id"]
            else:
                ticket = uuid4().hex
                db.execute("INSERT INTO tickets VALUES(?,?,?,?,?,'queued',NULL,NULL)",
                           (ticket, request_key, project, goal, encoded))
                self.event(db, ticket, "queued", "Brief recorded")
        return self.status(ticket)

    @staticmethod
    def event(db, ticket, state, detail):
        db.execute("INSERT INTO events(ticket,state,detail) VALUES(?,?,?)", (ticket, state, detail))

    def transition(self, ticket, previous, state, detail, *, sha=None, branch=None):
        if state not in ALLOWED.get(previous, set()):
            raise ValueError("Invalid transition")
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tickets SET state=?,sha=?,branch=COALESCE(?,branch)
                                WHERE id=? AND state=?""", (state, sha, branch, ticket, previous))
            if row.rowcount != 1:
                raise ValueError("Ticket has moved or does not exist")
            self.event(db, ticket, state, detail)

    def claim(self):
        with self.transaction(True) as db:
            row = db.execute("SELECT id FROM tickets WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            ticket = row["id"]
            branch = "task/" + ticket
            db.execute("UPDATE tickets SET state='coding',branch=? WHERE id=?", (branch, ticket))
            self.event(db, ticket, "coding", "Claimed by runner")
        return self.status(ticket)

    def recover(self):
        with self.transaction(True) as db:
            for row in db.execute("SELECT id FROM tickets WHERE state IN (?,?,?)", ACTIVE).fetchall():
                db.execute("UPDATE tickets SET state='stalled' WHERE id=?", (row["id"],))
                self.event(db, row["id"], "stalled", "Runner restarted. Inspect previous work before retrying.")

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
                "SELECT id,project,goal,state,branch,sha FROM tickets ORDER BY rowid DESC LIMIT 50")]
