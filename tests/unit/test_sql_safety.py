"""
Unit tests for SQL Safety module.

Tests for:
- Blocking dangerous SQL operations (DROP, DELETE, UPDATE, INSERT)
- Enforcing LIMIT clause
- Allowing only read-only SELECT queries
- Table allowlist validation
"""

import unittest
import sys
import os

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../../')))

from core.domain.sql_safety import validate_and_sanitize_sql, SQLSafetyError, SafeSQL


class TestSQLSafetyBlock(unittest.TestCase):
    """Test that dangerous SQL operations are blocked."""
    
    def test_block_drop_table(self):
        """DROP TABLE should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql("DROP TABLE users", dialect="sqlite")
        self.assertIn("Disallowed", str(context.exception))
    
    def test_block_delete(self):
        """DELETE should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql("DELETE FROM users WHERE id = 1", dialect="sqlite")
        self.assertIn("Disallowed", str(context.exception))
    
    def test_block_update(self):
        """UPDATE should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql("UPDATE users SET name = 'hacked'", dialect="sqlite")
        self.assertIn("Disallowed", str(context.exception))
    
    def test_block_insert(self):
        """INSERT should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql("INSERT INTO users VALUES (1, 'test')", dialect="sqlite")
        self.assertIn("Disallowed", str(context.exception))
    
    def test_block_truncate(self):
        """TRUNCATE should be blocked (via Command)."""
        with self.assertRaises(SQLSafetyError):
            validate_and_sanitize_sql("TRUNCATE TABLE users", dialect="mysql")
    
    def test_block_multi_statement(self):
        """Multiple statements should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql("SELECT 1; DROP TABLE users;", dialect="sqlite")
        self.assertIn("single", str(context.exception).lower())


class TestSQLSafetyAllow(unittest.TestCase):
    """Test that valid SELECT queries are allowed."""
    
    def test_allow_simple_select(self):
        """Simple SELECT should pass."""
        result = validate_and_sanitize_sql("SELECT * FROM users", dialect="sqlite")
        self.assertIsInstance(result, SafeSQL)
        self.assertIn("SELECT", result.sql.upper())
    
    def test_allow_select_with_join(self):
        """SELECT with JOIN should pass."""
        sql = "SELECT u.name, o.total FROM users u JOIN orders o ON u.id = o.user_id"
        result = validate_and_sanitize_sql(sql, dialect="sqlite")
        self.assertIsInstance(result, SafeSQL)
        self.assertIn("users", result.tables)
        self.assertIn("orders", result.tables)
    
    def test_allow_with_cte(self):
        """WITH (CTE) queries should pass."""
        sql = "WITH top_users AS (SELECT * FROM users LIMIT 10) SELECT * FROM top_users"
        result = validate_and_sanitize_sql(sql, dialect="sqlite")
        self.assertIsInstance(result, SafeSQL)
    
    def test_allow_union(self):
        """UNION queries should pass."""
        sql = "SELECT name FROM users UNION SELECT name FROM admins"
        result = validate_and_sanitize_sql(sql, dialect="sqlite")
        self.assertIsInstance(result, SafeSQL)


class TestSQLSafetyLimit(unittest.TestCase):
    """Test LIMIT enforcement."""
    
    def test_inject_limit_when_missing(self):
        """LIMIT should be injected if missing."""
        result = validate_and_sanitize_sql("SELECT * FROM users", dialect="sqlite", max_limit=100)
        self.assertIn("LIMIT", result.sql.upper())
        self.assertEqual(result.limit, 100)
    
    def test_clamp_limit_when_too_high(self):
        """LIMIT should be clamped if higher than max."""
        result = validate_and_sanitize_sql("SELECT * FROM users LIMIT 9999", dialect="sqlite", max_limit=500)
        self.assertEqual(result.limit, 500)
    
    def test_preserve_limit_when_valid(self):
        """LIMIT should be preserved if within max."""
        result = validate_and_sanitize_sql("SELECT * FROM users LIMIT 50", dialect="sqlite", max_limit=500)
        self.assertEqual(result.limit, 50)


class TestSQLSafetyTableAllowlist(unittest.TestCase):
    """Test table allowlist validation."""
    
    def test_allow_permitted_table(self):
        """Query on allowed table should pass."""
        result = validate_and_sanitize_sql(
            "SELECT * FROM products", 
            dialect="sqlite", 
            allowed_tables=["products", "orders"]
        )
        self.assertIsInstance(result, SafeSQL)
    
    def test_block_forbidden_table(self):
        """Query on forbidden table should be blocked."""
        with self.assertRaises(SQLSafetyError) as context:
            validate_and_sanitize_sql(
                "SELECT * FROM secret_data",
                dialect="sqlite",
                allowed_tables=["products", "orders"]
            )
        self.assertIn("not allowed", str(context.exception))

    def test_cte_name_is_not_a_forbidden_table(self):
        """A WITH CTE referenced in FROM must not trip the table allowlist."""
        result = validate_and_sanitize_sql(
            "WITH c AS (SELECT a, COUNT(*) n FROM orders GROUP BY a) "
            "SELECT a, n FROM c ORDER BY n DESC",
            dialect="postgres",
            allowed_tables=["orders"],
        )
        self.assertEqual(result.tables, ("orders",))

    def test_cte_shadowing_a_real_forbidden_table_still_blocks_the_real_use(self):
        result = validate_and_sanitize_sql(
            "WITH orders AS (SELECT 1 AS a) SELECT a FROM orders",
            dialect="postgres",
            allowed_tables=["products"],
        )
        self.assertEqual(result.tables, ())


def _pg(sql, **kw):
    kw.setdefault("max_limit", 500)
    return validate_and_sanitize_sql(sql, dialect="postgres", **kw)


class TestRowCapCannotBeBypassed(unittest.TestCase):
    """A LIMIT that is not a plain integer literal is replaced by the cap."""

    def test_limit_all(self):
        r = _pg("SELECT * FROM students LIMIT ALL")
        self.assertEqual(r.limit, 500)
        self.assertIn("LIMIT 500", r.sql)
        self.assertNotIn("ALL", r.sql)

    def test_limit_subquery(self):
        r = _pg("SELECT * FROM students LIMIT (SELECT 1000000)")
        self.assertEqual(r.limit, 500)
        self.assertNotIn("1000000", r.sql)

    def test_limit_expression(self):
        r = _pg("SELECT * FROM students LIMIT 400 + 600")
        self.assertEqual(r.limit, 500)
        self.assertIn("LIMIT 500", r.sql)

    def test_fetch_first_over_cap(self):
        r = _pg("SELECT * FROM students FETCH FIRST 100000 ROWS ONLY")
        self.assertEqual(r.limit, 500)
        self.assertIn("LIMIT 500", r.sql)
        self.assertNotIn("100000", r.sql)

    def test_fetch_first_under_cap_is_kept(self):
        r = _pg("SELECT * FROM students FETCH FIRST 7 ROWS ONLY")
        self.assertEqual(r.limit, 7)

    def test_fetch_percent_is_capped(self):
        r = _pg("SELECT * FROM students FETCH FIRST 50 PERCENT ROWS ONLY")
        self.assertEqual(r.limit, 500)
        self.assertNotIn("PERCENT", r.sql.upper())

    def test_union_limit_all(self):
        r = _pg("SELECT a FROM t UNION SELECT a FROM u LIMIT ALL")
        self.assertEqual(r.limit, 500)

    def test_offset_is_preserved(self):
        r = _pg("SELECT * FROM students LIMIT 10 OFFSET 20")
        self.assertEqual(r.limit, 10)
        self.assertIn("OFFSET 20", r.sql)


class TestDisallowedFunctions(unittest.TestCase):
    """Functions that stall, reconfigure or escape the session are rejected."""

    def _blocked(self, sql, dialect="postgres"):
        with self.assertRaises(SQLSafetyError) as ctx:
            validate_and_sanitize_sql(sql, dialect=dialect, max_limit=500)
        self.assertIn("Function not allowed", str(ctx.exception))

    def test_pg_sleep(self):
        self._blocked("SELECT pg_sleep(600)")

    def test_pg_sleep_inside_a_table_query(self):
        self._blocked("SELECT s.id, pg_sleep(5) FROM students s")

    def test_pg_sleep_variants(self):
        self._blocked("SELECT pg_sleep_for('5 minutes')")

    def test_set_config(self):
        self._blocked("SELECT set_config('statement_timeout', '0', false)")

    def test_current_setting(self):
        self._blocked("SELECT current_setting('statement_timeout')")

    def test_server_files_and_large_objects(self):
        self._blocked("SELECT pg_read_file('/etc/passwd')")
        self._blocked("SELECT lo_import('/etc/passwd')")

    def test_dblink(self):
        self._blocked("SELECT * FROM dblink('host=x', 'SELECT 1') AS t(a int)")

    def test_backend_signals_and_locks(self):
        self._blocked("SELECT pg_terminate_backend(1)")
        self._blocked("SELECT pg_advisory_lock(1)")

    def test_mysql_sleep_and_benchmark(self):
        self._blocked("SELECT sleep(10)", dialect="mysql")
        self._blocked("SELECT benchmark(100000000, md5('x'))", dialect="mysql")

    def test_sqlite_memory_and_extensions(self):
        self._blocked("SELECT randomblob(1000000000)", dialect="sqlite")
        self._blocked("SELECT load_extension('x')", dialect="sqlite")

    def test_ordinary_functions_still_pass(self):
        r = _pg("SELECT school_id, COUNT(*), ROUND(AVG(gpa), 2), MAX(created_at) "
                "FROM students GROUP BY school_id")
        self.assertIn("COUNT", r.sql.upper())

    def test_generate_series_for_date_axes_still_passes(self):
        # Legitimate in trend queries; the statement timeout bounds its cost.
        r = _pg("SELECT d FROM generate_series(1, 12) AS d")
        self.assertEqual(r.limit, 500)


class TestSchemaQualifiedTables(unittest.TestCase):
    """The allowlist compares bare names, so other schemas are refused outright."""

    def test_other_schema_is_rejected(self):
        with self.assertRaises(SQLSafetyError) as ctx:
            _pg("SELECT * FROM other_schema.students", allowed_tables=["students"])
        self.assertIn("Schema not allowed", str(ctx.exception))

    def test_system_catalog_schema_is_rejected(self):
        with self.assertRaises(SQLSafetyError):
            _pg("SELECT * FROM pg_catalog.pg_authid")

    def test_catalog_qualified_is_rejected(self):
        with self.assertRaises(SQLSafetyError):
            _pg("SELECT * FROM otherdb.public.students", allowed_tables=["students"])

    def test_public_schema_is_allowed(self):
        r = _pg("SELECT * FROM public.students", allowed_tables=["students"])
        self.assertEqual(r.tables, ("students",))

    def test_allowed_schemas_can_be_widened(self):
        r = _pg("SELECT * FROM analytics.students", allowed_tables=["students"],
                allowed_schemas={"public", "analytics"})
        self.assertEqual(r.tables, ("students",))


class TestNoRawSqlFallback(unittest.TestCase):
    def test_render_failure_is_rejected_not_passed_through(self):
        from unittest import mock
        from sqlglot import exp
        with mock.patch.object(exp.Expression, "sql", side_effect=RuntimeError("boom")):
            with self.assertRaises(SQLSafetyError) as ctx:
                _pg("SELECT * FROM students")
        self.assertIn("re-rendered", str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
