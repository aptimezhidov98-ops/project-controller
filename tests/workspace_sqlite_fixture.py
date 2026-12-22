"""Test-only connection lifetime tracking, independent of OS unlink semantics."""

import sqlite3
from contextlib import closing, contextmanager
from unittest.mock import patch


@contextmanager
def fixture_connection(path):
    """Commit/rollback the fixture transaction, then close its actual handle."""
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def require_explicit_sqlite_close(case):
    """Retain actual connections until assertions run before temp directory cleanup."""
    original_connect = sqlite3.connect
    opened = []
    closed = set()

    def connect(*args, **kwargs):
        # Keep injected factories (for example the lost-commit simulation).
        base = kwargs.pop("factory", sqlite3.Connection)

        class TrackedConnection(base):
            def close(self):
                super().close()
                closed.add(id(self))

        db = original_connect(*args, **kwargs, factory=TrackedConnection)
        opened.append(db)
        return db

    patcher = patch.object(sqlite3, "connect", side_effect=connect)
    patcher.start()
    case.addCleanup(patcher.stop)

    def verify():
        remaining = {id(db) for db in opened} - closed
        case.assertEqual(len(remaining), 0, "SQLite connection left open before temporary directory cleanup")
        opened.clear()

    # Registered after TemporaryDirectory.cleanup: unittest cleanups run LIFO.
    case.addCleanup(verify)
