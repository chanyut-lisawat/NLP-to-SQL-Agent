"""Execution-time guards in core/data/database.py: the per-checkout statement
timeout and the row cap applied while reading results."""

import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../")))

from core.data.database import create_readonly_engine, run_select

# Runs well past a 1 s timeout on any machine: ~10^8 rows of a recursive CTE.
SLOW_SQL = (
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c "
    "WHERE x < 100000000) SELECT count(*) FROM c"
)


def _sqlite_file(rows=1000):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (n INTEGER, label TEXT)")
    con.executemany("INSERT INTO t VALUES (?, ?)", [(i, f"r{i}") for i in range(rows)])
    con.commit()
    con.close()
    return path


class TestSqliteStatementTimeout(unittest.TestCase):
    def setUp(self):
        self.path = _sqlite_file()

    def tearDown(self):
        os.remove(self.path)

    def test_slow_query_is_interrupted(self):
        engine = create_readonly_engine(f"sqlite:///{self.path}", timeout_seconds=1)
        start = time.monotonic()
        # pandas wraps the driver's OperationalError in its own DatabaseError;
        # callers catch Exception, so only the cause matters here.
        with self.assertRaises(Exception) as ctx:
            run_select(engine, SLOW_SQL, max_rows=10)
        self.assertLess(time.monotonic() - start, 10)
        self.assertIn("interrupted", str(ctx.exception).lower())
        engine.dispose()

    def test_deadline_is_reset_on_every_checkout(self):
        # A pooled connection whose earlier deadline has long passed must still
        # serve the next request: the deadline is re-armed per checkout.
        engine = create_readonly_engine(f"sqlite:///{self.path}", timeout_seconds=1)
        self.assertEqual(len(run_select(engine, "SELECT n FROM t LIMIT 3", 10)), 3)
        time.sleep(1.2)
        self.assertEqual(len(run_select(engine, "SELECT n FROM t LIMIT 3", 10)), 3)
        engine.dispose()

    def test_zero_disables_the_timeout(self):
        engine = create_readonly_engine(f"sqlite:///{self.path}", timeout_seconds=0)
        df = run_select(engine, "SELECT count(*) AS c FROM t", 10)
        self.assertEqual(int(df["c"][0]), 1000)
        engine.dispose()


class TestRunSelectRowCap(unittest.TestCase):
    def setUp(self):
        self.path = _sqlite_file(rows=1000)
        self.engine = create_readonly_engine(f"sqlite:///{self.path}", timeout_seconds=30)

    def tearDown(self):
        self.engine.dispose()
        os.remove(self.path)

    def test_never_returns_more_than_max_rows(self):
        # No LIMIT at all: the reader is the last line of defence.
        df = run_select(self.engine, "SELECT n, label FROM t", max_rows=50)
        self.assertEqual(len(df), 50)
        self.assertEqual(list(df.columns), ["n", "label"])

    def test_small_result_is_returned_whole(self):
        df = run_select(self.engine, "SELECT n FROM t WHERE n < 5", max_rows=50)
        self.assertEqual(sorted(df["n"].tolist()), [0, 1, 2, 3, 4])

    def test_empty_result_keeps_its_columns(self):
        df = run_select(self.engine, "SELECT n, label FROM t WHERE n < 0", max_rows=50)
        self.assertEqual(len(df), 0)
        self.assertEqual(list(df.columns), ["n", "label"])

    def test_plain_dbapi_connection_is_accepted(self):
        con = sqlite3.connect(self.path)
        try:
            df = run_select(con, "SELECT n FROM t", max_rows=20)
        finally:
            con.close()
        self.assertEqual(len(df), 20)


if __name__ == "__main__":
    unittest.main()
