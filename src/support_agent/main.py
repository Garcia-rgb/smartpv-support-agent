import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import tarfile
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from . import __version__
from .admin_routes import router as admin_router
from .config import Settings, get_settings, validate_runtime_settings
from .data_routes import router as data_router
from .db import create_schema, get_db, verify_runtime_database_ready
from .models import (
    AuditLog,
    Conversation,
    DocumentChunk,
    Feedback,
    LoginSession,
    Message,
    MessageImage,
    OamPackageArtifact,
    OamSessionContext,
    SourceDocument,
    UserAccount,
    utcnow,
)
from .observability import (
    configure_file_logging,
    configure_tracing,
    request_observability,
    start_span,
    stop_tracing,
    stream_emitter,
    trace_event,
)
from .schemas import (
    ActionParams,
    AuthResponse,
    ChatRequest,
    ChatResponse,
    DocumentResponse,
    EvaluationResponse,
    FeedbackRequest,
    GeneratedPackageView,
    LoginRequest,
    ManagedUser,
    ManagedUserList,
    MessageImageView,
    MessageView,
    PasswordChangeRequest,
    PointTableGenerateRequest,
    QuizResponse,
    RegistrationRequest,
    SessionListResponse,
    SessionResponse,
    SessionSummary,
    TicketCreateRequest,
    UnifiedInputResponse,
    UserCreateRequest,
    UserCredentialResponse,
    UserStatusRequest,
)
from .service_routes import router as service_router
from .services.admission import RejectedBeforeProcessing, run_file_work
from .services.agent import SupportAgent
from .services.auth import (
    COOKIE_NAME,
    SESSION_SECONDS,
    admin_user,
    csrf_token,
    current_user,
    hash_password,
    token_hash,
    verify_password,
)
from .services.automatic_backup import backup_loop
from .services.backups import archive_source
from .services.business_skills import SKILLS, select_skill
from .services.cache import close_store, get_rate_limiter, get_store
from .services.evaluation import describe_model, run_evaluation, summarize_layers
from .services.general_questions import general_question
from .services.input_routing import is_quiz
from .services.issue_input import prepare_screenshot_question
from .services.knowledge_access import readable_chunk_clause, require_readable_history
from .services.llm import OpenAICompatibleClient
from .services.oam_models import compile_south_model, scan_model_library
from .services.oam_pack import (
    DevicePlan,
    build_oam_package,
    build_point_pack_zip,
    classify_pack_attachment,
    extract_device_plan,
    index_oam_tar,
    inspect_oam_backup,
)
from .services.pointtable import MAX_BYTES as MAX_PROTOCOL_BYTES
from .services.pointtable import PointTableError, generate_csv, validate_points
from .services.privacy import classify_question
from .services.quiz import answer_question, recognize_image
from .services.rag import RAGService
from .services.reliable_input import reliable_input
from .services.runtime_identity import runtime_identity
from .services.semantic import EmbeddingUnavailableError
from .streaming import stream_response


def locate_static_dir() -> Path | None:
    """找到内置客户端页面所在目录；找不到就返回 None，纯 API 模式照常工作。

    装成 wheel 后包在 site-packages 里，页面不在包的旁边；容器里工作目录才是 /app。
    所以按「环境变量 → 仓库布局 → 当前工作目录 → 包目录」的顺序找，而不是写死一个相对路径。
    """
    candidates = []
    configured = os.environ.get("SMARTPV_STATIC_DIR")
    if configured:
        candidates.append(Path(configured))
    package_dir = Path(__file__).resolve().parent
    candidates.append(package_dir.parents[1] / "static")  # 仓库布局：<repo>/static
    candidates.append(Path.cwd() / "static")  # 容器与源码目录直接启动
    candidates.append(package_dir / "static")  # 打包时若把页面放进包内
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


STATIC_DIR = locate_static_dir()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """统一 PostgreSQL 运行入口：只验版本、结构与向量维度，严禁隐式建表。"""
    settings = get_settings()
    validate_runtime_settings(settings)
    configure_file_logging(settings.log_dir)
    allow_legacy_create = await verify_runtime_database_ready(settings)
    if allow_legacy_create:
        await create_schema()
    tracer_provider = configure_tracing(
        settings.otel_exporter_otlp_endpoint, settings.otel_service_name,
    )
    if settings.database_url.lower().startswith("postgresql"):
        from pathlib import Path as _Path

        from .services.pg_continuous_backup import PG_BACKUP_REGISTRY, spot_check_pg_registry

        bdir = _Path(settings.backup_dir)
        if (bdir / PG_BACKUP_REGISTRY).is_file():
            await asyncio.to_thread(
                spot_check_pg_registry,
                bdir,
                database_url=settings.database_url,
                data_root=(
                    _Path(os.environ["SUPPORT_AGENT_DATA_DIR"])
                    if os.environ.get("SUPPORT_AGENT_DATA_DIR")
                    else None
                ),
            )
    backup_task = (
        asyncio.create_task(backup_loop(settings))
        if settings.automatic_backup_enabled
        else None
    )
    try:
        yield
    finally:
        if backup_task:
            backup_task.cancel()
            try:
                await backup_task
            except asyncio.CancelledError:
                pass
        try:
            await close_store()
        finally:
            await asyncio.to_thread(stop_tracing, tracer_provider)


app = FastAPI(
    title="SmartPV 光伏助手",
    version=__version__,
    description="SmartPV 光伏助手：RAG、工具调用、人工确认、评测与审计",
    lifespan=lifespan,
)
app.middleware("http")(request_observability)
app.include_router(admin_router)
app.include_router(service_router)
app.include_router(data_router)


@app.post("/point-tables/validate")
async def validate_point_table(request: PointTableGenerateRequest,
                               user: Annotated[UserAccount | None, Depends(current_user)]) -> dict:
    return validate_points(request.direction, request.fields, request.points, request.devices)

DbDep = Annotated[AsyncSession, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
UploadDep = Annotated[UploadFile, File()]
OptionalQuizUpload = Annotated[UploadFile | None, File()]
OptionalQuizText = Annotated[str | None, Form()]
UserHeader = Annotated[str, Header()]
AuthenticatedUser = Annotated[UserAccount | None, Depends(current_user)]
AdminUser = Annotated[UserAccount | None, Depends(admin_user)]

# 上面的类型别名同时描述参数类型和 FastAPI 的依赖来源，减少接口中的重复代码。


@app.post("/auth/login", response_model=AuthResponse)
async def login(
    credentials: LoginRequest,
    request: Request,
    response: Response,
    db: DbDep,
    settings: SettingsDep,
) -> AuthResponse:
    if not settings.auth_enabled:
        raise HTTPException(404, "登录未启用")
    login_origin = request.client.host if request.client else "unknown"
    rate = await get_rate_limiter(settings).check(f"login:{login_origin}")
    if not rate.allowed:
        raise HTTPException(429, "登录尝试过于频繁，请稍后再试", headers=rate.headers)
    account = await db.scalar(
        select(UserAccount).where(UserAccount.username == credentials.username)
    )
    if not account or not account.active or not verify_password(
        credentials.password, account.password_hash
    ):
        raise HTTPException(401, "账号或密码错误")
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(
        token_hash=token_hash(token), user_id=account.id,
        expires_at=int(time.time()) + SESSION_SECONDS,
    ))
    db.add(AuditLog(actor=account.id, action="login", resource="session"))
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_SECONDS,
        httponly=True, secure=settings.app_env != "development" or request.url.scheme == "https",
        samesite="lax", path="/",
    )
    return AuthResponse(
        user_id=account.id, username=account.username, role=account.role,
        csrf_token=csrf_token(token, settings.confirmation_secret),
    )


@app.get("/auth/me", response_model=AuthResponse)
async def auth_me(
    request: Request, response: Response, user: AuthenticatedUser, settings: SettingsDep,
) -> AuthResponse:
    if user is None:
        raise HTTPException(401, "请先登录")
    response.headers["Cache-Control"] = "no-store"
    return AuthResponse(
        user_id=user.id, username=user.username, role=user.role,
        csrf_token=csrf_token(request.cookies[COOKIE_NAME], settings.confirmation_secret),
    )


@app.post("/auth/logout", status_code=204)
async def logout(
    request: Request, response: Response, user: AuthenticatedUser, db: DbDep,
) -> None:
    if user is None:
        raise HTTPException(401, "请先登录")
    login_session = await db.get(LoginSession, token_hash(request.cookies[COOKIE_NAME]))
    if login_session:
        await db.delete(login_session)
        await db.commit()
    response.delete_cookie(COOKIE_NAME, path="/")


