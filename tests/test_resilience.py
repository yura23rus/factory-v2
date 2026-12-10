import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.board import Board
from factory.process import RunnerStopped, run
from factory.review import parse_report
from factory.worker import execute, load_projects, work


class QueueTests(unittest.TestCase):
    def test_existing_database_priority_retry_and_withdraw(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            db = sqlite3.connect(path)
            db.execute("""CREATE TABLE tickets(id TEXT PRIMARY KEY,request_key TEXT UNIQUE,project TEXT,
                          goal TEXT,criteria TEXT,state TEXT,sha TEXT,branch TEXT)""")
            db.execute("INSERT INTO tickets VALUES('old','old','p','A','[\"A\"]','queued',NULL,NULL)")
            db.commit()
            db.close()
            board = Board(path)
            urgent = board.submit("p", "B", ["B"], "new", priority=3, planning=True)
            claimed = board.claim()
            self.assertEqual((claimed["id"], claimed["state"]), (urgent["id"], "planning"))
            board.recover()
            updated = board.retry(urgent["id"], 1, "checked")
            self.assertEqual(updated["attempt"], 2)
            with self.assertRaises(ValueError):
                board.retry(urgent["id"], 1)
            again = board.claim()
            self.assertNotEqual(again["branch"], claimed["branch"])
            board.transition(again["id"], "planning", "blocked", "problem")
            self.assertEqual(board.withdraw(again["id"])["state"], "withdrawn")
            self.assertEqual(board.claim()["id"], "old")

    def test_loop_survives_error_after_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(Path(tmp) / "db")
            a, b = [board.submit("p", key, [key], key)["id"] for key in ("A", "B")]
            stop = threading.Event()
            def flaky(_board, job, _project, _root, _stop):
                if job["id"] == a:
                    raise OSError("Temporary failure")
                stop.set()
            with patch("factory.worker.execute", side_effect=flaky), self.assertLogs("factory.worker"):
                work(board, {"p": {}}, Path(tmp), stop)
            self.assertEqual(board.status(a)["state"], "stalled")
            self.assertEqual(board.status(b)["state"], "coding")


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Factory Test")
        self.git("config", "user.email", "factory@example.invalid")
        (self.repo / "example").write_text("initial")
        self.git("add", "example")
        self.git("commit", "-m", "base")
        self.board = Board(self.root / "state.db")
        self.agent = self.root / "agent.py"
        self.agent.write_text(AGENT, encoding="utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True, stderr=subprocess.STDOUT)

    def project(self, mode, rounds=1):
        def argv(role):
            return [sys.executable, str(self.agent), role, mode, str(self.repo)]
        return {"repo": self.repo, "base": "main", "rounds": rounds,
                "coder": argv("coder"), "reviewer": argv("reviewer"), "checks": [argv("check")]}

    def execute_job(self, mode, planning=False):
        job = self.board.submit("app", "Update example", ["value"], "one", planning=planning)
        execute(self.board, self.board.claim(), self.project(mode), self.root)
        return self.board.status(job["id"])

    def test_bad_review_technical_retry_and_planning(self):
        status = self.execute_job("retry", planning=True)
        self.assertEqual(status["state"], "verified", status["events"])
        self.assertEqual([e["state"] for e in status["events"]],
                         ["queued", "planning", "coding", "checking", "reviewing", "verified"])
        self.assertEqual((self.root / "reviews").read_text(), "2")
        self.assertFalse((self.root / "worktrees" / status["id"]).exists())
        self.assertEqual(self.git("show", status["branch"] + ":example"), "change")

    def test_wrong_sha_twice_blocks(self):
        status = self.execute_job("wrong")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("technical retry", status["events"][-1]["detail"])
        self.assertEqual((self.root / "reviews").read_text(), "2")

    def test_merge_conflict_blocks_and_retains_checkout(self):
        status = self.execute_job("conflict")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("merge conflicts", status["events"][-1]["detail"])
        self.assertTrue((self.root / "worktrees" / status["id"]).is_dir())
        # Retrying starts from the new main, preserving the original checkout and branch.
        self.board.retry(status["id"], status["attempt"])
        execute(self.board, self.board.claim(), self.project("ok"), self.root)
        updated = self.board.status(status["id"])
        self.assertEqual(updated["state"], "verified", updated["events"])
        self.assertNotEqual(updated["branch"], status["branch"])
        self.assertTrue((self.root / "worktrees" / status["id"]).is_dir())

    def test_dirty_tree(self):
        status = self.execute_job("dirty")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("clean worktree", status["events"][-1]["detail"])

    def test_merge_conflict_repaired_in_next_round_with_review_context(self):
        self.board.submit("app", "Update example", ["value"], "one")
        job = self.board.claim()
        config = self.project("repair", rounds=2)
        config["review_files"] = ["example"]
        execute(self.board, job, config, self.root)
        status = self.board.status(job["id"])
        self.assertEqual(status["state"], "verified", status["events"])
        self.assertTrue(any("Resolve merge conflicts" in e["detail"] for e in status["events"]))
        self.git("merge-base", "--is-ancestor", "main", status["sha"])

    def test_missing_commit(self):
        status = self.execute_job("empty")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("no new commit", status["events"][-1]["detail"])

    def test_check_budget_exhaustion(self):
        status = self.execute_job("fail-check")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("Round limit reached", status["events"][-1]["detail"])
        self.assertFalse((self.root / "reviews").exists())

    def test_large_patch_blocks_before_review(self):
        status = self.execute_job("large")
        self.assertEqual(status["state"], "blocked")
        self.assertIn("80000", status["events"][-1]["detail"])
        self.assertFalse((self.root / "reviews").exists())

    def test_time_budget_records_stalled(self):
        self.board.submit("app", "Goal", ["C"], "one")
        job = self.board.claim()
        config = self.project("sleep")
        # Same deadline path with a sub-minute budget for this test.
        config["minutes"] = .025
        execute(self.board, job, config, self.root)
        self.assertEqual(self.board.status(job["id"])["state"], "stalled")

    def test_load_invalid_config(self):
        path = self.root / "config.toml"
        for field in ('reviewer=["a"]', 'agent_env=["FACTORY_TOKEN"]', 'rounds=0', 'minutes=-1'):
            with self.subTest(field=field):
                reviewer = '' if field.startswith("reviewer") else 'reviewer=["b"]\n'
                path.write_text('[projects.p]\nrepo="repo"\ncoder=["a"]\nchecks=[["c"]]\n' +
                                reviewer + field, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_projects(path)


class ProcessTests(unittest.TestCase):
    def test_stop_interrupts_sleep(self):
        stop = threading.Event()
        timer = threading.Timer(.4, stop.set)
        timer.start()
        try:
            begin = time.monotonic()
            with self.assertRaises(RunnerStopped):
                run([sys.executable, "-c", "import time; time.sleep(120)"], ".", begin + 60, stop=stop)
            self.assertLess(time.monotonic() - begin, 10)
        finally:
            timer.cancel()

    def test_oversized_argv_before_spawn(self):
        with self.assertRaisesRegex(ValueError, "argv budget"):
            run(["unused", "{prompt}"], ".", time.monotonic() + 2, "ю" * 25000)

    def test_reject_ambiguous_reports(self):
        good = json.dumps({"sha": "abc", "criteria": [{"passed": True, "evidence": "ok"}]})
        with self.assertRaises(ValueError):
            parse_report(good + "\n" + good, "abc", 1)


AGENT = r'''
import json, re, subprocess, sys, time
from pathlib import Path
role, mode, repo = sys.argv[1:]
text = sys.stdin.read()
if role == "coder":
    if text.startswith("FACTORY_V2_PLAN"):
        print("Plan to change example and check the value")
    elif mode == "sleep":
        time.sleep(60)
    elif mode == "repair" and "Resolve merge conflicts" in text:
        subprocess.run(["git","merge","--no-edit","-X","ours","main"],check=True)
    elif mode != "empty":
        Path("example").write_text("x" * 90000 if mode == "large" else "change")
        if mode != "dirty":
            subprocess.run(["git","commit","-am","Edit"],check=True)
elif role == "check":
    sys.exit(1 if mode == "fail-check" else 0)
else:
    count = Path(repo).parent / "reviews"
    n = int(count.read_text()) + 1 if count.exists() else 1
    count.write_text(str(n))
    sha = re.search(r"SHA: ([0-9a-f]{40,64})", text)[1]
    if mode == "repair":
        assert "File at reviewed revision: example\nchange" in text
    if mode in ("conflict", "repair") and n == 1:
        (Path(repo)/"example").write_text("upstream")
        subprocess.run(["git","commit","-am","Upstream"],cwd=repo,check=True,stdout=subprocess.DEVNULL)
    if mode == "retry" and n == 1:
        print("bad output")
    else:
        print("result\n```json")
        print(json.dumps({"sha":"wrong" if mode == "wrong" else sha,
                          "criteria":[{"passed":True,"evidence":"inspected diff"}]}))
        print("```")
'''
