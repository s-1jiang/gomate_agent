import asyncio
import threading

import pytest

from app.core.errors import AppError
from app.services.document_import import DocumentImportService


class Upload:
    def __init__(self, chunks, headers=None):
        self.chunks, self.headers = chunks, headers or {}

    async def stream(self):
        for chunk in self.chunks:
            yield chunk


def test_streamed_upload_limit_and_slot_release(docx_file):
    async def scenario():
        service = DocumentImportService(capacity=1)
        with pytest.raises(AppError) as error:
            await service.parse(Upload([b"0" * 3_000_000, b"0" * 2_000_001]), "large.docx")
        assert error.value.code == "DOCUMENT_TOO_LARGE"
        result = await service.parse(Upload([docx_file()]), "ok.docx")
        assert result.content == "Word knowledge" and not service.tasks

    asyncio.run(scenario())


def test_disconnect_does_not_release_a_running_parser_slot(docx_file, monkeypatch):
    async def scenario():
        service = DocumentImportService(capacity=1)
        entered, release = threading.Event(), threading.Event()

        def parse(data, name):
            entered.set()
            assert release.wait(5)
            return "parsed"

        monkeypatch.setattr("app.services.document_import.parse_docx", parse)
        request = asyncio.create_task(service.parse(Upload([docx_file()]), "ok.docx"))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            with pytest.raises(AppError) as error:
                await service.parse(Upload([]), "another.docx")
            assert error.value.code == "DOCUMENT_BUSY"
        finally:
            release.set()
            await service.close()
        assert not service.tasks
        assert await service.parse(Upload([docx_file()]), "recovered.docx") == "parsed"

    asyncio.run(scenario())
