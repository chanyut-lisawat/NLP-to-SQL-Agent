"""A feedback update must not lose a query logged while it runs (review item 4).

update_feedback rewrites query_logs.jsonl through a temp file and os.replace.
A line appended between that read and the replace used to vanish. The test
forces exactly that interleaving: it starts an append from inside os.replace.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

os.environ["API_KEY"] = "test-secret"
os.environ["DATABASE_URL"] = ""

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../")))

from api import routes
from core.services import history_service
from core.services.history_service import HistoryService


class TestFeedbackDoesNotDropConcurrentLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.jsonl = os.path.join(tmp, "q.jsonl")
        logs = mock.patch.multiple(routes, LOG_FILE_JSONL=self.jsonl,
                                   LOG_FILE_CSV=os.path.join(tmp, "q.csv"))
        logs.start()
        self.addCleanup(logs.stop)

    def _log(self, question):
        return routes.log_query_to_file(question=question, sql="SELECT 1", status="Success")

    def _questions(self):
        with open(self.jsonl, encoding="utf-8") as f:
            return [json.loads(line)["question"] for line in f if line.strip()]

    def test_append_during_rewrite_is_kept(self):
        first_id = self._log("first")
        real_replace = os.replace
        appender = None

        def replace_with_an_append_in_between(src, dst):
            # A request finishing right now logs its query from another thread.
            nonlocal appender
            appender = threading.Thread(target=self._log, args=("logged during feedback",))
            appender.start()
            appender.join(timeout=0.3)  # without the shared lock it lands here
            real_replace(src, dst)

        with mock.patch.object(history_service.os, "replace",
                               side_effect=replace_with_an_append_in_between):
            updated = HistoryService(self.jsonl).update_feedback(first_id, "like")
        appender.join()

        self.assertTrue(updated)
        self.assertEqual(self._questions(), ["first", "logged during feedback"])

    def test_feedback_is_written(self):
        log_id = self._log("q")
        self.assertTrue(HistoryService(self.jsonl).update_feedback(log_id, "dislike", "ผิด"))
        with open(self.jsonl, encoding="utf-8") as f:
            entry = json.loads(f.readline())
        self.assertEqual((entry["feedback"], entry["feedback_text"]), ("dislike", "ผิด"))


if __name__ == "__main__":
    unittest.main()
