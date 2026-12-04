from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def docx_file():
    def build(body="<w:p><w:r><w:t>Word knowledge</w:t></w:r></w:p>", *, xml=None, extra=None):
        document = (
            xml
            if xml is not None
            else (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body>{body}</w:body></w:document>"
            ).encode()
        )
        entries = {
            "[Content_Types].xml": (
                b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                b'<Override PartName="/word/document.xml" ContentType="application/vnd.'
                b'openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
            ),
            "_rels/.rels": (
                b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
                b'2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
            ),
            "word/document.xml": document,
            **(extra or {}),
        }
        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            for name, content in entries.items():
                archive.writestr(name, content)
        return output.getvalue()

    return build


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        database_url="",
        database_path=tmp_path / "gomate.db",
        deepseek_api_key="",
        amap_min_interval_seconds=0,
    )


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture
def login(client):
    def create_user(username="alice"):
        credentials = {"username": username, "password": "test-password-12345"}
        registered = client.post("/api/v1/auth/register", json=credentials)
        assert registered.status_code == 201
        response = client.post("/api/v1/auth/login", json=credentials)
        assert response.status_code == 200
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    return create_user
