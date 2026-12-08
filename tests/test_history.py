"""Only synthetic administrative drafts are used by this local CLI test."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from aria_healthcare.service import ResearchService
from aria_healthcare.tasks import TaskService


class HistoryCLITests(unittest.TestCase):
    def setUp(self):
        self.project = tempfile.TemporaryDirectory()
        self.addCleanup(self.project.cleanup)
        self.path = Path(self.project.name)
        service = ResearchService(self.path, client=None)
        try:
            tasks = TaskService(service)
            draft = tasks.create("Synthetic private draft", ["One"], ["Two"])
            self.task_id = draft["task_id"]
            # Cross into double-digit revision numbers, where lexical sorting differs.
            for n in range(11):
                draft = tasks.update(self.task_id, draft["digest"], f"Synthetic private draft {n}",
                                     ["One"], ["Two"])
            self.latest = draft["digest"]
        finally:
            service.close()

    def run_history(self, path=None):
        return subprocess.run([
            sys.executable, "-I", "-m", "aria_healthcare.history",
            "--workspace", str(path if path is not None else self.path), "--task-id", self.task_id,
        ], cwd=self.path, text=True, capture_output=True, timeout=10)

    def test_outputs_only_ordered_workflow_metadata_without_database_writes(self):
        database = self.path / "research.sqlite3"
        before = database.read_bytes()
        result = self.run_history()
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["revision_count"], 12)
        rows = output["revisions"]
        self.assertEqual([row["revision"] for row in rows], list(range(1, 13)))
        self.assertEqual([row["previous_digest"] for row in rows], [None] + [row["digest"] for row in rows[:-1]])
        self.assertEqual(rows[-1]["digest"], self.latest)
        self.assertNotIn("Synthetic private draft", result.stdout)
        self.assertEqual(database.read_bytes(), before)

    def test_missing_revision_and_missing_workspace_are_reported(self):
        with closing(sqlite3.connect(self.path / "research.sqlite3")) as db:
            db.execute("DELETE FROM records WHERE kind='task_revision' AND id=?", (self.task_id + ":2",))
            db.commit()
        result = self.run_history()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("revision chain is inconsistent", result.stderr)
        missing = self.path / "missing"
        result = self.run_history(missing)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())

    def test_current_pointer_mismatch_is_reported(self):
        db = sqlite3.connect(self.path / "research.sqlite3")
        try:
            old, = db.execute("SELECT body FROM records WHERE kind='task_revision' AND id=?",
                              (self.task_id + ":11",)).fetchone()
            db.execute("UPDATE records SET body=? WHERE kind='task' AND id=?", (old, self.task_id))
            db.commit()
        finally:
            db.close()
        result = self.run_history()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match", result.stderr)
