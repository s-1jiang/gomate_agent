import asyncio
import threading

from app.core.errors import AppError
from app.retrieval.docx import MAX_FILE_BYTES, parse_docx, validate_filename


class DocumentImportService:
    """Bound upload buffers and XML parsing per API process, including disconnected callers."""

    def __init__(self, capacity=2):
        self.slots = threading.BoundedSemaphore(capacity)
        self.tasks = set()

    def finished(self, task):
        self.tasks.discard(task)
        self.slots.release()
        if not task.cancelled():
            task.exception()  # Retrieve failures even when the HTTP caller disconnected.

    async def parse(self, request, filename):
        validate_filename(filename)
        length = request.headers.get("content-length")
        if length is not None:
            try:
                length = int(length)
                if length < 0:
                    raise ValueError
            except ValueError:
                raise AppError("DOCUMENT_UPLOAD", "文件上传信息无效，请重新选择", 400) from None
            if length > MAX_FILE_BYTES:
                raise AppError("DOCUMENT_TOO_LARGE", "Word 文件不能超过 5 MB", 413)
        if not self.slots.acquire(blocking=False):
            raise AppError("DOCUMENT_BUSY", "文件处理较繁忙，请稍后重试", 503, retry_after=1)
        dispatched = False
        try:
            data = bytearray()
            try:
                async with asyncio.timeout(60):
                    async for chunk in request.stream():
                        if len(data) + len(chunk) > MAX_FILE_BYTES:
                            raise AppError("DOCUMENT_TOO_LARGE", "Word 文件不能超过 5 MB", 413)
                        data.extend(chunk)
            except TimeoutError:
                raise AppError("DOCUMENT_UPLOAD_TIMEOUT", "文件上传超时，请重试", 408) from None
            task = asyncio.create_task(asyncio.to_thread(parse_docx, bytes(data), filename))
            self.tasks.add(task)
            task.add_done_callback(self.finished)
            dispatched = True
            return await asyncio.shield(task)
        finally:
            if not dispatched:
                self.slots.release()

    async def close(self):
        await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
