"""Typed, human-writable handles; numbers alone never imply an entity type."""
from __future__ import annotations

import re

MESSAGE_REF = re.compile(r"^msg/(?:(\d+)/)?(\d+)$", re.I)
HANDLE = re.compile(r"(?<![\w/])(?:msg/(?:\d+/)?\d+|thread/\d+|idea/\d+|exp/\d+\.\d+)(?![\w/])", re.I)


def message_id(value: int | str) -> tuple[int, int | None]:
    if isinstance(value, bool):
        raise ValueError("Use a positive message ID or msg/<id> reference")
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        ident, thread = int(value), None
    else:
        match = MESSAGE_REF.fullmatch(str(value))
        if not match:
            raise ValueError("Use a positive message ID, msg/<id>, or msg/<thread>/<id>")
        ident, thread = int(match[2]), int(match[1]) if match[1] else None
    if ident < 1 or (thread is not None and thread < 1):
        raise ValueError("Message and thread IDs must be positive")
    return ident, thread


def prose(text: str) -> str:
    """Exclude fenced/inline code from automatic addressing and references."""
    return re.sub(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`", "", text or "")


def handles(text: str):
    for match in HANDLE.finditer(prose(text)):
        value = match[0].lower()
        kind, rest = value.split("/", 1)
        if kind == "msg":
            ident, thread = message_id(value)
            yield {"kind": "message", "id": ident, **({"thread_id": thread} if thread else {})}
        else:
            yield {"kind": {"exp": "experiment"}.get(kind, kind), "id": rest if kind == "exp" else int(rest)}
