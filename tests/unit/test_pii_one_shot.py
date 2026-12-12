"""ADR 0016 on the one-shot path: a personal-data column fails the request at
once. It is not an error the self-correction loop should argue its way round."""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../")))

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.prompts import PromptTemplate

from core.services.engine import NLPEngine

BUNDLE = SimpleNamespace(
    raw_schema={"tables": {}},
    sql_examples_text="",
    rag_count=0,
    schema_text="",
    all_tables=["students"],
    raw_tables={"students": [{"name": "id"}, {"name": "first_name"}]},
)


def _engine(responses):
    eng = NLPEngine.__new__(NLPEngine)  # skip model loading
    eng._llm = FakeListChatModel(responses=list(responses))
    eng._prompt = PromptTemplate.from_template(
        "{question} {dynamic_examples} {schema} {dialect} {max_limit}")
    eng._full_schema_text_cache = None

    async def _prepare(*a, **k):
        return BUNDLE
    eng._prepare_context = _prepare
    return eng


class TestOneShotPersonalData(unittest.TestCase):
    def test_fails_without_retrying_or_running(self):
        eng = _engine(["SELECT first_name FROM students",
                       "SELECT id FROM students"])  # a retry would get this
        with mock.patch("core.services.engine.run_select") as run, \
             mock.patch("core.services.engine.load_table_notes", return_value={}):
            sql, data, error, retries, viz, _ = asyncio.run(eng.query_database(
                question="ชื่อนักเรียนทุกคน", engine=object(), dialect="postgres",
                max_retries=2))
        run.assert_not_called()
        self.assertIsNone(data)
        self.assertIn("Personal-data column", error)
        self.assertEqual(retries, 0)
        self.assertEqual(eng._llm.i, 1)  # the correction prompt never went out


if __name__ == "__main__":
    unittest.main()
