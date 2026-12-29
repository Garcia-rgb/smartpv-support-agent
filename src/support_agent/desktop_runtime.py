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
from pathlib import Path
from typing import Any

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