@app.post("/auth/password", status_code=204)
async def change_password(
    body: PasswordChangeRequest,
    response: Response,
    user: AuthenticatedUser,
    db: DbDep,
) -> None:
    if user is None:
        raise HTTPException(401, "请先登录")
    if not verify_password(body.current_password, user.password_hash):
        raise HTTPException(400, "当前密码错误")
    user.password_hash = hash_password(body.new_password)
    sessions = (await db.scalars(
        select(LoginSession).where(LoginSession.user_id == user.id)
    )).all()
    for session in sessions:
        await db.delete(session)
    db.add(AuditLog(actor=user.id, action="password_changed", resource=user.id))
    await db.commit()
    response.delete_cookie(COOKIE_NAME, path="/")


def _user_name(raw: str) -> str:
    name = raw.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,31}", name):
        raise HTTPException(400, "登录名须为 3–32 位字母、数字、点、下划线或短横线")
    return name


async def _revoke_logins(db: AsyncSession, user_id: str) -> None:
    sessions = (await db.scalars(
        select(LoginSession).where(LoginSession.user_id == user_id)
    )).all()
    for session in sessions:
        await db.delete(session)


async def _managed_user(db: AsyncSession, user_id: str) -> UserAccount:
    user = await db.get(UserAccount, user_id)
    if not user or user.role != "user":
        raise HTTPException(404, "用户不存在")
    return user


@app.get("/admin/users", response_model=ManagedUserList)
async def list_users(db: DbDep, admin: AdminUser) -> ManagedUserList:
    if admin is None:
        raise HTTPException(403, "需要管理员权限")
    users = (await db.scalars(
        select(UserAccount).where(UserAccount.role == "user")
        .order_by(UserAccount.created_at.desc(), UserAccount.username)
    )).all()
    return ManagedUserList(items=users)


@app.post("/admin/users", response_model=UserCredentialResponse, status_code=201)
async def create_user(
    body: UserCreateRequest, response: Response, db: DbDep, admin: AdminUser,
) -> UserCredentialResponse:
    if admin is None:
        raise HTTPException(403, "需要管理员权限")
    password = secrets.token_urlsafe(12)
    user = await _create_regular_user(db, body.username, password, actor=admin.id)
    response.headers["Cache-Control"] = "no-store"
    return UserCredentialResponse(user=user, initial_password=password)


async def _create_regular_user(
    db: AsyncSession, username: str, password: str, actor: str | None = None,
) -> UserAccount:
    username = _user_name(username)
    if await db.scalar(select(UserAccount.id).where(UserAccount.username == username)):
        raise HTTPException(409, "登录名已存在")
    password_hash = await run_in_threadpool(hash_password, password)
    user = UserAccount(username=username, password_hash=password_hash, role="user")
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, "登录名已存在") from exc
    db.add(AuditLog(
        actor=actor or user.id,
        action="user_created" if actor else "user_registered",
        resource=user.id,
    ))
    await db.commit()
    await db.refresh(user)
    return user


@app.get("/auth/registration")
async def registration_status(settings: SettingsDep, response: Response) -> dict[str, bool]:
    response.headers["Cache-Control"] = "no-store"
    return {"enabled": settings.auth_enabled and bool(settings.registration_invite_code)}


@app.post("/auth/register", response_model=ManagedUser, status_code=201)
async def register(
    body: RegistrationRequest, request: Request, response: Response,
    db: DbDep, settings: SettingsDep,
) -> ManagedUser:
    invite = settings.registration_invite_code
    if not settings.auth_enabled or not invite:
        raise HTTPException(404, "注册未开放")
    origin = request.client.host if request.client else "unknown"
    rate = await get_rate_limiter(settings).check(f"register:{origin}")
    if not rate.allowed:
        raise HTTPException(429, "注册尝试过于频繁，请稍后再试", headers=rate.headers)
    if not hmac.compare_digest(body.invite_code.encode(), invite.get_secret_value().encode()):
        raise HTTPException(403, "邀请码无效")
    user = await _create_regular_user(db, body.username, body.password)
    response.headers["Cache-Control"] = "no-store"
    return ManagedUser.model_validate(user)


@app.patch("/admin/users/{user_id}/status", response_model=ManagedUser)
async def set_user_status(
    user_id: str, body: UserStatusRequest, db: DbDep, admin: AdminUser,
) -> ManagedUser:
    if admin is None:
        raise HTTPException(403, "需要管理员权限")
    user = await _managed_user(db, user_id)
    user.active = body.active
    if not body.active:
        await _revoke_logins(db, user.id)
    db.add(AuditLog(
        actor=admin.id, action="user_enabled" if body.active else "user_disabled",
        resource=user.id,
    ))
    await db.commit()
    await db.refresh(user)
    return ManagedUser.model_validate(user)


@app.post("/admin/users/{user_id}/reset-password", response_model=UserCredentialResponse)
async def reset_user_password(
    user_id: str, response: Response, db: DbDep, admin: AdminUser,
) -> UserCredentialResponse:
    if admin is None:
        raise HTTPException(403, "需要管理员权限")
    user = await _managed_user(db, user_id)
    password = secrets.token_urlsafe(12)
    user.password_hash = hash_password(password)
    await _revoke_logins(db, user.id)
    db.add(AuditLog(actor=admin.id, action="user_password_reset", resource=user.id))
    await db.commit()
    await db.refresh(user)
    response.headers["Cache-Control"] = "no-store"
    return UserCredentialResponse(user=user, initial_password=password)


@app.post("/point-tables/parse")
async def parse_point_table_protocol(
    user: AuthenticatedUser, settings: SettingsDep, direction: Annotated[str, Form()],
    file: Annotated[UploadFile | None, File()] = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
) -> dict:
    if user is None:
        raise HTTPException(403, "需要登录账号")
    uploads = ([file] if file else []) + (files or [])
    if not 1 <= len(uploads) <= 10:
        raise HTTPException(422, "每次请选择1～10个来源文件")
    sources = []
    total = 0
    for upload in uploads:
        data = await upload.read(MAX_PROTOCOL_BYTES + 1)
        total += len(data)
        if len(data) > MAX_PROTOCOL_BYTES or total > 20 * 1024 * 1024:
            raise HTTPException(422, "单文件不得超过10MB，合计不得超过20MB")
        sources.append((upload.filename or "", data))
    try:
        from .services.pointtable_excel import parse_protocol_batch

        result = await run_file_work(
            "point_table", settings.point_table_max_in_flight,
            parse_protocol_batch, sources, direction,
        )
    except PointTableError as exc:
        raise HTTPException(422, str(exc)) from exc
    return result


@app.post("/point-tables/generate")
async def make_point_table(
    body: PointTableGenerateRequest, user: AuthenticatedUser, db: DbDep, settings: SettingsDep,
) -> Response:
    if user is None:
        raise HTTPException(403, "需要登录账号")
    try:
        if body.output_format == "xlsx":
            from .services.pointtable_workbook import generate_review_workbook

            generator = generate_review_workbook
        else:
            generator = generate_csv
        content, filename = await run_file_work(
            "point_table", settings.point_table_max_in_flight,
            generator, body.direction, body.fields, body.points, body.devices,
        )
    except PointTableError as exc:
        raise HTTPException(422, str(exc)) from exc
    db.add(AuditLog(actor=user.id, action="point_table_generated", resource=body.direction,
                    detail={"points": len(body.points), "devices": len(body.devices),
                            "format": body.output_format}))
    await db.commit()
    return Response(
        content=content,
        media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    if body.output_format == "xlsx" else "text/csv; charset=utf-8"),
        headers={
            "Content-Disposition": (
                "attachment; filename=point-table." + body.output_format + "; filename*=UTF-8''"
                + quote(filename)
            ),
            "Cache-Control": "no-store",
        },
    )


