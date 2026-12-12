import logging
import time
from typing import Optional, Tuple

import pandas as pd
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

# SQLite calls the progress handler every N virtual-machine instructions; a
# non-zero return aborts the running statement ("interrupted").
_SQLITE_PROGRESS_STEPS = 10_000


def create_readonly_engine(dsn: str, timeout_seconds: int) -> Engine:
    """Engine for a Datasource, with a statement timeout the query cannot lift.

    The role on the STS database already carries ``statement_timeout``, but a
    session can change its own setting, and SQLite has none at all. So the
    timeout is applied again on every pool checkout and committed, which means
    each request starts from the configured value whatever ran on that
    connection before. ``timeout_seconds <= 0`` disables it.
    """
    engine = create_engine(dsn, pool_pre_ping=True)
    if timeout_seconds and timeout_seconds > 0:
        _install_statement_timeout(engine, timeout_seconds)
    return engine


def _install_statement_timeout(engine: Engine, timeout_seconds: int) -> None:
    backend = engine.dialect.name
    millis = int(timeout_seconds * 1000)

    if backend == "sqlite":
        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_conn, record):
            state = {"deadline": None}
            record.info["timeout_state"] = state

            def _abort_when_late():
                deadline = state["deadline"]
                return 1 if deadline is not None and time.monotonic() > deadline else 0

            dbapi_conn.set_progress_handler(_abort_when_late, _SQLITE_PROGRESS_STEPS)

        @event.listens_for(engine, "checkout")
        def _sqlite_checkout(dbapi_conn, record, proxy):
            state = record.info.get("timeout_state")
            if state is not None:
                state["deadline"] = time.monotonic() + timeout_seconds
        return

    if backend == "postgresql":
        statement = f"SET statement_timeout = {millis}"
    elif backend in ("mysql", "mariadb"):
        statement = f"SET SESSION MAX_EXECUTION_TIME = {millis}"
    else:
        logger.warning("No statement timeout support for dialect %s", backend)
        return

    @event.listens_for(engine, "checkout")
    def _apply_timeout(dbapi_conn, record, proxy):
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute(statement)
        finally:
            cursor.close()
        # Commit so the setting is session-level, not undone by the rollback
        # that resets the connection when it returns to the pool.
        dbapi_conn.commit()


def run_select(db, sql: str, max_rows: int) -> pd.DataFrame:
    """Run one validated SELECT and return at most ``max_rows`` rows.

    The LIMIT from ``validate_and_sanitize_sql`` is the main cap; this is the
    last line of defence should a query still yield more. Rows are read in
    chunks of ``max_rows`` from a streaming cursor and only the first chunk is
    kept, so an oversized result is never pulled into memory whole. Type
    handling is the same as plain ``pd.read_sql``.

    ``db`` is a SQLAlchemy Engine or a DBAPI connection (tests use sqlite3).
    """
    chunk = max(int(max_rows), 1)
    if isinstance(db, Engine):
        with db.connect().execution_options(stream_results=True) as conn:
            return _first_chunk(pd.read_sql(sql, conn, chunksize=chunk))
    return _first_chunk(pd.read_sql(sql, db, chunksize=chunk))


def _first_chunk(chunks) -> pd.DataFrame:
    try:
        return next(iter(chunks))
    except StopIteration:
        return pd.DataFrame()
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()

class ConnectionManager:
    @staticmethod
    def get_db_engine(db_type: str, db_config: dict) -> Tuple[Optional[Engine], Optional[str]]:
        """Create a database connection engine."""
        try:
            if db_type == "SQLite":
                db_path = f"sqlite:///{db_config['database']}"
            elif db_type == "MySQL":
                # Validation: Ensure User and Database are present (Password can be empty)
                if not db_config.get('user') or not db_config.get('database'):
                     return None, "MySQL requires at least User and Database Name."
                     
                # Ensure pymysql is installed or use default
                password = db_config.get('password', '')
                db_path = f"mysql+pymysql://{db_config['user']}:{password}@{db_config['host']}:{db_config['port']}/{db_config['database']}?charset=utf8mb4"
            elif db_type == "PostgreSQL":
                # Ensure psycopg2 is installed
                db_path = f"postgresql+psycopg2://{db_config['user']}:{db_config['password']}@{db_config['host']}:{db_config['port']}/{db_config['database']}"
            else:
                return None, f"Unsupported database type: {db_type}"
            
            engine = create_engine(db_path)
            # Test connection
            with engine.connect():
                pass
            return engine, None
        except Exception as e:
            return None, str(e)
