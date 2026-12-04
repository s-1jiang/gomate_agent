import asyncio
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException

from app import __version__
from app.api.maps import router as maps_router
from app.api.router import router
from app.core.browser_session import SESSION_COOKIE, clear_browser_session
from app.core.config import Settings
from app.core.errors import AppError
from app.db.database import Database
from app.db.repositories import AuthRepository, interrupt_pending_runs
from app.integrations.deepseek import DeepSeekClient
from app.integrations.map_style import MapStyleProxy
from app.jobs.dispatcher import QueueDispatcher
from app.observability.errors import classify_error
from app.observability.http import request_context
from app.observability.router import router as observation_router
from app.retrieval.indexing import KnowledgeIndexer
from app.runtime.router import router as execution_router
from app.security.client_address import ClientAddressResolver
from app.services.auth import AuthService
from app.services.chat import ChatService
from app.services.document_import import DocumentImportService


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings()
    database = Database.from_settings(config)
    chat = ChatService(database, config, DeepSeekClient(config))
    indexer = KnowledgeIndexer(database, config)
    document_import = DocumentImportService()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        try:
            await asyncio.to_thread(database.migrate)
            if config.task_execution_mode == "inline":
                await asyncio.to_thread(interrupt_pending_runs, database)
                indexer.start()
            else:
                application.state.dispatcher = QueueDispatcher(database, config)
                application.state.dispatcher.start()
            yield
        finally:
            if hasattr(application.state, "dispatcher"):
                await application.state.dispatcher.close()
            await indexer.close()
            await document_import.close()
            await chat.close()
            await asyncio.to_thread(database.close)

    application = FastAPI(
        title=config.app_name,
        version=__version__,
        lifespan=lifespan,
        description="GoMate：Supervisor 同城行程规划、地点搜索、文字聊天与可追溯来源。",
    )
    application.state.settings = config
    application.state.database = database
    application.state.chat = chat
    application.state.retrieval = chat.retrieval
    application.state.knowledge_indexer = indexer
    application.state.document_import = document_import
    application.state.auth = AuthService(AuthRepository(database), config)
    application.state.client_addresses = ClientAddressResolver(config)
    application.state.map_style = MapStyleProxy(config)
    application.middleware("http")(request_context)

    def error_response(
        request: Request, code: str, message: str, status: int, details=None, retry_after=None
    ):
        classification = classify_error(code, status)
        error = {
            "code": code,
            "message": message,
            "request_id": getattr(request.state, "request_id", None),
            "category": classification.category,
            "origin": classification.origin,
        }
        if details is not None:
            error["details"] = details
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
        if retry_after is not None:
            headers["Retry-After"] = str(max(1, int(retry_after)))
        response = JSONResponse({"error": error}, status_code=status, headers=headers)
        if (
            status == 401
            and request.cookies.get(SESSION_COOKIE)
            and request.url.path != "/api/v1/auth/login"
        ):
            clear_browser_session(response)
        return response

    @application.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        return error_response(
            request, exc.code, exc.message, exc.status_code, retry_after=exc.retry_after
        )

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Do not echo raw inputs: validation failures can contain passwords or tokens.
        details = [
            {"loc": item["loc"], "msg": item["msg"], "type": item["type"]} for item in exc.errors()
        ]
        return error_response(request, "INVALID_ARGUMENT", "请求参数不合法", 422, details)

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error_response(request, f"HTTP_{exc.status_code}", str(exc.detail), exc.status_code)

    @application.exception_handler(psycopg.Error)
    async def database_error(request: Request, exc):
        # Driver diagnostics can contain SQL, account names and data; never echo them.
        return error_response(request, "DATABASE_ERROR", "数据暂时无法处理，请稍后重试", 500)

    @application.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @application.get("/health/live", tags=["health"])
    def live():
        return {"status": "ok", "version": __version__}

    @application.get("/health/ready", tags=["health"])
    def ready():
        with database.connect() as connection:
            connection.execute("SELECT version FROM schema_migrations LIMIT 1").fetchone()
        result = {
            "status": "ok",
            "database": database.dialect,
            "task_execution_mode": config.task_execution_mode,
        }
        if config.task_execution_mode == "queue":
            result["outbox_dispatcher"] = application.state.dispatcher.state
        return result

    application.include_router(router)
    application.include_router(maps_router)
    application.include_router(observation_router)
    application.include_router(execution_router)
    return application


app = create_app()
