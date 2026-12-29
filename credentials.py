"""Secret loading shared by every provider adapter.

Resolution order is always: explicit argument -> environment variable -> JSON
secret file.  Callers receive the raw value and must never print it; the only
renderable form is :func:`mask`.
"""
from __future__ import annotations

import json
import os

DEFAULT_KEY_FIELDS = ("api_key", "llm_api_key", "key", "token", "apiKey")


def load_secret_file(path: str | None, fields: tuple[str, ...] = DEFAULT_KEY_FIELDS) -> str:
    """Read the first non-empty string field from a JSON secret file."""
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    for field in fields:
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def load_api_key(
    env: str,
    file_env: str | None = None,
    explicit_file: str | None = None,
    fields: tuple[str, ...] = DEFAULT_KEY_FIELDS,
) -> str:
    """Return a credential from ``env`` or, failing that, from a JSON file path."""
    value = (os.environ.get(env) or "").strip()
    if value:
        return value
    path = (explicit_file or "").strip()
    if not path and file_env:
        path = (os.environ.get(file_env) or "").strip()
    return load_secret_file(path, fields)


def key_source(env: str, file_env: str | None = None, explicit_file: str | None = None) -> str:
    """Non-secret label describing where a credential would come from."""
    if (os.environ.get(env) or "").strip():
        return f"env:{env}"
    path = (explicit_file or "").strip() or (
        (os.environ.get(file_env) or "").strip() if file_env else ""
    )
    if path and os.path.isfile(path):
        return f"file:{os.path.basename(path)}"
    if path:
        return f"missing:{os.path.basename(path)}"
    return "none"


def mask(value: str | None) -> str:
    """Renderable stand-in for a secret: never leaks length or prefix."""
    return "***" if value else ""
