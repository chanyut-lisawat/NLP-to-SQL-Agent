"""Internal error text never reaches a Consumer (review item 3).

Outside the demo UI, every error the API returns carries a fixed Thai message
and a reference id; the raw exception goes to the server log only. The error
code and the envelope shape stay as ADR 0003 defines them. In demo mode the
detail is still shown, because the demo is a local debugging aid.
"""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["API_KEY"] = "test-secret"
os.environ["DATABASE_URL"] = ""

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../")))

from fastapi.testclient import TestClient

from api import dependencies as deps
from api.main import app
from core.config import settings
from core.services.agent import AgentTurnResult

client = TestClient(app)
HEADERS = {"X-API-Key": "test-secret"}

# What a driver error typically leaks: host, address, SQL.
SECRET = 'connection to server at "db.internal.example" (10.0.0.5) failed; SQL: SELECT * FROM users'


class _FailingEngine:
    """Every entry point fails with an internal-looking error."""

    async def query_database(self, **kwargs):
        return ("SELECT * FROM users", None, SECRET, 0, None, 0)

    async def agent_query_database(self, **kwargs):
        return AgentTurnResult(error="LLM_FAILED", error_message=SECRET, steps_used=1)


class _RaisingEngine:
    async def query_database(self, **kwargs):
        raise RuntimeError(SECRET)

    async def agent_query_database(self, **kwargs):
        raise RuntimeError(SECRET)


class ErrorTestBase(unittest.TestCase):
    engine = _FailingEngine

    def setUp(self):
        self._orig = (deps.state_manager.db_engine, deps.state_manager.nlp_engine)
        deps.state_manager.db_engine = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
        deps.state_manager.nlp_engine = self.engine()
        tmp = tempfile.mkdtemp()
        logs = mock.patch.multiple(
            "api.routes", LOG_FILE_JSONL=f"{tmp}/q.jsonl", LOG_FILE_CSV=f"{tmp}/q.csv")
        logs.start()
        self.addCleanup(logs.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        deps.state_manager.db_engine, deps.state_manager.nlp_engine = self._orig

    def assertHidden(self, text):
        self.assertNotIn("db.internal.example", text)
        self.assertNotIn("10.0.0.5", text)
        self.assertNotIn("SELECT * FROM users", text)


class TestServiceModeHidesDetails(ErrorTestBase):
    def test_one_shot_error(self):
        body = client.post("/api/query", json={"question": "q"}, headers=HEADERS).json()
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["error"]["code"], "EXEC_FAILED")
        self.assertHidden(body["error"]["message"])
        self.assertIn(body["request_id"], body["error"]["message"])

    def test_agent_error(self):
        body = client.post("/api/query", json={"question": "q", "history": []},
                           headers=HEADERS).json()
        self.assertEqual(body["error"]["code"], "LLM_FAILED")
        self.assertHidden(body["error"]["message"])
        self.assertIn(body["request_id"], body["error"]["message"])

    def test_schema_error(self):
        with mock.patch("api.routes.get_database_schema", side_effect=RuntimeError(SECRET)):
            r = client.get("/api/schema", headers=HEADERS)
        self.assertEqual(r.status_code, 500)
        self.assertHidden(r.json()["detail"])

    def test_detail_still_reaches_the_server_log(self):
        with self.assertLogs("api.errors", level="WARNING") as logs:
            client.post("/api/query", json={"question": "q"}, headers=HEADERS)
        self.assertIn("db.internal.example", "\n".join(logs.output))


class TestServiceModeHidesUnexpectedExceptions(ErrorTestBase):
    engine = _RaisingEngine

    def test_one_shot_exception(self):
        body = client.post("/api/query", json={"question": "q"}, headers=HEADERS).json()
        self.assertEqual(body["error"]["code"], "EXEC_FAILED")
        self.assertHidden(body["error"]["message"])

    def test_stream_exception(self):
        r = client.post("/api/query/stream", json={"question": "q"}, headers=HEADERS)
        self.assertIn("event: error", r.text)
        self.assertHidden(r.text)


class TestDemoModeKeepsDetails(ErrorTestBase):
    def setUp(self):
        super().setUp()
        demo = mock.patch.multiple(settings, APP_MODE="demo", API_KEY="")
        demo.start()
        self.addCleanup(demo.stop)

    def test_one_shot_error_shows_the_detail(self):
        body = client.post("/api/query", json={"question": "q"}).json()
        self.assertEqual(body["error"]["message"], SECRET)


if __name__ == "__main__":
    unittest.main()
