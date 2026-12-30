"""Use SQLAlchemy's bundled Python implementation in desktop processes.

The Windows loader can stall while loading optional Cython extensions. The
library ships equivalent Python modules; the offline package already uses them.
This finder makes source launches behave the same way without editing dependencies.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MANAGED_PG_ENV_KEYS = frozenset(
    {
        "DATABASE_URL",
        "AUTO_CREATE_SCHEMA",
        "EMBEDDING_BACKEND",
        "EMBEDDING_DIMENSION",
        "SUPPORT_AGENT_ALLOW_LEGACY_SQLITE",
    }
)
MANAGED_KB_ENV_KEY = "SUPPORT_AGENT_MANAGED_KB_DIR"

_DSN_CRED_RE = re.compile(r"(postgresql(?:\+[a-z0-9_]+)?://)[^@\s/]+@", re.IGNORECASE)


def redact_desktop_text(text: str) -> str:
    """Strip credentials from PostgreSQL DSNs before writing diagnostic logs."""
    if not text:
        return text
    return _DSN_CRED_RE.sub(r"\1***:***@", text)


class SQLAlchemyPythonFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith("sqlalchemy.") or not fullname.endswith("_cy") or not path:
            return None
        filename = fullname.rsplit(".", 1)[-1] + ".py"
        for directory in path:
            source = Path(directory) / filename
            if source.is_file():
                return importlib.util.spec_from_file_location(fullname, source)
        return None


def prefer_python_sqlalchemy():
    if not any(isinstance(finder, SQLAlchemyPythonFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, SQLAlchemyPythonFinder())


def filter_unmanaged_dotenv_values(values: dict[str, Any]) -> dict[str, Any]:
    """Drop DB/schema/vector keys from .env while preserving model, KB, and privacy settings.

    When SUPPORT_AGENT_MANAGED_KB_DIR is set (switched desktop runtime), KNOWLEDGE_BASE_DIR
    is also locked to the verified managed KB copy so service & backup use the same folder.
    """
    blocked = set(MANAGED_PG_ENV_KEYS)
    if (os.environ.get(MANAGED_KB_ENV_KEY) or "").strip():
        blocked.add("KNOWLEDGE_BASE_DIR")
    return {
        key: val
        for key, val in values.items()
        if str(key).upper() not in blocked
    }


def install_desktop_pg_env_isolation(settings_cls: type[Any], data_root: Path) -> None:
    """Allow non-DB settings from DATA_ROOT/.env while blocking managed PG key overrides."""
    from pydantic_settings import DotEnvSettingsSource

    dotenv_path = Path(data_root).resolve() / ".env"
    original_customise = getattr(settings_cls, "_orig_settings_customise_sources", None)
    if original_customise is None:
        original_customise = settings_cls.settings_customise_sources
        settings_cls._orig_settings_customise_sources = original_customise

    # Prevent pydantic-settings from reading .env directly for managed keys.
    settings_cls.model_config["env_file"] = None

    class _FilteredDotEnvSettingsSource(DotEnvSettingsSource):
        def _load_env_vars(self) -> dict[str, Any]:
            loaded = super()._load_env_vars()
            return filter_unmanaged_dotenv_values(loaded)

    @classmethod  # type: ignore[misc]
    def _isolated_sources(
        cls: type[Any],
        s_cls: type[Any],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        filtered_dotenv_source = _FilteredDotEnvSettingsSource(
            s_cls,
            env_file=dotenv_path if dotenv_path.is_file() else None,
        )
        raw_fn = getattr(original_customise, "__func__", original_customise)
        return raw_fn(
            cls,
            s_cls,
            init_settings,
            env_settings,
            filtered_dotenv_source,
            file_secret_settings,
        )

    settings_cls.settings_customise_sources = _isolated_sources

    # Enforce managed overrides strictly from launcher-injected process env.
    os.environ.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
    os.environ["AUTO_CREATE_SCHEMA"] = "false"


def resolve_desktop_data_root(
    repo_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the desktop data root identically to start_desktop.py and desktop_server.py."""
    base = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    source_env = os.environ if env is None else env
    raw = str(source_env.get("SUPPORT_AGENT_DATA_DIR") or "").strip()
    return Path(raw).expanduser().resolve() if raw else base


