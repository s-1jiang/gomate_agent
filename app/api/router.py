import asyncio
import json
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Header, Query, Request, Response

from app import __version__
from app.api.dependencies import CurrentUser, DatabaseDep, TokenDep
from app.core.browser_session import (
    SESSION_COOKIE,
    check_browser_request,
    clear_browser_session,
    set_browser_session,
)
from app.core.errors import AppError, not_found
from app.core.security import token_digest
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.retrieval.provider import configured, profile
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.store import RetrievalStore
from app.schemas.api import (
    ConversationCreate,
    ConversationOut,
    Credentials,
    LoginCredentials,
    MessageCreate,
    MessageOut,
    RetrievalSource,
    RunOut,
    TokenOut,
    UserOut,
)
from app.schemas.knowledge import DocumentCreate, DocumentOut, DocumentPreview, KnowledgeSearch
from app.security.admission import AdmissionLimiter

router = APIRouter(prefix="/api/v1")
Limit = Annotated[int, Query(ge=1, le=100)]


@router.get("/capabilities", tags=["system"])
def capabilities(request: Request):
    return {
        "version": __version__,
        "stage": "supervisor_itinerary",
        "task_execution_mode": request.app.state.settings.task_execution_mode,
        "task_queue": "rabbitmq"
        if request.app.state.settings.task_execution_mode == "queue"
        else None,
        "available": [
            "auth",
            "conversations",
            "message_persistence",
            "run_lifecycle",
            "text_chat",
            "private_text_knowledge",
            "retrieval_sources",
            "hybrid_private_retrieval",
            "retrieval_index_jobs",
            "supervisor_dispatch",
            "supervisor_review",
            "map_search",
            "map_display",
            "structured_itinerary",
            "route_time_validation",
            "optional_web_evidence",
        ],
        "planned": ["mcp", "profiles", "weather", "booking"],
        "retrieval_method": "hybrid_rrf" if configured(request.app.state.settings) else "lexical",
        "retrieval": {
            "lexical": "bm25",
            "dense_configured": configured(request.app.state.settings),
            "rerank_configured": configured(request.app.state.settings)
            and request.app.state.settings.rag_rerank_enabled,
            "vector_backend": request.app.state.settings.rag_vector_backend,
        },
        "model_provider": "deepseek",
        "map_provider": "amap",
        "proposed_map_provider": "amap",
    }


@router.post("/auth/register", response_model=UserOut, status_code=201, tags=["auth"])
def register(body: Credentials, request: Request, database: DatabaseDep):
    check_browser_request(request)
    return request.app.state.auth.register(
        body.username,
        body.password,
        request.app.state.client_addresses.resolve(request),
    )


@router.post("/auth/login", response_model=TokenOut, tags=["auth"])
def login(body: LoginCredentials, request: Request, database: DatabaseDep, response: Response):
    check_browser_request(request)
    response.headers["Cache-Control"] = "no-store"
    repository = AuthRepository(database)
    settings = request.app.state.settings
    result = request.app.state.auth.login(
        body.username,
        body.password,
        request.app.state.client_addresses.resolve(request),
        remember_me=body.remember_me,
    )
    previous = request.cookies.get(SESSION_COOKIE)
    if previous:
        repository.revoke(token_digest(previous))
    if body.remember_me:
        set_browser_session(
            response, request, result["access_token"], result["expires_in"], settings
        )
    else:
        clear_browser_session(response)
    return result


@router.post("/auth/logout", status_code=204, tags=["auth"])
def logout(request: Request, database: DatabaseDep, token: TokenDep):
    repository = AuthRepository(database)
    repository.revoke(token_digest(token))
    previous = request.cookies.get(SESSION_COOKIE)
    if previous and previous != token:
        repository.revoke(token_digest(previous))
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    clear_browser_session(response)
    return response


