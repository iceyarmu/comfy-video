import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from remote_cleanup import new_attempt, retry_pending


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict("os.environ", XDG_STATE_HOME=self.temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.session = Mock()
        self.url = "http://example.test"
        self.entry = {
            "outputs": {
                "40": {
                    "images": [
                        {"type": "temp", "filename": "clip.mp4", "id": "preview"},
                        {"type": "output", "filename": "unrelated.png", "id": "other"},
                    ]
                }
            }
        }

    def test_corrupt_journal_does_not_block_other_attempts(self):
        with new_attempt(self.session, self.url) as broken:
            broken.remember_asset("old")
            self.session.delete.side_effect = requests.ConnectionError()
        (broken.directory / "pending.json").write_text("{", encoding="utf-8")
        self.session.delete.side_effect = None
        with new_attempt(self.session, self.url) as working:
            working.remember_asset("new")
        self.assertTrue((broken.directory / "pending.json").exists())
        self.assertFalse(working.directory.exists())

    def test_upload_failure_and_live_job_lock(self):
        with self.assertRaises(ValueError):
            with new_attempt(self.session, self.url) as job:
                job.remember_asset("uploaded")
                retry_pending(self.session, self.url)
                self.session.delete.assert_not_called()
                raise ValueError("later upload failed")
        self.session.delete.assert_called_once_with(
            self.url + "/api/assets/uploaded", timeout=15
        )
        self.session.post.assert_not_called()

    def test_failed_delete_retries_after_history_removal(self):
        with new_attempt(self.session, self.url) as job:
            job.submitting("pid")
            job.remember_asset("uploaded")
            job.completed(self.entry)
            self.session.delete.side_effect = [
                requests.ConnectionError(),
                Mock(status_code=204),
            ]
        state = json.loads(next(Path(self.temp.name).rglob("pending.json")).read_text())
        self.assertEqual(state["assets"], ["uploaded"])
        self.assertIsNone(state["prompt"])
        self.session.delete.side_effect = None
        self.session.delete.return_value.status_code = 404
        retry_pending(self.session, self.url)
        self.session.post.assert_called_once_with(
            self.url + "/history", json={"delete": ["pid"]}, timeout=15
        )
        self.assertFalse(list(Path(self.temp.name).rglob("pending.json")))

    def test_active_remote_job_deferred_until_terminal(self):
        with new_attempt(self.session, self.url) as job:
            job.remember_asset("uploaded")
            job.submitting("pid")
            self.session.get.side_effect = [
                Mock(json=lambda: {}),
                Mock(json=lambda: {"queue_running": [[0, "pid"]], "queue_pending": []}),
            ]
        self.session.delete.assert_not_called()
        self.session.get.side_effect = [Mock(json=lambda: {"pid": self.entry})]
        retry_pending(self.session, self.url)
        self.assertEqual(self.session.delete.call_count, 2)
        self.assertFalse(list(Path(self.temp.name).rglob("pending.json")))
