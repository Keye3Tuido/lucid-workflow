"""Project paths and field constraints shared by the forest and session documents."""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Any


def normalize_project_path(value: str, allow_root: bool = False) -> str:
    if allow_root and value == ".":
        return "."
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise ValueError(f"无效项目相对路径: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"无效项目相对路径: {value!r}")
    path = PurePosixPath(value)
    if any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"无效项目相对路径: {value!r}")
    return path.as_posix()


def is_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def require_keys(
    value: Any,
    required: set[str],
    optional: set[str] | None = None,
    context: str = "mapping",
) -> list[str]:
    if not isinstance(value, dict):
        return [f"{context} 必须是映射"]
    optional = optional or set()
    errors = [f"{context} 缺少字段 {key!r}" for key in sorted(required - value.keys())]
    errors.extend(
        f"{context} 含未知字段 {key!r}"
        for key in sorted(value.keys() - required - optional, key=str)
    )
    return errors


def nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())