def resolve_raw_desktop_data_root(
    repo_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve desktop data root without following symlinks or Windows junctions."""
    source_env = os.environ if env is None else env
    raw = str(source_env.get("SUPPORT_AGENT_DATA_DIR") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
    elif repo_root is not None:
        candidate = Path(repo_root).expanduser()
    else:
        candidate = Path(__file__).parents[2]
    return candidate if candidate.is_absolute() else (Path.cwd() / candidate)


def load_effective_desktop_settings(
    data_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Any:
    """Load effective desktop Settings read-only without chdir, side effects, or cache mutation."""
    from .config import Settings
    from .tuning import BASE_CONFIG, read_tuning, resolve_tuning_path

    root = Path(data_root).resolve()
    source_env = os.environ if env is None else env
    dotenv_path = root / ".env"

    class _ReadOnlyDesktopSettings(Settings):
        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        ):
            def _env_source():
                out: dict[str, Any] = {}
                for field_name in settings_cls.model_fields:
                    upper = field_name.upper()
                    if upper in source_env:
                        out[field_name] = source_env[upper]
                    elif field_name in source_env:
                        out[field_name] = source_env[field_name]
                return out

            from pydantic_settings import DotEnvSettingsSource

            ro_dotenv = DotEnvSettingsSource(
                settings_cls,
                env_file=dotenv_path if dotenv_path.is_file() else None,
            )
            selectors = {**ro_dotenv(), **_env_source(), **init_settings()}

            def _base_tuning():
                values = read_tuning(BASE_CONFIG)
                chosen = selectors.get("agent_config_file")
                path = resolve_tuning_path(chosen) if chosen else root / "config" / "agent.toml"
                if chosen or path.is_file():
                    if path.resolve() != BASE_CONFIG.resolve():
                        values.update(read_tuning(path))
                return values

            def _experiment_tuning():
                value = selectors.get("agent_experiment_file")
                return read_tuning(resolve_tuning_path(value)) if value else {}

            return (
                init_settings,
                file_secret_settings,
                _env_source,
                _experiment_tuning,
                ro_dotenv,
                _base_tuning,
            )

    return _ReadOnlyDesktopSettings(_env_file=dotenv_path if dotenv_path.is_file() else None)


def resolve_sqlite_path_from_url(database_url: str, data_root: Path) -> Path | None:
    """Resolve a SQLite file path relative to data_root without mutating cwd."""
    raw = (database_url or "").strip()
    if not raw.lower().startswith("sqlite"):
        return None
    from sqlalchemy.engine import make_url

    parsed = make_url(raw)
    db_part = parsed.database or ""
    if not db_part or db_part == ":memory:":
        return None
    candidate = Path(db_part)
    if candidate.is_absolute():
        return candidate
    return Path(data_root).resolve() / candidate


def resolve_configured_dir(raw_value: str, data_root: Path) -> Path:
    """Resolve KB or backup directory relative to data_root without following symlinks blindly."""
    candidate = Path((raw_value or "").strip())
    if candidate.is_absolute():
        return candidate
    return Path(data_root).resolve() / candidate


def redact_desktop_settings_summary(settings: Any, data_root: Path) -> dict[str, Any]:
    """Return a secret-free summary of effective desktop settings."""
    root = Path(data_root).resolve()
    raw_url = str(settings.database_url or "")
    scheme = urlsplit(raw_url).scheme or "unknown"
    sqlite_path = resolve_sqlite_path_from_url(raw_url, root)
    kb_path = resolve_configured_dir(str(settings.knowledge_base_dir or "knowledge_base"), root)
    backup_path = resolve_configured_dir(str(settings.backup_dir or ".backups"), root)
    return {
        "data_root": str(root),
        "database_backend": "sqlite" if scheme.startswith("sqlite") else (
            "postgresql" if scheme.startswith("postgresql") else scheme
        ),
        "database_scheme": scheme,
        "sqlite_path": str(sqlite_path) if sqlite_path is not None else None,
        "knowledge_base_dir": str(kb_path),
        "backup_dir": str(backup_path),
        "auth_enabled": bool(settings.auth_enabled),
        "knowledge_access_enabled": bool(settings.knowledge_access_enabled),
        "embedding_backend": str(settings.embedding_backend or "hash").lower(),
        "embedding_dimension": int(settings.vector_dimension),
        "embedding_model_path": (
            str(settings.embedding_model_path) if settings.embedding_model_path else None
        ),
        "privacy_routing_enabled": bool(settings.privacy_routing_enabled),
        "llm_enabled": bool(settings.llm_enabled),
        "llm_configured": bool(
            settings.llm_base_url and settings.llm_model and settings.llm_api_key
        ),
        "llm_enable_thinking": bool(settings.llm_enable_thinking),
        "remote_agent_loop_enabled": bool(settings.remote_agent_loop_enabled),
        "automatic_backup_enabled": bool(settings.automatic_backup_enabled),
    }


def check_onnx_model_assets(
    settings: Any,
    *,
    data_root: Path | None = None,
    check_runtime_imports: bool = True,
) -> dict[str, Any]:
    """Read-only verification of ONNX model weights, tokenizer, and optional runtime packages."""
    from .services.semantic import ONNX_WEIGHTS_FLAT, ONNX_WEIGHTS_RELATIVE, TOKENIZER_FILE

    backend = str(settings.embedding_backend or "hash").strip().lower()
    dim = int(settings.vector_dimension)
    if backend != "onnx":
        return {
            "required": False,
            "ok": True,
            "backend": backend,
            "dimension": dim,
            "reason_code": "NOT_ONNX_BACKEND",
            "model_dir": None,
            "weights_path": None,
            "tokenizer_path": None,
            "runtime_imports_ok": True,
            "missing_imports": [],
        }

    raw_model = str(settings.embedding_model_path or "").strip()
    if not raw_model:
        return {
            "required": True,
            "ok": False,
            "backend": backend,
            "dimension": dim,
            "reason_code": "ONNX_MODEL_PATH_MISSING",
            "model_dir": None,
            "weights_path": None,
            "tokenizer_path": None,
            "runtime_imports_ok": False,
            "missing_imports": [],
        }

    model_path = Path(raw_model).expanduser()
    if not model_path.is_absolute() and data_root is not None:
        model_path = Path(data_root).resolve() / model_path
    weights = model_path / ONNX_WEIGHTS_RELATIVE
    if not weights.is_file():
        weights = model_path / ONNX_WEIGHTS_FLAT
    tokenizer = model_path / TOKENIZER_FILE
    weights_ok = weights.is_file() and weights.stat().st_size > 0
    tokenizer_ok = tokenizer.is_file() and tokenizer.stat().st_size > 0

    missing_imports: list[str] = []
    if check_runtime_imports:
        for mod_name in ("numpy", "onnxruntime", "tokenizers"):
            if importlib.util.find_spec(mod_name) is None:
                missing_imports.append(mod_name)

    if not weights_ok or not tokenizer_ok:
        reason = "ONNX_MODEL_FILES_INCOMPLETE"
        ok = False
    elif missing_imports:
        reason = "ONNX_RUNTIME_IMPORTS_MISSING"
        ok = False
    else:
        reason = "OK"
        ok = True

    return {
        "required": True,
        "ok": ok,
        "backend": backend,
        "dimension": dim,
        "reason_code": reason,
        "model_dir": str(model_path),
        "weights_path": str(weights) if weights_ok else None,
        "tokenizer_path": str(tokenizer) if tokenizer_ok else None,
        "runtime_imports_ok": not missing_imports,
        "missing_imports": missing_imports,
    }


def _path_is_link_or_junction_rt(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def _path_has_link_or_junction_rt(path: Path, *, stop_at: Path | None = None) -> bool:
    cur = path
    stop_res = stop_at.resolve() if stop_at is not None else None
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        if _path_is_link_or_junction_rt(cur):
            return True
        if stop_res is not None:
            try:
                if cur.resolve() == stop_res:
                    break
            except OSError:
                break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def validate_and_resolve_local_data_root(raw_root: Path) -> Path:
    """Validate raw_root and all ancestors for symlinks/junctions before resolving."""
    from .desktop_postgres import DesktopPostgresError

    candidate = Path(raw_root).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    if _path_has_link_or_junction_rt(candidate):
        raise DesktopPostgresError(
            "LOCAL_LAYOUT_UNSUPPORTED",
            "数据根目录包含符号链接或目录联接，已拒绝操作。",
        )
    return candidate.resolve()


def validate_local_default_layout(
    raw_root: Path,
    settings: Any,
) -> tuple[Path, Path, Path]:
    """Enforce default local layout (support_agent.db, knowledge_base, .backups) pre-open."""
    from .desktop_postgres import DesktopPostgresError

    root_res = validate_and_resolve_local_data_root(raw_root)
    raw_url = str(settings.database_url or "").strip()
    sqlite_path = resolve_sqlite_path_from_url(raw_url, root_res)
    if not raw_url.lower().startswith("sqlite") or sqlite_path is None:
        raise DesktopPostgresError(
            "LOCAL_LAYOUT_UNSUPPORTED",
            "本机切换仅支持默认 SQLite 布局（support_agent.db）。",
        )
    kb_path = resolve_configured_dir(
        str(settings.knowledge_base_dir or "knowledge_base"), root_res
    )
    backup_path = resolve_configured_dir(str(settings.backup_dir or ".backups"), root_res)

    for candidate, label in (
        (sqlite_path, "源 SQLite 数据库"),
        (kb_path, "源知识库目录"),
        (backup_path, "备份目录"),
    ):
        if _path_has_link_or_junction_rt(candidate, stop_at=root_res):
            raise DesktopPostgresError(
                "LOCAL_LAYOUT_UNSUPPORTED",
                f"{label}包含符号链接或目录联接，已拒绝操作。",
            )

    expected_db = (root_res / "support_agent.db").resolve()
    expected_kb = (root_res / "knowledge_base").resolve()
    expected_backup = (root_res / ".backups").resolve()
    if sqlite_path.resolve() != expected_db:
        raise DesktopPostgresError(
            "LOCAL_LAYOUT_UNSUPPORTED",
            "本机模式仅支持默认数据库路径 support_agent.db（拒绝外部或非默认库文件）。",
        )
    if kb_path.resolve() != expected_kb:
        raise DesktopPostgresError(
            "LOCAL_LAYOUT_UNSUPPORTED",
            "本机模式仅支持默认知识库目录 knowledge_base。",
        )
    if backup_path.resolve() != expected_backup:
        raise DesktopPostgresError(
            "LOCAL_LAYOUT_UNSUPPORTED",
            "本机模式仅支持默认备份目录 .backups。",
        )
    return expected_db, expected_kb, expected_backup


def _windows_current_token_sid() -> str:
    """Read current Windows process token user SID string via advapi32 (no username ambiguity)."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    TOKEN_QUERY = 0x0008
    TokenUser = 1
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        raise OSError("OpenProcessToken failed")
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(size))
        if size.value == 0:
            raise OSError("GetTokenInformation size failed")
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, TokenUser, buf, size, ctypes.byref(size)):
            raise OSError("GetTokenInformation failed")

        class _SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]

        tu = ctypes.cast(buf, ctypes.POINTER(_SID_AND_ATTRIBUTES)).contents
        str_sid = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(tu.Sid, ctypes.byref(str_sid)):
            raise OSError("ConvertSidToStringSidW failed")
        try:
            return str(str_sid.value)
        finally:
            kernel32.LocalFree(str_sid)
    finally:
        kernel32.CloseHandle(token)


