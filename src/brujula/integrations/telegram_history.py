"""Archivo local de las últimas dos conversaciones con movimientos guardados."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkstemp
from typing import TypedDict, cast

FILENAME = "telegram-history.json"
LIMIT = 2


class Conversation(TypedDict):
    saved_at: str
    messages: list[dict[str, str]]


def recent(path: Path, chat_id: int) -> list[Conversation]:
    try:
        archive = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if archive["chat_id"] != chat_id:
        return []
    return cast(list[Conversation], archive["conversations"])[-LIMIT:]


def record(path: Path, chat_id: int, messages: list[dict[str, str]]) -> None:
    conversations = recent(path, chat_id)
    conversations.append({"saved_at": datetime.now(UTC).isoformat(), "messages": messages})
    # El archivo temporal es privado y se instala con un reemplazo atómico.
    fd, name = mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"chat_id": chat_id, "conversations": conversations[-LIMIT:]},
                      file, ensure_ascii=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def display(conversations: list[Conversation]) -> str:
    if not conversations:
        return "Todavía no hay conversaciones con movimientos guardados en el historial."
    labels = {"user": "Tú", "assistant": "Brújula", "audio": "Tu audio (transcripción)"}
    sections = []
    for index, conversation in enumerate(reversed(conversations), start=1):
        lines = [f"Conversación {index} · {'más reciente' if index == 1 else 'anterior'}"]
        for message in conversation["messages"]:
            label = labels[message.get("source", message["role"])]
            lines.append(f"{label}: {message['content']}")
        sections.append("\n\n".join(lines))
    return "\n\n────\n\n".join(sections)
