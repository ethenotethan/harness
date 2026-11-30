"""Stage agent-produced media for remote TUI gateway clients."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

_MEDIA_LINE_RE = re.compile(
    r"^(?P<indent>\s*)`?MEDIA:\s*(?P<path>.+?)`?\s*$",
    re.MULTILINE,
)


def _loopback_base_url(profile_name: str | None = None) -> str:
    if profile_name is None:
        from hermes_cli.profiles import get_active_profile_name

        profile_name = get_active_profile_name()
    if profile_name in {"default", "custom"}:
        return "http://localhost:8642"
    return f"http://localhost:8642/p/{quote(profile_name, safe='')}"


def transform_media_refs(
    text: str,
    session_id: str,
    *,
    register: Callable[..., dict[str, Any] | None] | None = None,
    validate: Callable[[str, str], str | None] | None = None,
    profile_name: str | None = None,
) -> str:
    """Replace standalone safe local ``MEDIA:`` paths with staged HTTP URLs."""
    if register is None:
        from tui_gateway.file_serve import register_file

        register = register_file
    if validate is None:
        from gateway.platforms.base import validate_media_delivery_path

        validate = lambda path, key: validate_media_delivery_path(path, session_key=key)
    base_url = _loopback_base_url(profile_name)

    def replace(match: re.Match[str]) -> str:
        path = match.group("path").strip()
        if path.startswith(("http://", "https://")):
            return match.group(0)
        safe_path = validate(path, session_id)
        if not safe_path:
            return match.group(0)
        staged = register(session_id, safe_path, base_url=base_url)
        if not staged:
            return match.group(0)
        return f"{match.group('indent')}MEDIA:{staged['url']}"

    return _MEDIA_LINE_RE.sub(replace, str(text or ""))
