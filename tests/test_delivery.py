import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from factory.board import Board, TERMINAL
from factory.delivery import Delivery, policy


BASE = "a" * 40
HEAD = "b" * 40
MERGE = "d" * 40


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path("repo")
        self.project = dict(repo=self.repo, base="main", github_repo="sample/app", delivery="github-merge")
        self.job = dict(id="1"*32, branch="task/example", delivery="github-merge", target="sample/app#main")
        self.commands = []
        self.bodies = []
        self.pr = dict(state="open", number=11, draft=False,
                       head=dict(ref="task/example", sha=HEAD, repo=dict(full_name="sample/app")),
                       base=dict(ref="main", sha=BASE, repo=dict(full_name="sample/app")))
        self.responses = [[], self.pr, self.pr, {"merged":True, "sha":MERGE}]
        self.delivery = Delivery(self.project, self.job, self.command)
        self.save = Mock()

    def command(self, args, cwd, prompt="", **kwargs):
        self.commands.append(args)
        self.assertEqual(self.repo, cwd)
        if args[0] == "gh":
            self.bodies.append(json.loads(prompt) if prompt else None)
            self.assertIn("github.com", args)
            value = self.responses.pop(0)
            if isinstance(value, int):
                return subprocess.CompletedProcess(args, 1, "", f"HTTP {value}")
            text = json.dumps(value)
        elif args[1] == "remote":
            text = "git@github.com:sample/app.git"
        elif args[1] == "symbolic-ref":
            text = "refs/heads/main"
        elif args[1] == "rev-parse":
            text = MERGE if any(a[1] == "merge" for a in self.commands) else BASE
        else:
            text = ""
        return subprocess.CompletedProcess(args, 0, text, "")

    def test_api_auto_merge_pins_revision(self):
        self.responses[3:3] = [405, self.pr]
        with patch("factory.delivery.time.sleep"):
            result = self.delivery.publish(HEAD, BASE, self.save)
        self.assertEqual(result[:2], ("merged", MERGE))
        self.assertNotIn("incomplete", result[2])
        self.assertEqual(self.bodies[1]["draft"], False)
        self.assertEqual(self.bodies[-1], {"sha":HEAD, "merge_method":"merge"})
        self.save.assert_called_once_with("https://github.com/sample/app/pull/11")
        push, = [a for a in self.commands if "push" in a]
        self.assertEqual(push[-1], HEAD + ":refs/heads/task/example")
        self.assertFalse(any("--force" in a or "--admin" in a for a in self.commands))

    def test_draft_does_not_merge(self):
        self.job["delivery"] = self.project["delivery"] = "github-pr"
        delivery = Delivery(self.project, self.job, self.command)
        self.pr["draft"] = True
        result = delivery.publish(HEAD, BASE, self.save)
        self.assertEqual(result[:2], ("pr_open", None))
        self.assertTrue(self.bodies[1]["draft"])
        self.assertEqual(len(self.bodies), 2)

    def test_existing_pr_reused_and_head_rechecked(self):
        changed = dict(self.pr, head=dict(self.pr["head"], sha="f"*40))
        self.responses = [[self.pr], changed]
        with self.assertRaisesRegex(ValueError, "revision"):
            self.delivery.publish(HEAD, BASE, self.save)
        self.assertEqual(self.bodies, [None, None])
        self.save.assert_called_once()

    def test_wrong_origin_rejected_before_publication(self):
        with patch.object(self.delivery, "git", return_value="git@github.com:other/app.git"):
            with self.assertRaisesRegex(ValueError, "origin"):
                self.delivery.origin()
        self.assertFalse(self.commands)

    def test_invalid_repo_and_base(self):
        for bad in (dict(base="HEAD"), dict(base="--all"), dict(base="refs/heads/main"),
                    dict(github_repo="https://github.com/user/repo"), dict(github_repo="user/..")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                policy(dict(self.project, **bad))

    def test_interrupted_publication_preserves_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Board(Path(tmp) / "state.db")
            job = board.submit("app", "goal", ["C"], "unique", delivery="github-merge", target="sample/app#main")
            board.claim()
            ticket = job["id"]
            for old, new in (("coding","checking"), ("checking","reviewing"), ("reviewing","publishing")):
                board.transition(ticket, old, new, "step", sha=HEAD)
            board.record_pr(ticket, HEAD, "https://github.com/sample/app/pull/11")
            board.recover()
            status = board.status(ticket)
            self.assertEqual(status["state"], "stalled")
            self.assertTrue(status["pr_url"].endswith("/11"))
            self.assertIsNone(board.claim())
            self.assertIn("merged", TERMINAL)
            self.assertIn("pr_open", TERMINAL)
            self.assertNotIn("publishing", TERMINAL)
