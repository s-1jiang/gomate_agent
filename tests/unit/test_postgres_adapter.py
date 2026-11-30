import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.db.database import Database
from app.db.postgres import Record, parameters


def test_parameters_keep_quoted_question_marks_comments_and_values_separate():
    query = "SELECT '?', \"?\", ? -- ?\n/* ? */ WHERE name LIKE '50%' AND text=?"
    assert (
        parameters(query)
        == "SELECT '?', \"?\", %s -- ?\n/* ? */ WHERE name LIKE '50%%' AND text=%s"
    )


def test_row_supports_mapping_positional_and_tuple_repository_contracts():
    row = Record(("id", "name"), (1, "测试"))
    assert dict(row) == {"id": 1, "name": "测试"}
    assert tuple(row) == (1, "测试") and row[0] == row["id"]
    assert dict([Record(("label", "total"), ("answer", 3))]) == {"answer": 3}


@pytest.mark.parametrize(
    "url", ["mysql://u:p@host/db", "postgresql://host", "postgresql://host:0/db"]
)
def test_invalid_database_urls_hide_credentials(url):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, database_url=url)
    assert url not in str(error.value)


def test_database_url_is_secret_and_legacy_path_still_selects_sqlite(tmp_path):
    config = Settings(_env_file=None, database_url="postgresql://user:CANARY@host/db")
    assert "CANARY" not in repr(config)
    assert Database(tmp_path / "test.db").dialect == "sqlite"