def _windows_verify_protected_user_only_dacl(target: Path, expected_sid: str) -> None:
    """Read back and strictly verify a protected DACL containing only expected_sid."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPVOID),
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPVOID),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
    ]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    SE_FILE_OBJECT = 1
    DACL_SECURITY_INFORMATION = 0x00000004
    SE_DACL_PROTECTED = 0x1000
    INHERITED_ACE = 0x10
    ACCESS_ALLOWED_ACE_TYPE = 0x00
    ACCESS_DENIED_ACE_TYPE = 0x01

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", wintypes.BYTE),
            ("AceFlags", wintypes.BYTE),
            ("AceSize", wintypes.WORD),
        ]

    class _ACL(ctypes.Structure):
        _fields_ = [
            ("AclRevision", wintypes.BYTE),
            ("Sbz1", wintypes.BYTE),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    p_dacl = wintypes.LPVOID()
    p_sd = wintypes.LPVOID()
    rc = advapi32.GetNamedSecurityInfoW(
        str(target),
        SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(p_dacl),
        None,
        ctypes.byref(p_sd),
    )
    if rc != 0 or not p_sd.value:
        raise OSError(f"GetNamedSecurityInfoW failed: {rc}")
    try:
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        if not advapi32.GetSecurityDescriptorControl(
            p_sd, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise OSError("GetSecurityDescriptorControl failed")
        if not (control.value & SE_DACL_PROTECTED):
            raise OSError("DACL is not protected (inheritance not disabled)")
        if not p_dacl.value:
            raise OSError("DACL is NULL (grants full access)")

        acl = ctypes.cast(p_dacl, ctypes.POINTER(_ACL)).contents
        if acl.AceCount == 0:
            raise OSError("DACL has zero ACEs")
        found_owner_allow = False
        for idx in range(acl.AceCount):
            p_ace = wintypes.LPVOID()
            if not advapi32.GetAce(p_dacl, idx, ctypes.byref(p_ace)):
                raise OSError(f"GetAce failed at {idx}")
            hdr = ctypes.cast(p_ace, ctypes.POINTER(_ACE_HEADER)).contents
            if hdr.AceFlags & INHERITED_ACE:
                raise OSError("Unexpected inherited ACE present")
            if hdr.AceType not in {ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE}:
                raise OSError(f"Unexpected ACE type {hdr.AceType}")
            # ACCESS_ALLOWED_ACE / ACCESS_DENIED_ACE layout: header(4) + mask(4) + SID
            sid_ptr = ctypes.c_void_p(p_ace.value + 8)
            str_sid = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid)):
                raise OSError("ConvertSidToStringSidW on ACE failed")
            try:
                ace_sid = str(str_sid.value)
            finally:
                kernel32.LocalFree(str_sid)
            if ace_sid != expected_sid:
                raise OSError("Unexpected principal present in DACL")
            if hdr.AceType == ACCESS_ALLOWED_ACE_TYPE:
                found_owner_allow = True
        if not found_owner_allow:
            raise OSError("Expected current-user allow ACE missing")
    finally:
        kernel32.LocalFree(p_sd)


def verify_restricted_directory_permissions(target: Path) -> str:
    """Verify a newly created exclusive directory is accessible only by the current user."""
    import stat

    from .desktop_postgres import DesktopPostgresError

    resolved = Path(target)
    if _path_is_link_or_junction_rt(resolved) or not resolved.is_dir():
        raise DesktopPostgresError(
            "RECOVERY_POINT_PERMISSION_FAILED",
            "专属恢复目录不存在或包含符号链接/目录联接。",
        )
    if os.name == "posix":
        st = resolved.stat()
        if st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            raise DesktopPostgresError(
                "RECOVERY_POINT_PERMISSION_FAILED",
                "专属恢复目录权限过宽或属主不符，已中止写入。",
            )
        return "posix_0700_verified"
    if os.name == "nt":
        try:
            sid = _windows_current_token_sid()
            _windows_verify_protected_user_only_dacl(resolved, sid)
        except OSError as exc:
            raise DesktopPostgresError(
                "RECOVERY_POINT_PERMISSION_FAILED",
                f"专属恢复目录 ACL 回读校验失败（{exc}），已中止写入。",
            ) from exc
        return "windows_sid_protected_dacl_verified"
    raise DesktopPostgresError(
        "RECOVERY_POINT_PERMISSION_FAILED",
        "当前操作系统不支持核验专属恢复目录访问控制权限。",
    )


def create_restricted_directory(parent_dir: Path, dirname: str) -> tuple[Path, str]:
    """Create a NEW restricted child dir without ever altering the existing parent dir's ACL."""
    import subprocess

    from .desktop_postgres import DesktopPostgresError

    raw_parent = Path(parent_dir).expanduser()
    if _path_has_link_or_junction_rt(raw_parent):
        raise DesktopPostgresError(
            "RECOVERY_POINT_PERMISSION_FAILED",
            "恢复点父目录含符号链接或目录联接，已中止创建。",
        )
    if not dirname or "/" in dirname or "\\" in dirname or dirname in {".", ".."}:
        raise DesktopPostgresError(
            "RECOVERY_POINT_PERMISSION_FAILED",
            "专属恢复子目录名称非法。",
        )
    raw_parent.mkdir(parents=True, exist_ok=True)
    target = raw_parent.resolve() / dirname
    if target.exists():
        raise DesktopPostgresError(
            "RECOVERY_POINT_EXISTS",
            "专属恢复目录已存在，拒绝复用或覆盖。",
        )
    try:
        if os.name == "posix":
            target.mkdir(mode=0o700, exist_ok=False)
            os.chmod(target, 0o700)
        elif os.name == "nt":
            sid = _windows_current_token_sid()
            target.mkdir(exist_ok=False)
            proc = subprocess.run(
                [
                    "icacls",
                    str(target),
                    "/inheritance:r",
                    "/grant:r",
                    f"*{sid}:(OI)(CI)F",
                ],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                raise OSError(f"icacls failed (rc={proc.returncode})")
        else:
            raise OSError("unsupported platform")
        perm_mode = verify_restricted_directory_permissions(target)
        return target, perm_mode
    except Exception as exc:
        if target.exists():
            try:
                target.rmdir()
            except OSError:
                pass
        if isinstance(exc, DesktopPostgresError):
            raise
        raise DesktopPostgresError(
            "RECOVERY_POINT_PERMISSION_FAILED",
            "无法为新建专属恢复目录设置或核验仅当前用户访问权限，已停止写入任何数据。",
        ) from exc
