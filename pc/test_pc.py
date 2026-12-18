import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pc import worker, broker


class PC(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "default"
        self.project.mkdir()
        self.enterContext(patch.object(worker, "ROOT", root))
        self.enterContext(patch.object(broker, "ROOT", root))
        self.poll = dict(projects=["default"])
        broker.exchange(self.poll)

    def run_job(self, action, key, **args):
        q = broker.pc_submit("default", action, key, **args)
        t = broker.exchange(self.poll)
        self.assertEqual(t["id"], q["id"])
        result = worker.perform(t, ["default"])
        broker.exchange(dict(self.poll, finished=t["id"], result=result))
        return broker.pc_result(q["id"])["result"]

    def test_write_and_read(self):
        data = dict(path="tests/test.py", text="value = 1", expected="new")
        status = self.run_job("write", "one", **data)
        self.assertEqual(broker.pc_submit("default", "write", "one", **data)["state"], "done")
        result = self.run_job("read", "two", path=data["path"])
        self.assertEqual(result["sha256"], status["sha256"])
        with self.assertRaises(ValueError):
            worker.perform(dict(data, project="default", action="write"), ["default"])
        self.assertEqual(self.run_job("list", "three")["files"], ["tests/test.py"])

    def test_no_escape(self):
        for path in ["../other.py", "test/../../out.py", "C:/file.py", "/root.py",
                     "foo\\bar.py", "file:stream.py", ".git/config", ".env", "NUL.py",
                     "con.txt", "a./foo.py", "file.exe", "folder//main.py"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                worker.source(self.project, path, True)
        with self.assertRaises(ValueError):
            worker.project_root("second", ["default"])
        with self.assertRaises(ValueError):
            worker.perform(dict(action="shell", project="default"), ["default"])
        outside = self.project.parent / "other.py"
        outside.write_text("outside")
        os.link(outside, self.project / "link.py")
        with self.assertRaises(ValueError):
            worker.source(self.project, "link.py")
        self.assertEqual(outside.read_text(), "outside")

    def test_cancel_and_expiry(self):
        with self.assertRaises(ValueError):
            broker.pc_submit("other", "test", "one")
        queued = broker.pc_submit("default", "test", "two")
        broker.pc_cancel(queued["id"])
        self.assertFalse(broker.exchange(self.poll))
        task = broker.pc_submit("default", "test", "three")
        self.assertTrue(broker.exchange(self.poll))
        self.assertFalse(broker.exchange(self.poll))
        with patch.object(broker, "TTL", -1):
            self.assertEqual(broker.pc_result(task["id"])["state"], "stalled")
        self.assertFalse(broker.exchange(self.poll))