@app.get("/health")
async def health(settings: SettingsDep) -> dict:
    # 把向量后端报出来：它决定了库里存的是哈希向量还是语义向量，
    # 排查「检索结果不对」时这是第一个要确认的事。
    # 缓存状态同理：显示降级时，命中率下降和限流变松都是预期内的，
    # 不用去代码里猜现在到底走的哪条路。
    local_llm_reachable = False
    if settings.local_llm_enabled:
        parsed = urlsplit(settings.local_llm_base_url or "")
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(parsed.hostname, parsed.port or 80), timeout=0.5
            )
            writer.close()
            await writer.wait_closed()
            local_llm_reachable = True
        except (OSError, TimeoutError):
            pass
    return {
        "status": "ok",
        "version": __version__,
        "environment": settings.app_env,
        "llm_enabled": settings.llm_enabled,
        "public_chat_enabled": settings.public_chat_enabled,
        "knowledge_access_enabled": settings.knowledge_access_enabled,
        "local_llm_enabled": settings.local_llm_enabled,
        "local_llm_reachable": local_llm_reachable,
        "privacy_routing_enabled": settings.privacy_routing_enabled,
        "embedding_backend": settings.embedding_backend,
        "embedding_dimension": settings.vector_dimension,
        "cache": get_store(settings).describe(),
        "rate_limit": {
            "requests": settings.rate_limit_requests,
            "window_seconds": settings.rate_limit_window_seconds,
        },
    }