@router.get("/me", response_model=UserOut, tags=["auth"])
def me(database: DatabaseDep, token: TokenDep, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return AuthRepository(database).authenticate(token_digest(token))


@router.post(
    "/conversations", response_model=ConversationOut, status_code=201, tags=["conversations"]
)
def create_conversation(body: ConversationCreate, database: DatabaseDep, user: CurrentUser):
    return ConversationRepository(database, user).create(body.title)


@router.get("/conversations", response_model=list[ConversationOut], tags=["conversations"])
def list_conversations(
    database: DatabaseDep,
    user: CurrentUser,
    limit: Limit = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return ConversationRepository(database, user).list_conversations(limit, offset)


@router.delete("/conversations/{session_id}", status_code=204, tags=["conversations"])
def delete_conversation(session_id: str, database: DatabaseDep, user: CurrentUser):
    ConversationRepository(database, user).delete(session_id)
    return Response(status_code=204)


@router.get(
    "/conversations/{session_id}/messages", response_model=list[MessageOut], tags=["conversations"]
)
def list_messages(
    session_id: str,
    database: DatabaseDep,
    user: CurrentUser,
    limit: Limit = 50,
    after: Annotated[str | None, Query(max_length=128)] = None,
):
    return ConversationRepository(database, user).messages(session_id, limit, after)


@router.post(
    "/conversations/{session_id}/messages", response_model=RunOut, status_code=202, tags=["runs"]
)
def send_message(
    session_id: str,
    body: MessageCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    database: DatabaseDep,
    user: CurrentUser,
):
    repository = RunRepository(database, user)
    run, created = repository.accept(
        session_id,
        body.client_message_id,
        body.content,
        request.app.state.settings,
        address=request.app.state.client_addresses.resolve(request),
        request_id=getattr(request.state, "request_id", None),
    )
    if created and request.app.state.settings.task_execution_mode == "inline":
        background_tasks.add_task(request.app.state.chat.run, user, run["id"])
    return run


@router.get("/conversations/{session_id}/runs/latest", response_model=RunOut | None, tags=["runs"])
def latest_run(session_id: str, response: Response, database: DatabaseDep, user: CurrentUser):
    response.headers["Cache-Control"] = "no-store"
    return RunRepository(database, user).latest(session_id)


@router.get("/runs/{run_id}", response_model=RunOut, tags=["runs"])
def get_run(run_id: str, database: DatabaseDep, user: CurrentUser):
    return RunRepository(database, user).get(run_id)


@router.post("/runs/{run_id}/cancel", response_model=RunOut, tags=["runs"])
async def cancel_run(run_id: str, request: Request, database: DatabaseDep, user: CurrentUser):
    result = RunRepository(database, user).cancel(run_id)
    request.app.state.chat.cancel(user, run_id)
    return result


@router.post(
    "/knowledge/documents",
    response_model=DocumentOut,
    status_code=201,
    tags=["knowledge"],
)
def create_document(
    body: DocumentCreate, request: Request, database: DatabaseDep, user: CurrentUser
):
    AdmissionLimiter(database, request.app.state.settings).reserve(
        "knowledge", user_id=user.user_id
    )
    return KnowledgeRepository(database, user).create(body, settings=request.app.state.settings)


@router.post(
    "/knowledge/documents/parse",
    response_model=DocumentPreview,
    tags=["knowledge"],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
)
async def parse_document(
    request: Request,
    database: DatabaseDep,
    user: CurrentUser,
    filename: Annotated[str, Header(alias="X-Document-Filename", min_length=1, max_length=3072)],
):
    await asyncio.to_thread(
        AdmissionLimiter(database, request.app.state.settings).reserve,
        "knowledge_parse",
        user_id=user.user_id,
    )
    try:
        decoded_name = unquote(filename, errors="strict")
    except UnicodeError:
        raise AppError("DOCUMENT_FILENAME", "文件名无效，请重命名后上传", 400) from None
    return await request.app.state.document_import.parse(request, decoded_name)


@router.get("/knowledge/documents", response_model=list[DocumentOut], tags=["knowledge"])
def list_documents(
    database: DatabaseDep,
    user: CurrentUser,
    request: Request,
    session_id: Annotated[str | None, Query(max_length=128)] = None,
):
    items = KnowledgeRepository(database, user).list_documents(session_id)
    settings = request.app.state.settings
    statuses = {}
    if configured(settings):
        with database.connect() as connection:
            statuses = dict(
                connection.execute(
                    "SELECT document_id,state FROM knowledge_index_jobs "
                    "WHERE user_id=? AND profile=?",
                    (user.user_id, profile(settings)),
                ).fetchall()
            )
    return [
        {
            **item,
            "index_status": statuses.get(
                item["id"], "not_indexed" if configured(settings) else "disabled"
            ),
        }
        for item in items
    ]


@router.delete("/knowledge/documents/{document_id}", status_code=204, tags=["knowledge"])
def delete_document(document_id: str, database: DatabaseDep, user: CurrentUser):
    KnowledgeRepository(database, user).delete(document_id)
    return Response(status_code=204)


@router.post("/knowledge/search", response_model=list[RetrievalSource], tags=["knowledge"])
async def search_knowledge(
    body: KnowledgeSearch, database: DatabaseDep, user: CurrentUser, request: Request
):
    await asyncio.to_thread(RetrievalStore(database, user).authorize, body.session_id)
    await asyncio.to_thread(
        AdmissionLimiter(database, request.app.state.settings).reserve,
        "retrieval",
        user_id=user.user_id,
    )
    result = await request.app.state.retrieval.search(user, body.session_id, body.query, body.limit)
    return result["sources"]


@router.post("/knowledge/search/details", tags=["knowledge"])
async def search_knowledge_details(
    body: KnowledgeSearch, database: DatabaseDep, user: CurrentUser, request: Request
):
    await asyncio.to_thread(RetrievalStore(database, user).authorize, body.session_id)
    await asyncio.to_thread(
        AdmissionLimiter(database, request.app.state.settings).reserve,
        "retrieval",
        user_id=user.user_id,
    )
    return await request.app.state.retrieval.search(user, body.session_id, body.query, body.limit)


@router.post("/knowledge/documents/{document_id}/index", status_code=202, tags=["knowledge"])
def reindex_document(document_id: str, database: DatabaseDep, user: CurrentUser, request: Request):
    # Ownership precedes quota/configuration checks, including documents in other sessions.
    with database.connect() as connection:
        if not connection.execute(
            "SELECT 1 FROM knowledge_documents WHERE id=? AND user_id=? AND deleted_at IS NULL",
            (document_id, user.user_id),
        ).fetchone():
            raise not_found()
    if not configured(request.app.state.settings):
        raise AppError("RAG_NOT_CONFIGURED", "语义检索尚未配置", 503)
    AdmissionLimiter(database, request.app.state.settings).reserve(
        "knowledge", user_id=user.user_id
    )
    job = RetrievalStore(database, user).enqueue(
        document_id, profile(request.app.state.settings), force=True
    )
    return {"document_id": document_id, "index_status": job["state"]}


@router.get("/runs/{run_id}/retrieval", tags=["knowledge"])
def retrieval_diagnostics(run_id: str, database: DatabaseDep, user: CurrentUser):
    run = RunRepository(database, user).get(run_id)
    return json.loads(run["retrieval_diagnostics_json"])
