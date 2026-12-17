import os
import stat
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .tuning import BASE_CONFIG, TuningParameters, read_tuning, resolve_tuning_path, tuning_snapshot

# 各向量后端的默认维度。放在配置层是为了让「维度」只有一处定义：
# models.py 建表、semantic.py 加载模型都读这里，不会各写一个数。
EMBEDDING_DIMENSIONS = {"hash": 384, "onnx": 512}
PayloadDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Settings(BaseSettings, TuningParameters):
    """集中读取应用配置；同名环境变量会覆盖这里的默认值。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", allow_inf_nan=False)
    agent_config_file: str | None = None
    agent_experiment_file: str | None = None

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        selectors = {**dotenv_settings(), **env_settings(), **init_settings()}

        def base():
            values = read_tuning(BASE_CONFIG)
            chosen = selectors.get("agent_config_file")
            path = resolve_tuning_path(chosen) if chosen else Path.cwd() / "config/agent.toml"
            if chosen or path.exists():
                if path.resolve() != BASE_CONFIG.resolve():
                    values.update(read_tuning(path))
            return values

        def experiment():
            value = selectors.get("agent_experiment_file")
            return read_tuning(resolve_tuning_path(value)) if value else {}

        # Explicit constructor/CLI and process environment win. Experiments
        # override legacy .env algorithm values; .env remains compatible.
        return init_settings, file_secret_settings, env_settings, experiment, dotenv_settings, base

    def tuning_snapshot(self) -> dict:
        return tuning_snapshot(self)

    app_env: str = "development"
    auto_create_schema: bool | None = None
    backup_dir: str = ".backups"
    knowledge_base_dir: str = "knowledge_base"
    log_dir: str = ".logs"
    auth_enabled: bool = True
    knowledge_access_enabled: bool = False
    registration_invite_code: SecretStr | None = None
    database_url: str = "sqlite+aiosqlite:///./support_agent.db"
    # 检索缓存与限流共用的存储。留空则用进程内实现：本地开发和 CI 走这条，
    # 功能完整，只是多进程下缓存命中率下降、限流额度按进程数放大。
    redis_url: str | None = None
    # 检索结果的缓存有效期。设短一点，语料更新后最多滞后这么久
    # （另有语料代次做主动失效，这个 TTL 是兜底）。
    cache_ttl_seconds: int = 300
    # 存储不可用后的冷却秒数。冷却期内不再尝试连接，直接走进程内实现，
    # 避免每个请求都吃一遍连接超时。
    cache_failure_cooldown_seconds: int = 30
    # 单个用户在每个窗口内允许的 /chat 次数，0 表示不限流。
    rate_limit_requests: int = 30
    rate_limit_window_seconds: int = 60
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    # 公司资料默认只在本机处理；配置了密钥也不会自动启用外部模型。
    allow_remote_llm: bool = False
    auto_public_chat: bool = False
    # None preserves legacy deployments. An explicit list controls complete outgoing payloads.
    approved_remote_payloads: tuple[PayloadDigest, ...] | None = None
    # 双资料库分流需显式开启；远程模型能否处理内部资料由当前业务规则决定。
    privacy_routing_enabled: bool = False
    llm_enable_thinking: bool = False
    remote_agent_loop_enabled: bool = False
    local_llm_base_url: str | None = None
    otel_exporter_otlp_endpoint: str | None = None
    otel_service_name: str = "smartpv-support-agent"
    local_llm_model: str | None = None
    local_llm_api_key: str = "local"
    public_search_api_key: str | None = None
    # 向量后端：hash 是零依赖兜底，onnx 是本地语义模型（需要模型目录）。
    embedding_backend: str = "hash"
    embedding_model_path: str | None = None
    # 留空则按后端取 EMBEDDING_DIMENSIONS 里的默认值。
    embedding_dimension: int | None = None
    confirmation_secret: str = "development-only-secret"
    max_upload_bytes: int = 5 * 1024 * 1024
    max_oam_upload_bytes: int = 25 * 1024 * 1024
    ocr_max_in_flight: int = Field(default=1, ge=1, le=32)
    ocr_cpu_threads: int = Field(default=1, ge=1, le=16)
    point_table_max_in_flight: int = Field(default=2, ge=1, le=32)
    model_max_in_flight: int = Field(default=4, ge=1, le=256)
    model_input_max_bytes: int = Field(default=32768, ge=128, le=262144)
    model_turn_token_budget: int = Field(default=65536, ge=32, le=1048576)
    model_breaker_failures: int = Field(default=5, ge=1, le=100)
    model_breaker_seconds: int = Field(default=30, ge=1, le=600)
    retrieval_corpus_id: str | None = None
    reranker_model_path: Path | None = None
    input_timeout_seconds: float = Field(default=120, gt=0, le=600)
    automatic_backup_enabled: bool = True
    automatic_backup_interval_hours: float = Field(default=24, ge=1, le=8760)
    automatic_backup_keep: int = Field(default=7, ge=1, le=365)

    @property
    def llm_enabled(self) -> bool:
        """显式允许外发且远程模型配置齐全时才启用模型调用。"""
        return bool(
            not self.auto_public_chat and self.allow_remote_llm and self.llm_base_url
            and self.llm_api_key and self.llm_model
            and self.approved_remote_payloads != ()
        )

    @property
    def local_llm_enabled(self) -> bool:
        from urllib.parse import urlsplit

        url = urlsplit(self.local_llm_base_url or "")
        return bool(
            self.local_llm_model
            and url.scheme == "http"
            and url.hostname in {"127.0.0.1", "localhost", "::1"}
        )

    @property
    def public_chat_enabled(self) -> bool:
        return bool(
            self.auto_public_chat and self.auth_enabled and self.privacy_routing_enabled
            and self.local_llm_enabled and self.approved_remote_payloads == ()
            and (self.llm_base_url or "").rstrip("/") == "https://api.deepseek.com"
            and self.llm_api_key and self.llm_model
        )

    @property
    def vector_dimension(self) -> int:
        """当前向量后端使用的维度。

        换后端会让新旧向量不可比，所以这个值同时决定了 ``document_chunks.embedding``
        的列宽——改配置后必须重建表并重新导入语料。
        """
        if self.embedding_dimension:
            return self.embedding_dimension
        return EMBEDDING_DIMENSIONS.get((self.embedding_backend or "hash").lower(), 384)


def validate_runtime_settings(settings: Settings) -> None:
    if settings.knowledge_access_enabled and not settings.auth_enabled:
        raise ValueError("启用资料授权时必须开启身份验证")
    if settings.app_env == "production":
        if not settings.auth_enabled:
            raise ValueError("正式环境必须开启身份验证")
        if len(settings.confirmation_secret) < 32 or settings.confirmation_secret in {
                "development-only-secret", "local-compose-secret"}:
            raise ValueError("正式环境须设置至少 32 个字符的独立 CONFIRMATION_SECRET")
        from sqlalchemy.engine import make_url

        url = make_url(settings.database_url)
        if url.get_backend_name() == "postgresql" and len(url.password or "") < 16:
            raise ValueError("正式 PostgreSQL 须配置至少 16 个字符的独立数据库密码")


@lru_cache
def get_settings() -> Settings:
    root = os.getenv("SMARTPV_SECRETS_DIR") or None
    profile = os.getenv("SMARTPV_CREDENTIAL_PROFILE")
    settings = Settings(llm_api_key=None)
    if not profile:
        if settings.app_env != "production":
            return Settings(_secrets_dir=root)
        profile = "production"
    if profile not in {"development", "pilot", "production"}:
        raise ValueError("凭据环境只能是 development、pilot 或 production")
    if settings.app_env == "production" and profile != "production":
        raise ValueError("正式环境只能读取 production 凭据")
    if not root:
        return settings
    directory = Path(root) / profile
    key_file = directory / "llm_api_key"
    if not key_file.exists():
        return settings
    if directory.is_symlink() or key_file.is_symlink() or not key_file.is_file():
        raise ValueError("模型凭据须使用隔离目录中的常规文件")
    if os.name == "posix" and (
        stat.S_IMODE(key_file.stat().st_mode) & 0o137
        or stat.S_IMODE(directory.stat().st_mode) & 0o027
    ):
        raise ValueError("模型凭据权限过宽，应限制给所属服务账号或专用用户组")
    return Settings(llm_api_key=key_file.read_text(encoding="utf-8").strip() or None)