@app.post("/documents", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadDep,
    db: DbDep,
    settings: SettingsDep,
    _admin: AdminUser,
) -> DocumentResponse:
    filename = Path(file.filename or "").name
    if not filename:
        raise HTTPException(400, "文件名不能为空")
    data = await file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, "文件超过大小限制")
    try:
        document, chunks, duplicate = await RAGService(
            db, settings=settings
        ).ingest(filename, file.content_type or "application/octet-stream", data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except EmbeddingUnavailableError as exc:
        raise HTTPException(503, f"本地检索未就绪：{exc}") from exc
    await run_in_threadpool(archive_source, settings, filename, data)
    db.add(AuditLog(actor=_admin.id if _admin else "system", action="document_imported",
                    resource=document.id, detail={"chunks": chunks, "duplicate": duplicate}))
    await db.commit()
    return DocumentResponse(
        id=document.id, filename=document.filename, chunks=chunks, duplicate=duplicate
    )


@app.post("/quiz/analyze", response_model=QuizResponse)
async def analyze_quiz(
    db: DbDep,
    settings: SettingsDep,
    _user: AuthenticatedUser,
    file: OptionalQuizUpload = None,
    recognized_text: OptionalQuizText = None,
) -> QuizResponse:
    """图片只在本机内存中识别；可提交修正后的文字重新分析。"""
    if recognized_text:
        raw_text = recognized_text.strip()
    elif file:
        if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise HTTPException(400, "请上传 PNG、JPG 或 WebP 图片")
        data = await file.read(settings.max_upload_bytes + 1)
        if len(data) > settings.max_upload_bytes:
            raise HTTPException(413, "图片超过大小限制")
        try:
            raw_text = await run_file_work("ocr", settings.ocr_max_in_flight, recognize_image, data)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        raise HTTPException(400, "请上传题目截图或填写识别文字")
    try:
        rag = RAGService(db, settings=settings, reader=_user)
        decision = (
            await classify_question(raw_text, rag, settings)
            if settings.privacy_routing_enabled else None
        )
        public = decision is not None and decision.scope == "public"
        return await answer_question(
            db,
            raw_text,
            chunk_size=settings.chunk_size,
            overlap=settings.chunk_overlap,
            llm_client=OpenAICompatibleClient(
                settings, local=(
                    (settings.auto_public_chat or settings.approved_remote_payloads is not None)
                    and not public
                ),
            ),
            visibility="public" if public else None,
            rag=rag,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except EmbeddingUnavailableError as exc:
        raise HTTPException(503, f"本地检索未就绪：{exc}") from exc


@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    db: DbDep,
    settings: SettingsDep,
    response: Response,
    user: AuthenticatedUser,
) -> ChatResponse:
    return await _answer_chat(request, db, settings, response, user)


@app.post("/chat/stream")
async def chat_stream(
    request: ChatRequest, db: DbDep, settings: SettingsDep,
    response: Response, user: AuthenticatedUser,
):
    return stream_response(lambda: _answer_chat(request, db, settings, response, user))


async def _answer_chat(
    request: ChatRequest, db: AsyncSession, settings: Settings, response: Response,
    user: UserAccount | None, *, has_attachments: bool = False,
) -> ChatResponse:
    # 限流放在最前面：被拒的请求不该产生会话、消息和模型调用。
    # 一次 /chat 可能触发多轮模型往返，是整套接口里最贵的那一个。
    user_id = user.id if user else request.user_id
    decision = await get_rate_limiter(settings).check(user_id)
    if not decision.allowed:
        raise RejectedBeforeProcessing(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"请求过于频繁，请 {decision.retry_after} 秒后重试",
            headers=decision.headers,
        )
    response.headers.update(decision.headers)
    try:
        with start_span("smartpv.chat.respond", attachments=has_attachments):
            return await SupportAgent(db, settings, reader=user).respond(
                request.message, request.session_id, user_id, has_attachments=has_attachments,
            )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except EmbeddingUnavailableError as exc:
        raise HTTPException(503, f"本地检索未就绪：{exc}") from exc


@app.get("/ready")
async def ready(db: DbDep, settings: SettingsDep) -> dict:
    try:
        await db.execute(select(1))
    except Exception as exc:
        raise HTTPException(503, "数据库未就绪") from exc
    return {"status": "ready", "version": __version__,
            "instance": runtime_identity(settings)}


IMAGE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/webp"}
PACK_EXTENSIONS = (".tar.gz", ".tgz", ".xlsx", ".csv")
OAM_FOLLOWUP_PATTERN = re.compile(
    r"(?i)(?:把|将)?\s*(?:\d*NB\d+|第\s*\d+\s*台|#\d+|通讯地址|波特率|串口|容量|视在功率|功率因数|SN|ESN|设备数量|台数|北向|南向|算法|配置包|备份包|还原包).{0,24}(?:改|换|设|调|加|减|增|删|去|填|重出|重新生成)"
    r"|(?:增加到|减少到|扩到|换成|改成)\s*\d+\s*[台个]"
    r"|重新出包|重新生成包|修改配置包"
    r"|(?:确认|同意|允许).{0,10}(?:跳过|联调|目标底包|目标设备)"
    r"|生成联调包|导出\s*点表\s*ZIP|点表\s*ZIP|点表包"
)
OAM_DEVICE_INFO_PATTERN = re.compile(
    r"(?i)(?:型号|品牌|容量|逆变器|设备清单|通[讯信]地址)"
    r"|\d+\s*[台个]\s*(?:\d+(?:\.\d+)?\s*(?:kW|千瓦)?|阳光|阳关|华为|固德威|锦浪|古瑞瓦特|上能|逆变器)"
    r"|地址\s*(?:为|是|:|：)?\s*\d{1,3}\s*[-~～到至]\s*\d{1,3}"
    r"|\b(?:ESN|SN)\s*[:：=]?\s*[A-Z0-9_-]{4,}"
)
_OAM_TOPIC_SWITCH_RE = re.compile(
    r"新问题|换个问题|另一个问题|不说这个|你是什么模型|你是谁"
)
_OAM_POINT_ZIP_RE = re.compile(r"点表包|仅点表|点表\s*ZIP|导出\s*ZIP|点表移植", re.IGNORECASE)
_OAM_CANDIDATE_RE = re.compile(r"候选|先核对|先检查|不确定|是不是目标|确认是不是")
_OAM_EXPLICIT_ACTION_RE = re.compile(
    r"修改|改成|换成|出包|生成|确认(?:目标|跳过|生成|使用)?|按.{0,12}(?:出包|修改|生成|配)"
)


def _is_pack_filename(filename: str | None) -> bool:
    return (filename or "").strip().lower().endswith(PACK_EXTENSIONS)


def _split_input_uploads(
    uploads: list[UploadFile],
) -> tuple[list[UploadFile], list[UploadFile]]:
    image_uploads: list[UploadFile] = []
    pack_uploads: list[UploadFile] = []
    for upload in uploads:
        if upload.content_type in IMAGE_CONTENT_TYPES:
            image_uploads.append(upload)
        elif _is_pack_filename(upload.filename):
            pack_uploads.append(upload)
        else:
            raise HTTPException(
                400, "请上传 PNG、JPG 或 WebP 图片，或数采E配置/点表文件（.tar.gz/.xlsx/.csv）"
            )
    if len(image_uploads) > 6:
        raise HTTPException(400, "一次最多发送6张图片")
    if len(pack_uploads) > 8:
        raise HTTPException(400, "一次最多上传8个配置文件")
    return image_uploads, pack_uploads


def _pack_file_limit(filename: str | None, settings: Settings) -> int:
    lower = (filename or "").strip().lower()
    if lower.endswith((".tar.gz", ".tgz")):
        return settings.max_oam_upload_bytes
    return 10 * 1024 * 1024


@app.post("/input", response_model=UnifiedInputResponse)
async def unified_input(
    db: DbDep,
    settings: SettingsDep,
    response: Response,
    user: AuthenticatedUser,
    file: OptionalQuizUpload = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
    message: Annotated[str | None, Form()] = None,
    session_id: Annotated[str | None, Form()] = None,
    x_request_id: Annotated[str | None, Header()] = None,
) -> UnifiedInputResponse:
    uploads = ([file] if file else []) + (files or [])
    image_uploads, pack_uploads = _split_input_uploads(uploads)
    digest = hashlib.sha256()
    digest.update(((message or "") + "\0" + (session_id or "")).encode())
    total = 0
    total_images = 0
    for upload in image_uploads:
        data = await upload.read(settings.max_upload_bytes + 1)
        total += len(data)
        total_images += len(data)
        if len(data) > settings.max_upload_bytes or total_images > 20 * 1024 * 1024:
            raise HTTPException(413, "图片超过大小限制")
        digest.update((upload.content_type or "").encode() + b"\0")
        digest.update(hashlib.sha256(data).digest())
        await upload.seek(0)
    for upload in pack_uploads:
        limit = _pack_file_limit(upload.filename, settings)
        data = await upload.read(limit + 1)
        total += len(data)
        if len(data) > limit or total > 40 * 1024 * 1024:
            raise HTTPException(413, "配置文件超过大小限制")
        digest.update((upload.filename or "").encode() + b"\0")
        digest.update(hashlib.sha256(data).digest())
        await upload.seek(0)
    result = await reliable_input(
        db, user.id if user else "demo-user", session_id,
        x_request_id or secrets.token_hex(16), digest.hexdigest(),
        lambda: process_unified_input(db, settings, response, user, file, files,
                                     message, session_id),
        timeout=settings.input_timeout_seconds,
    )
    validated = UnifiedInputResponse.model_validate(result)
    turn = validated.chat or validated.quiz
    if turn and turn.session_id:
        await require_readable_history(db, settings.knowledge_access_enabled, user, turn.session_id)
    return validated


@app.post("/input/stream")
async def input_stream(
    db: DbDep, settings: SettingsDep, response: Response, user: AuthenticatedUser,
    file: OptionalQuizUpload = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
    message: Annotated[str | None, Form()] = None,
    session_id: Annotated[str | None, Form()] = None,
    x_request_id: Annotated[str | None, Header()] = None,
):
    return stream_response(lambda: unified_input(
        db, settings, response, user, file, files, message, session_id, x_request_id,
    ))


async def process_unified_input(
    db, settings, response, user, file=None, files=None, message=None, session_id=None,
) -> UnifiedInputResponse:
    """Normalize image/pack/text input, routing quiz, chat, or SmartLogger E pack build."""
    identity = user.id if user else "demo-user"
    if session_id and not await db.scalar(select(Conversation.id).where(
            Conversation.id == session_id, Conversation.user_id == identity)):
        raise HTTPException(404, "会话不存在")
    prompt = (message or "").strip()
    recognized = None
    image_data: list[bytes] = []
    pack_data: list[tuple[str, bytes]] = []
    uploads = ([file] if file else []) + (files or [])
    image_uploads, pack_uploads = _split_input_uploads(uploads)
    image_texts: list[str] = []

    oam_ctx = await db.get(OamSessionContext, session_id) if session_id else None
    oam_waiting_devices = bool(
        oam_ctx is not None
        and not (isinstance(oam_ctx.last_plan, dict) and oam_ctx.last_plan.get("devices"))
    )
    is_oam_followup = bool(
        oam_ctx is not None
        and not pack_uploads
        and (
            bool(image_uploads)
            or bool(OAM_FOLLOWUP_PATTERN.search(prompt))
            or (
                prompt
                and not _OAM_TOPIC_SWITCH_RE.search(prompt)
                and (
                    bool(OAM_DEVICE_INFO_PATTERN.search(prompt))
                    or (oam_waiting_devices and general_question(prompt) is None)
                )
            )
        )
    )
    prompt_skill = select_skill(prompt) if prompt else None
    is_oam_request = (
        bool(pack_uploads)
        or is_oam_followup
        or (bool(image_uploads) and prompt_skill == SKILLS["oam_pack"])
    )

    if image_uploads or pack_uploads:
        if image_uploads and (emit := stream_emitter.get()) is not None:
            emit("stage", {"stage": "ocr"})
        total_images = 0
        total_all = 0
        for upload in image_uploads:
            data = await upload.read(settings.max_upload_bytes + 1)
            total_images += len(data)
            total_all += len(data)
            if len(data) > settings.max_upload_bytes or total_images > 20 * 1024 * 1024:
                raise HTTPException(413, "单张图片超过限制或图片合计超过20MB")
            image_data.append(data)
        for upload in pack_uploads:
            limit = _pack_file_limit(upload.filename, settings)
            data = await upload.read(limit + 1)
            total_all += len(data)
            if len(data) > limit or total_all > 40 * 1024 * 1024:
                raise HTTPException(413, "配置文件超过大小限制")
            pack_data.append((Path(upload.filename or "attachment").name, data))

        classified_packs: list[tuple[str, bytes, str]] = []
        for fname, data in pack_data:
            try:
                role = classify_pack_attachment(fname, data)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            classified_packs.append((fname, data, role))

        if (
            classified_packs
            and oam_ctx is None
            and prompt_skill != SKILLS["oam_pack"]
            and all(role == "generic_table" for _, _, role in classified_packs)
        ):
            raise HTTPException(
                400,
                "上传的表格未识别为数采E设备清单或南北向点表；"
                "若需核对普通数据或生成通用点表，请在下方「工程工具」中使用对应功能。",
            )

        for index, data in enumerate(image_data, 1):
            try:
                text = (await run_file_work(
                    "ocr", settings.ocr_max_in_flight, recognize_image, data
                )).strip()
            except (ValueError, RuntimeError) as exc:
                if is_oam_request:
                    continue
                raise HTTPException(400, f"第{index}张图片：{exc}") from exc
            if not text:
                if is_oam_request:
                    continue
                raise HTTPException(400, f"第{index}张图片未识别到文字，请换清晰截图")
            if len(text) > 4000 and not is_oam_request:
                raise HTTPException(400, f"第{index}张识别文字过长，请裁剪图片")
            image_texts.append(text[:4000])
        if image_texts:
            recognized = image_texts[0] if len(image_texts) == 1 else "\n\n".join(
                f"【图片{index}】\n{text}" for index, text in enumerate(image_texts, 1))
            if not is_oam_request:
                rec_skill = select_skill(recognized)
                if rec_skill == SKILLS["oam_pack"]:
                    is_oam_request = True
    elif not prompt:
        raise HTTPException(400, "请输入问题或上传图片")
    else:
        classified_packs = []

    if is_oam_request:
        if (emit := stream_emitter.get()) is not None:
            emit("stage", {"stage": "skill", "name": "oam_pack"})
        return await _process_oam_pack_turn(
            db=db,
            settings=settings,
            response=response,
            user=user,
            identity=identity,
            session_id=session_id,
            oam_ctx=oam_ctx,
            prompt=prompt,
            image_uploads=image_uploads,
            image_data=image_data,
            image_texts=image_texts,
            recognized=recognized,
            classified_packs=classified_packs,
        )

    raw = recognized or prompt
    if not uploads and len(raw) > 4000:
        raise HTTPException(400, "识别文字过长，请裁剪图片或精简问题")
    issue_hint = any(word in prompt for word in ("客户", "现场", "告警", "报错", "排查", "故障"))
    if len(uploads) <= 1 and is_quiz(raw) and not issue_hint:
        decision = await get_rate_limiter(settings).check(identity)
        if not decision.allowed:
            raise RejectedBeforeProcessing(
                429, f"请求过于频繁，请 {decision.retry_after} 秒后重试",
                headers=decision.headers,
            )
        response.headers.update(decision.headers)
        result = await analyze_quiz(db, settings, user, recognized_text=raw)
        saved = await SupportAgent(db, settings, reader=user).save_quiz(
            raw, result, session_id, identity
        )
        await save_input_images(db, saved.user_message_id, uploads, image_data)
        result.session_id = saved.session_id
        result.message_id = saved.message_id
        return UnifiedInputResponse(kind="quiz", recognized_text=recognized, quiz=result)
    if recognized:
        try:
            prepared_texts = [prepare_screenshot_question(text, user_question=prompt)
                              for text in image_texts]
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        prepared = prepared_texts[0] if len(prepared_texts) == 1 else (
            "多图资料联合分析：请结合全部图片与用户描述回答。\n" + "\n\n".join(
                f"【图片{index}】\n{text}" for index, text in enumerate(prepared_texts, 1)))
        combined = f"{prompt}\n{prepared}" if prompt else prepared
    else:
        combined = raw
    if len(combined) > 4000:
        raise HTTPException(400, "识别文字过长，请裁剪图片或精简问题")
    result = await _answer_chat(
        ChatRequest(message=combined, session_id=session_id),
        db, settings, response, user, has_attachments=bool(uploads),
    )
    if uploads:
        await save_input_images(db, result.user_message_id, uploads, image_data)
    return UnifiedInputResponse(kind="chat", recognized_text=recognized, chat=result)


async def _authorized_kb_models(
    db: AsyncSession, settings: Settings, user: UserAccount | None
) -> list:
    all_models = list(scan_model_library(settings.knowledge_base_dir).values())
    if not all_models or not settings.knowledge_access_enabled:
        return all_models
    if user is not None and user.role == "admin":
        return all_models
    perm = readable_chunk_clause(True, user)
    allowed_names = set(
        (
            await db.scalars(
                select(SourceDocument.filename)
                .join(DocumentChunk, DocumentChunk.document_id == SourceDocument.id)
                .where(perm)
                .distinct()
            )
        ).all()
    )
    return [m for m in all_models if m.source_name in allowed_names]


async def _oam_clarification_response(
    *,
    db: AsyncSession,
    session_id: str,
    user_msg_id: str,
    recognized: str | None,
    answer: str,
    identity: str,
    mode: str,
    model_location: str = "none",
    duration_ms: float = 0.0,
) -> UnifiedInputResponse:
    bot_msg = Message(session_id=session_id, role="assistant", content=answer, citations=[])
    db.add(bot_msg)
    db.add(
        AuditLog(
            actor=identity,
            action="business_skill_activated",
            resource=session_id,
            detail={"skill": "oam_pack", "version": "1.0.0", "mode": mode},
        )
    )
    await db.commit()
    trace_event(
        "oam_skill_turn",
        skill_id="oam_pack",
        mode=mode,
        status="needs_clarification",
        model_location=model_location,
        duration_ms=round(duration_ms, 2),
        south_devices=0,
        north_points=0,
        unmapped_count=0,
    )
    return UnifiedInputResponse(
        kind="chat",
        recognized_text=recognized,
        chat=ChatResponse(
            session_id=session_id,
            message_id=bot_msg.id,
            user_message_id=user_msg_id,
            status="needs_clarification",
            answer=answer,
            answer_source="tool",
            privacy_scope="private",
            skill_id="oam_pack",
        ),
    )


async def _process_oam_pack_turn(
    *,
    db: AsyncSession,
    settings: Settings,
    response: Response,
    user: UserAccount | None,
    identity: str,
    session_id: str | None,
    oam_ctx: OamSessionContext | None,
    prompt: str,
    image_uploads: list[UploadFile],
    image_data: list[bytes],
    image_texts: list[str],
    recognized: str | None,
    classified_packs: list[tuple[str, bytes, str]],
) -> UnifiedInputResponse:
    started_at = time.monotonic()
    decision = await get_rate_limiter(settings).check(identity)
    if not decision.allowed:
        raise RejectedBeforeProcessing(
            429, f"请求过于频繁，请 {decision.retry_after} 秒后重试",
            headers=decision.headers,
        )
    response.headers.update(decision.headers)

    device_table_files: list[tuple[str, bytes]] = []
    north_files: list[tuple[str, bytes]] = []
    new_backup: tuple[str, bytes] | None = None
    new_south_models: dict[str, bytes] = {}

    for fname, data, role in classified_packs:
        if role == "oam_backup":
            new_backup = (fname, data)
        elif role == "south_model":
            new_south_models[fname] = data
        elif role == "north_table":
            north_files.append((fname, data))
        elif role == "combined_workbook":
            north_files.append((fname, data))
            device_table_files.append((fname, data))
        else:
            device_table_files.append((fname, data))

    if not session_id:
        conv = Conversation(user_id=identity)
        db.add(conv)
        await db.flush()
        session_id = conv.id
    if oam_ctx is None:
        oam_ctx = OamSessionContext(session_id=session_id, user_id=identity)
        db.add(oam_ctx)

    prev_meta = (
        dict(oam_ctx.last_plan.get("_meta") or {})
        if isinstance(oam_ctx.last_plan, dict)
        else {}
    )

    stored_models: dict[str, str] = {}
    if oam_ctx.south_models_blob:
        try:
            stored_models = json.loads(oam_ctx.south_models_blob.decode("utf-8"))
        except Exception:
            stored_models = {}
    if new_south_models and prev_meta.get("pending_unmatched_sig"):
        # Invalidate previous debug-skip signature when uploaded vendor models change
        prev_meta["pending_unmatched_sig"] = "__invalidated__"
    for fname, mbytes in new_south_models.items():
        stored_models[fname] = base64.b64encode(mbytes).decode("ascii")
    oam_ctx.south_models_blob = json.dumps(stored_models, ensure_ascii=False).encode("utf-8")

    backup_replaced = False
    backup_info: dict | None = None
    if new_backup is not None:
        backup_info = inspect_oam_backup(new_backup[1])
        old_sha = prev_meta.get("backup_sha256")
        if old_sha and backup_info["backup_sha256"] != old_sha:
            backup_replaced = True
            if prev_meta.get("pending_unmatched_sig"):
                prev_meta["pending_unmatched_sig"] = "__invalidated__"
            prev_meta["pending_unmatched_count"] = 0
            if backup_info["logger_esn"] != prev_meta.get("logger_esn"):
                prev_meta["target_confirmed"] = False
        oam_ctx.base_backup_name, oam_ctx.base_backup_data = new_backup
        prev_meta["backup_sha256"] = backup_info["backup_sha256"]
        prev_meta["logger_esn"] = backup_info["logger_esn"]

    if north_files:
        if oam_ctx.north_data is not None and prev_meta.get("pending_unmatched_sig"):
            prev_meta["pending_unmatched_sig"] = "__invalidated__"
        oam_ctx.north_name, oam_ctx.north_data = north_files[-1]
    elif oam_ctx.north_name and oam_ctx.north_data:
        north_files = [(oam_ctx.north_name, oam_ctx.north_data)]
    oam_ctx.updated_at = utcnow()

    attached_names = [f for f, _, _ in classified_packs] + [
        u.filename or "image" for u in image_uploads
    ]
    user_summary = prompt or f"上传数采E配置资料：{', '.join(attached_names)}"
    if prompt and attached_names:
        user_summary = f"{prompt}\n[附件：{', '.join(attached_names)}]"
    user_msg = Message(session_id=session_id, role="user", content=user_summary, citations=[])
    db.add(user_msg)
    await db.flush()
    for pos, (upload, data) in enumerate(zip(image_uploads, image_data, strict=True)):
        db.add(MessageImage(
            message_id=user_msg.id, position=pos, content_type=upload.content_type, data=data
        ))

    # Local model extractor is preferred; fallback to remote DeepSeek only when local is unconfigured
    # and strict approval / auto-public privacy isolation is not active.
    if settings.local_llm_enabled:
        llm_extractor = OpenAICompatibleClient(settings, local=True).extract_oam_json
        llm_extractor_location = "local"
    elif (
        settings.llm_enabled
        and not settings.auto_public_chat
        and settings.approved_remote_payloads is None
    ):
        llm_extractor = OpenAICompatibleClient(settings, local=False).extract_oam_json
        llm_extractor_location = "remote"
    else:
        llm_extractor = None
        llm_extractor_location = "none"

    previous_plan = (
        DevicePlan.from_dict(oam_ctx.last_plan)
        if isinstance(oam_ctx.last_plan, dict) and oam_ctx.last_plan.get("devices")
        else None
    )
    uploaded_models = [
        compile_south_model(fname, base64.b64decode(b64))
        for fname, b64 in stored_models.items()
    ]
    kb_models = await _authorized_kb_models(db, settings, user)

    wants_point_zip = bool(
        _OAM_POINT_ZIP_RE.search(prompt)
        and not oam_ctx.base_backup_data
        and "还原" not in prompt
    )

    # Branch 1: Point Pack ZIP (no target backup required) OR missing materials without backup
    if not oam_ctx.base_backup_data:
        if wants_point_zip:
            try:
                plan = await extract_device_plan(
                    prompt=prompt,
                    image_texts=image_texts,
                    device_table_files=device_table_files,
                    base_devices=[],
                    base_algo_exists=False,
                    previous_plan=previous_plan,
                    llm_extractor=llm_extractor,
                )
                build_res = await run_file_work(
                    "point_table",
                    settings.point_table_max_in_flight,
                    lambda: build_point_pack_zip(
                        plan=plan,
                        uploaded_models=uploaded_models,
                        kb_models=kb_models,
                        north_files=north_files,
                        prompt=prompt,
                    ),
                )
            except ValueError as exc:
                oam_ctx.last_plan = {**(oam_ctx.last_plan or {}), "_meta": prev_meta}
                return await _oam_clarification_response(
                    db=db,
                    session_id=session_id,
                    user_msg_id=user_msg.id,
                    recognized=recognized,
                    answer=f"数采E点表包 ZIP 暂缺必要条件：{exc}",
                    identity=identity,
                    mode="point_pack_zip",
                    duration_ms=(time.monotonic() - started_at) * 1000,
                )
            oam_ctx.last_plan = {**build_res.plan.to_dict(), "_meta": prev_meta}
            return await _save_and_return_oam_artifact(
                db=db,
                session_id=session_id,
                user_msg_id=user_msg.id,
                recognized=recognized,
                identity=identity,
                build_res=build_res,
                model_location=plan.llm_model_location,
                duration_ms=(time.monotonic() - started_at) * 1000,
            )

        # No base backup & didn't request Point Pack ZIP: inspect/extract partial materials & ask
        extracted_desc = ""
        model_loc = "none"
        if image_texts or device_table_files or prompt:
            try:
                partial_plan = await extract_device_plan(
                    prompt=prompt,
                    image_texts=image_texts,
                    device_table_files=device_table_files,
                    base_devices=[],
                    base_algo_exists=False,
                    previous_plan=previous_plan,
                    llm_extractor=llm_extractor,
                )
                model_loc = partial_plan.llm_model_location
                oam_ctx.last_plan = {**partial_plan.to_dict(), "_meta": prev_meta}
                extracted_desc = f"；已识别南向设备 {len(partial_plan.devices)} 台"
            except ValueError as exc:
                oam_ctx.last_plan = {**(oam_ctx.last_plan or {}), "_meta": prev_meta}
                err_msg = str(exc)
                is_validation_conflict = "未能识别到南向设备列表" not in err_msg
                if is_validation_conflict or (image_texts and not stored_models and not north_files):
                    reply_err = (
                        f"设备参数核对未通过：{err_msg}"
                        if is_validation_conflict
                        else (
                            f"已接收图片但未能完整解析设备表（{err_msg}）。"
                            "请补充清晰的设备清单/型号表 `.xlsx`，"
                            "以及目标设备的 `OAM_backup_*.tar.gz` 底包（或回复「导出点表 ZIP」）。"
                        )
                    )
                    return await _oam_clarification_response(
                        db=db,
                        session_id=session_id,
                        user_msg_id=user_msg.id,
                        recognized=recognized,
                        answer=reply_err,
                        identity=identity,
                        mode="consultation",
                        model_location=model_loc,
                        duration_ms=(time.monotonic() - started_at) * 1000,
                    )
        cached_parts = []
        if stored_models:
            cached_parts.append(f"南向点表：{', '.join(stored_models.keys())}")
        if oam_ctx.north_name:
            cached_parts.append(f"北向点表：{oam_ctx.north_name}")
        cached_desc = ("；".join(cached_parts) if cached_parts else "已暂存资料") + extracted_desc
        reply = (
            f"已接收并暂存（{cached_desc}）。请继续在对话框发送目标数采 E 导出的基础备份包 "
            "`OAM_backup_*.tar.gz`（含证书和通道配置）并确认目标设备；"
            "如果只需要不含底包的点位移植包，可直接回复 **「导出点表 ZIP」**。"
        )
        return await _oam_clarification_response(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            answer=reply,
            identity=identity,
            mode="consultation",
            model_location=model_loc,
            duration_ms=(time.monotonic() - started_at) * 1000,
        )

    # Branch 2: Base backup exists -> enforce target confirmation & ESN match gate
    if backup_info is None:
        backup_info = inspect_oam_backup(oam_ctx.base_backup_data)

    m_wanted_esn = re.search(
        r"(?:目标\s*(?:ESN|SN)|数采(?:器)?\s*(?:ESN|SN))\s*[:：]?\s*([A-Z0-9_-]{6,32})"
        r"|\b(CLD[A-Z0-9]{6,24})\b",
        prompt,
        re.IGNORECASE,
    )
    if m_wanted_esn:
        wanted_esn = (m_wanted_esn.group(1) or m_wanted_esn.group(2) or "").strip()
        if wanted_esn and wanted_esn.upper() != backup_info["logger_esn"].upper():
            oam_ctx.last_plan = {**(oam_ctx.last_plan or {}), "_meta": prev_meta}
            return await _oam_clarification_response(
                db=db,
                session_id=session_id,
                user_msg_id=user_msg.id,
                recognized=recognized,
                answer=(
                    f"目标数采器标识不匹配，已阻断生成正式包：\n"
                    f"- 你指定的目标 ESN：`{wanted_esn}`\n"
                    f"- 当前底包内 ESN：`{backup_info['logger_esn']}`\n\n"
                    "请上传属于目标设备的 `OAM_backup_*.tar.gz` 后再试。"
                ),
                identity=identity,
                mode="oam_formal",
                duration_ms=(time.monotonic() - started_at) * 1000,
            )

    explicit_confirm = bool(
        _OAM_EXPLICIT_ACTION_RE.search(prompt) or OAM_FOLLOWUP_PATTERN.search(prompt)
    )
    candidate_question = bool(_OAM_CANDIDATE_RE.search(prompt))
    if new_backup is not None:
        target_confirmed = (
            not candidate_question
            and bool(prompt.strip())
            and (
                explicit_confirm
                or not backup_replaced
                or "目标" in prompt
            )
        )
    elif prev_meta.get("target_confirmed") is False:
        target_confirmed = not candidate_question and explicit_confirm
    else:
        target_confirmed = not candidate_question
    prev_meta["target_confirmed"] = target_confirmed

    if not target_confirmed:
        oam_ctx.last_plan = {**(oam_ctx.last_plan or {}), "_meta": prev_meta}
        ch_desc = "、".join(backup_info["north_channels"]) or "无"
        busi_label = backup_info["busi_name"] or "未命名"
        reply = (
            "已解析候选备份包，请先确认目标设备归属后再生成正式还原包：\n"
            f"- **数采器 ESN**：`{backup_info['logger_esn']}`（名称：{busi_label}）\n"
            f"- **原南向设备**：{backup_info['south_count']} 台，**北向通道**：{ch_desc}\n\n"
            "确认该备份包属于目标设备后，请回复 **「确认目标底包，按此生成」**"
            "（可同时说明设备或点表修改要求）。"
        )
        return await _oam_clarification_response(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            answer=reply,
            identity=identity,
            mode="oam_formal",
            duration_ms=(time.monotonic() - started_at) * 1000,
        )

    # Extract base devices & algo status from stored backup
    with tarfile.open(fileobj=io.BytesIO(oam_ctx.base_backup_data), mode="r:gz") as base_tar:
        idx = index_oam_tar(base_tar)
        south_raw = base_tar.extractfile(idx["backup/device/south_device.xml"]).read()
        base_devices = ET.fromstring(south_raw).findall("Tag")
        base_algo_exists = "backup/algo_yaml/XN.yaml" in idx

    allow_debug_skip = bool(
        re.search(r"(?:确认|同意|允许).{0,10}(?:跳过|联调)|生成联调包|按联调包导出", prompt)
    )
    delivery_mode = "oam_debug" if allow_debug_skip else "oam_formal"
    if backup_replaced and allow_debug_skip:
        # Replacing the base backup invalidates any prior debug-skip acceptance.
        expected_sig = "__invalidated_by_backup_change__"
    else:
        expected_sig = prev_meta.get("pending_unmatched_sig")

    try:
        plan = await extract_device_plan(
            prompt=prompt,
            image_texts=image_texts,
            device_table_files=device_table_files,
            base_devices=base_devices,
            base_algo_exists=base_algo_exists,
            previous_plan=previous_plan,
            llm_extractor=llm_extractor,
        )
        build_res = await run_file_work(
            "point_table",
            settings.point_table_max_in_flight,
            lambda: build_oam_package(
                base_backup_name=oam_ctx.base_backup_name or "OAM_backup.tar.gz",
                base_backup_bytes=oam_ctx.base_backup_data,
                plan=plan,
                uploaded_models=uploaded_models,
                kb_models=kb_models,
                north_files=north_files,
                prompt=prompt,
                delivery_mode=delivery_mode,
                allow_debug_skip=allow_debug_skip,
                expected_unmatched_sig=expected_sig,
            ),
        )
    except ValueError as exc:
        oam_ctx.last_plan = {**(oam_ctx.last_plan or {}), "_meta": prev_meta}
        return await _oam_clarification_response(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            answer=f"数采E配置包校验/解析受阻：{exc}",
            identity=identity,
            mode=delivery_mode,
            duration_ms=(time.monotonic() - started_at) * 1000,
        )

    if build_res.blocked:
        prev_meta["pending_unmatched_sig"] = build_res.unmatched_signature
        prev_meta["pending_unmatched_count"] = len(build_res.unmatched_details)
        oam_ctx.last_plan = {**build_res.plan.to_dict(), "_meta": prev_meta}
        return await _oam_clarification_response(
            db=db,
            session_id=session_id,
            user_msg_id=user_msg.id,
            recognized=recognized,
            answer=build_res.reply_markdown,
            identity=identity,
            mode=delivery_mode,
            model_location=plan.llm_model_location,
            duration_ms=(time.monotonic() - started_at) * 1000,
        )

    prev_meta["pending_unmatched_sig"] = None
    prev_meta["pending_unmatched_count"] = 0
    oam_ctx.last_plan = {**build_res.plan.to_dict(), "_meta": prev_meta}
    return await _save_and_return_oam_artifact(
        db=db,
        session_id=session_id,
        user_msg_id=user_msg.id,
        recognized=recognized,
        identity=identity,
        build_res=build_res,
        model_location=plan.llm_model_location,
        duration_ms=(time.monotonic() - started_at) * 1000,
    )


async def _save_and_return_oam_artifact(
    *,
    db: AsyncSession,
    session_id: str,
    user_msg_id: str,
    recognized: str | None,
    identity: str,
    build_res,
    model_location: str,
    duration_ms: float,
) -> UnifiedInputResponse:
    bot_msg = Message(
        session_id=session_id,
        role="assistant",
        content=build_res.reply_markdown,
        citations=[],
    )
    db.add(bot_msg)
    await db.flush()
    artifact = OamPackageArtifact(
        session_id=session_id,
        message_id=bot_msg.id,
        user_id=identity,
        filename=build_res.filename,
        size_bytes=len(build_res.tar_bytes),
        summary=build_res.summary,
        data=build_res.tar_bytes,
    )
    db.add(artifact)
    db.add(
        AuditLog(
            actor=identity,
            action="business_skill_activated",
            resource=session_id,
            detail={"skill": "oam_pack", "version": "1.0.0", "mode": build_res.delivery_type},
        )
    )
    await db.commit()
    north_points = sum((build_res.summary.get("north_counts") or {}).values())
    trace_event(
        "oam_skill_turn",
        skill_id="oam_pack",
        mode=build_res.delivery_type,
        status="completed",
        model_location=model_location,
        duration_ms=round(duration_ms, 2),
        south_devices=build_res.summary.get("south_devices", 0),
        north_points=north_points,
        unmapped_count=build_res.summary.get("unmapped_count", 0),
    )
    pkg_view = GeneratedPackageView(
        id=artifact.id,
        filename=artifact.filename,
        size_bytes=artifact.size_bytes,
        download_url=f"/oam-packages/{artifact.id}",
        package_type=build_res.delivery_type,
        label=str(build_res.summary.get("label") or ""),
    )
    return UnifiedInputResponse(
        kind="chat",
        recognized_text=recognized,
        chat=ChatResponse(
            session_id=session_id,
            message_id=bot_msg.id,
            user_message_id=user_msg_id,
            status="completed",
            answer=build_res.reply_markdown,
            answer_source="tool",
            privacy_scope="private",
            skill_id="oam_pack",
            package=pkg_view,
        ),
    )


async def save_input_images(db: AsyncSession, message_id: str | None,
                            uploads: list[UploadFile], image_data: list[bytes]) -> None:
    if not message_id or not uploads:
        return
    for position, (upload, data) in enumerate(zip(uploads, image_data, strict=True)):
        db.add(MessageImage(message_id=message_id, position=position,
                            content_type=upload.content_type, data=data))
    await db.commit()


LimitQuery = Annotated[int, Query(ge=1, le=100)]
OffsetQuery = Annotated[int, Query(ge=0)]
DatasetPathQuery = Annotated[str, Query(description="评测数据集 JSONL 文件路径")]


@app.post("/sessions", response_model=SessionSummary, status_code=201)
async def create_session(db: DbDep, user: AuthenticatedUser,
                         x_user_id: UserHeader = "demo-user") -> SessionSummary:
    conversation = Conversation(user_id=user.id if user else x_user_id)
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return SessionSummary(id=conversation.id, user_id=conversation.user_id,
                          created_at=conversation.created_at, title="新对话")


@app.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    db: DbDep,
    user: AuthenticatedUser,
    x_user_id: UserHeader = "demo-user",
    limit: LimitQuery = 10,
    offset: OffsetQuery = 0,
) -> SessionListResponse:
    owner_filter = [] if user and user.role == "admin" else [
        Conversation.user_id == (user.id if user else x_user_id)
    ]
    total = await db.scalar(
        select(func.count()).select_from(Conversation).where(*owner_filter)
    )

    title = select(Message.content).where(
        Message.session_id == Conversation.id, Message.role == "user"
    ).order_by(Message.created_at, Message.id).limit(1).correlate(Conversation).scalar_subquery()
    conversations = (
        await db.execute(
            select(Conversation, title)
            .where(*owner_filter)
            .order_by(
                Conversation.created_at.desc(),
                Conversation.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()

    return SessionListResponse(
        items=[SessionSummary(id=conversation.id, user_id=conversation.user_id,
                              created_at=conversation.created_at,
                              title=(text or "新对话").replace("\n", " ")[:72])
               for conversation, text in conversations],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@app.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    db: DbDep,
    user: AuthenticatedUser,
    settings: SettingsDep,
    x_user_id: UserHeader = "demo-user",
) -> SessionResponse:
    conversation = await db.scalar(
        select(Conversation).where(
            Conversation.id == session_id,
            *([] if user and user.role == "admin" else [
                Conversation.user_id == (user.id if user else x_user_id)
            ]),
        )
    )
    if not conversation:
        raise HTTPException(404, "会话不存在")
    await require_readable_history(db, settings.knowledge_access_enabled, user, session_id)
    messages = (
        await db.scalars(
            select(Message)
            .where(Message.session_id == session_id)
            .order_by(Message.created_at, Message.id)
        )
    ).all()
    images: dict[str, list[MessageImageView]] = {}
    packages: dict[str, list[GeneratedPackageView]] = {}
    action_meta: dict[str, dict] = {}
    if messages:
        msg_ids = [message.id for message in messages]
        rows = (await db.execute(select(MessageImage.id, MessageImage.message_id,
                                       MessageImage.content_type).where(
            MessageImage.message_id.in_(msg_ids)
        ).order_by(MessageImage.position))).all()
        for image_id, message_id, content_type in rows:
            images.setdefault(message_id, []).append(
                MessageImageView(id=image_id, content_type=content_type))
        pkg_rows = (await db.execute(select(
            OamPackageArtifact.id,
            OamPackageArtifact.message_id,
            OamPackageArtifact.filename,
            OamPackageArtifact.size_bytes,
            OamPackageArtifact.summary,
        ).where(OamPackageArtifact.message_id.in_(msg_ids))
        .order_by(OamPackageArtifact.created_at))).all()
        for pkg_id, message_id, fname, sz, pkg_summary in pkg_rows:
            meta_summary = pkg_summary or {}
            pkg_type = str(meta_summary.get("delivery_type") or (
                "point_pack_zip" if fname.lower().endswith(".zip") else "oam_formal"
            ))
            packages.setdefault(message_id, []).append(
                GeneratedPackageView(
                    id=pkg_id,
                    filename=fname,
                    size_bytes=sz,
                    download_url=f"/oam-packages/{pkg_id}",
                    package_type=pkg_type,
                    label=str(meta_summary.get("label") or ""),
                )
            )
        action_logs = (
            await db.scalars(
                select(AuditLog)
                .where(
                    AuditLog.resource == session_id,
                    AuditLog.action == "business_skill_activated",
                )
                .order_by(AuditLog.created_at)
            )
        ).all()
        for log in action_logs:
            detail = log.detail or {}
            mid = detail.get("message_id")
            if mid and detail.get("next_action"):
                raw_params = detail.get("action_params")
                action_meta[str(mid)] = {
                    "next_action": detail.get("next_action"),
                    "action_params": (
                        ActionParams.model_validate(raw_params)
                        if isinstance(raw_params, dict)
                        else None
                    ),
                }
    oam_ctx = await db.get(OamSessionContext, session_id)
    attachments: list[str] = []
    if oam_ctx is not None:
        seen_names: set[str] = set()
        for candidate in (oam_ctx.base_backup_name, oam_ctx.north_name):
            if candidate and candidate not in seen_names:
                seen_names.add(candidate)
                attachments.append(candidate)
        if oam_ctx.south_models_blob:
            try:
                stored_models = json.loads(oam_ctx.south_models_blob.decode("utf-8"))
                if isinstance(stored_models, dict):
                    for fname in stored_models:
                        if fname and fname not in seen_names:
                            seen_names.add(fname)
                            attachments.append(fname)
            except Exception:
                pass
    return SessionResponse(
        id=conversation.id,
        user_id=conversation.user_id,
        created_at=conversation.created_at,
        messages=[MessageView.model_validate(message).model_copy(
            update={
                "images": images.get(message.id, []),
                "packages": packages.get(message.id, []),
                **action_meta.get(message.id, {}),
            }) for message in messages],
        attachments=attachments,
    )


@app.post("/sessions/{session_id}/messages/{message_id}/rewind")
async def rewind_session_message(
    session_id: str,
    message_id: str,
    db: DbDep,
    user: AuthenticatedUser,
    x_user_id: UserHeader = "demo-user",
) -> dict:
    conversation = await db.scalar(
        select(Conversation).where(
            Conversation.id == session_id,
            *([] if user and user.role == "admin" else [
                Conversation.user_id == (user.id if user else x_user_id)
            ]),
        )
    )
    if not conversation:
        raise HTTPException(404, "会话不存在")
    target = await db.scalar(
        select(Message).where(Message.id == message_id, Message.session_id == session_id)
    )
    if not target:
        raise HTTPException(404, "消息不存在")
    if target.role != "user":
        raise HTTPException(400, "只能从用户消息轮次开始重新编辑或重跑")
    session_msgs = (
        await db.execute(
            select(Message.id, Message.created_at).where(Message.session_id == session_id)
        )
    ).all()
    to_delete_ids = [
        mid for mid, created_at in session_msgs if (created_at, mid) >= (target.created_at, target.id)
    ]
    if to_delete_ids:
        await db.execute(delete(MessageImage).where(MessageImage.message_id.in_(to_delete_ids)))
        await db.execute(delete(Feedback).where(Feedback.message_id.in_(to_delete_ids)))
        await db.execute(
            delete(OamPackageArtifact).where(OamPackageArtifact.message_id.in_(to_delete_ids))
        )
        await db.execute(delete(Message).where(Message.id.in_(to_delete_ids)))
    await db.commit()
    return {"session_id": session_id, "deleted_count": len(to_delete_ids)}


@app.get("/sessions/{session_id}/attachments")
async def download_session_attachment(
    session_id: str,
    filename: Annotated[str, Query(min_length=1, max_length=255)],
    db: DbDep,
    user: AuthenticatedUser,
    x_user_id: UserHeader = "demo-user",
) -> Response:
    conversation = await db.scalar(
        select(Conversation).where(
            Conversation.id == session_id,
            *([] if user and user.role == "admin" else [
                Conversation.user_id == (user.id if user else x_user_id)
            ]),
        )
    )
    if not conversation:
        raise HTTPException(404, "会话不存在")
    oam_ctx = await db.get(OamSessionContext, session_id)
    if oam_ctx is None:
        raise HTTPException(404, "附件不存在")
    content: bytes | None = None
    if oam_ctx.base_backup_name == filename and oam_ctx.base_backup_data is not None:
        content = oam_ctx.base_backup_data
    elif oam_ctx.north_name == filename and oam_ctx.north_data is not None:
        content = oam_ctx.north_data
    elif oam_ctx.south_models_blob:
        try:
            stored_models = json.loads(oam_ctx.south_models_blob.decode("utf-8"))
            if isinstance(stored_models, dict) and filename in stored_models:
                content = base64.b64decode(stored_models[filename])
        except Exception:
            content = None
    if content is None:
        raise HTTPException(404, "附件不存在")
    lower = filename.lower()
    if lower.endswith(".xlsx"):
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        fallback_name = "attachment.xlsx"
    elif lower.endswith(".csv"):
        media_type = "text/csv; charset=utf-8"
        fallback_name = "attachment.csv"
    elif lower.endswith((".tar.gz", ".tgz")):
        media_type = "application/gzip"
        fallback_name = "attachment.tar.gz"
    else:
        media_type = "application/octet-stream"
        fallback_name = "attachment.bin"
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''"
                + quote(filename)
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/oam-packages/{package_id}")
async def download_oam_package(
    package_id: str,
    db: DbDep,
    user: AuthenticatedUser,
    x_user_id: UserHeader = "demo-user",
) -> Response:
    filters = [] if user and user.role == "admin" else [
        Conversation.user_id == (user.id if user else x_user_id)
    ]
    artifact = await db.scalar(
        select(OamPackageArtifact)
        .join(Conversation, OamPackageArtifact.session_id == Conversation.id)
        .where(OamPackageArtifact.id == package_id, *filters)
    )
    if not artifact:
        raise HTTPException(404, "配置包不存在")
    is_zip = artifact.filename.lower().endswith(".zip")
    media_type = "application/zip" if is_zip else "application/gzip"
    fallback_name = "SmartLoggerE_point_pack.zip" if is_zip else "OAM_backup.tar.gz"
    return Response(
        artifact.data,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''"
                + quote(artifact.filename)
            ),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/message-images/{image_id}")
async def get_message_image(image_id: str, db: DbDep, user: AuthenticatedUser,
                            x_user_id: UserHeader = "demo-user") -> Response:
    filters = [] if user and user.role == "admin" else [
        Conversation.user_id == (user.id if user else x_user_id)]
    image = await db.scalar(select(MessageImage).join(
        Message, MessageImage.message_id == Message.id).join(
        Conversation, Message.session_id == Conversation.id).where(
        MessageImage.id == image_id, *filters))
    if not image:
        raise HTTPException(404, "图片不存在")
    return Response(image.data, media_type=image.content_type, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@app.post("/feedback", status_code=status.HTTP_201_CREATED)
async def create_feedback(
    request: FeedbackRequest, db: DbDep, user: AuthenticatedUser,
) -> dict:
    message = await db.get(Message, request.message_id)
    if not message:
        raise HTTPException(404, "消息不存在")
    if user and user.role != "admin":
        conversation = await db.get(Conversation, message.session_id)
        if not conversation or conversation.user_id != user.id:
            raise HTTPException(404, "消息不存在")
    feedback = Feedback(**request.model_dump())
    db.add(feedback)
    await db.commit()
    await db.refresh(feedback)
    return {"id": feedback.id}


@app.post("/tickets", include_in_schema=False)
async def retired_ticket(request: TicketCreateRequest, user: AuthenticatedUser) -> None:
    raise HTTPException(410, "工单功能已取消，请使用现有企业App处理工单")


@app.post("/evaluations/run", response_model=EvaluationResponse)
async def evaluation(
    db: DbDep, settings: SettingsDep, dataset_path: DatasetPathQuery, _admin: AdminUser,
) -> EvaluationResponse:
    # 评测集不进仓库：它是随知识库变化的，由调用方指定路径，避免接口写死一份语料。
    try:
        run = await run_evaluation(db, Path(dataset_path), settings=settings, reader=_admin)
    except FileNotFoundError as exc:
        raise HTTPException(400, str(exc)) from exc
    return EvaluationResponse(
        run_id=run.id,
        model=describe_model(settings, None),
        total=run.total,
        passed=run.passed,
        score=run.score,
        layers=summarize_layers(run.details),
        details=run.details,
    )


# 下面两个路由必须放在所有 API 之后注册：静态挂载一旦落在 / 上会遮蔽后面的接口。
# 页面本身不含任何业务逻辑，只是把上面的接口串成一个可点击的界面，方便本地演示。
if STATIC_DIR is not None:
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def client() -> FileResponse:
        """返回简易客户端页面。"""
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})
