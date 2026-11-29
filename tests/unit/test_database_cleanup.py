import sqlite3
from unittest.mock import Mock

import pytest

from app.db.database import Database


def test_failed_begin_always_closes_its_connection(tmp_path, monkeypatch):
    connection = Mock()
    connection.execute.side_effect = [None, None, sqlite3.OperationalError("database is locked")]
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connection)
    with (
        pytest.raises(sqlite3.OperationalError),
        Database(tmp_path / "unused.db").connect(write=True),
    ):
        raise AssertionError("A failed BEGIN must not enter the caller")
    connection.close.assert_called_once()
