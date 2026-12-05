"""Состояние модуля: что уже отправлено.

Файл data/state.json хранит отпечатки отправленных событий. Без него модуль
после каждого перезапуска заново отправлял бы последние 30 issue — панель
перезапускает упавшие модули, так что это не редкий сценарий, а штатный.

Формат:
    {"version": 1, "sent": {"issue:owner/repo:12@2026-12-05T10:00:00Z": 1764...}}

Значение — unix-время отметки. Старые отметки вычищаются: файл не должен
расти бесконечно на активном репозитории.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

STATE_VERSION = 1

# Храним отпечатки за 30 дней и не больше 2000 записей: этого хватает, чтобы
# переживать перезапуски, и достаточно мало, чтобы файл оставался мелким.
MAX_AGE_SECONDS = 30 * 24 * 3600
MAX_ENTRIES = 2000


class State:
    """Набор отпечатков отправленных событий с сохранением на диск."""

    def __init__(self, path: Path, sent: dict[str, int] | None = None) -> None:
        self.path = path
        self.sent: dict[str, int] = sent or {}
        self.dirty = False

    # ---------- загрузка и сохранение ----------

    @classmethod
    def load(cls, path: Path) -> "State":
        """Читает файл; битый или отсутствующий файл — не ошибка, а пустая история."""
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls(path)
        except OSError as error:
            print(f"[state] не читается {path}: {error}", flush=True)
            return cls(path)

        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError as error:
            # Битый файл не должен останавливать модуль: переименовываем и
            # начинаем с чистого состояния, чтобы было видно, что случилось.
            backup = path.with_suffix(path.suffix + ".broken")
            try:
                path.replace(backup)
                print(f"[state] файл повреждён ({error}), сохранён как {backup.name}", flush=True)
            except OSError:
                pass
            return cls(path)

        sent = data.get("sent")
        if not isinstance(sent, dict):
            return cls(path)

        cleaned: dict[str, int] = {}
        for key, value in sent.items():
            try:
                cleaned[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return cls(path, cleaned)

    def save(self) -> None:
        """Пишет состояние атомарно: временный файл и замена.

        Прямая запись поверх может оставить полупустой JSON, если процесс
        остановят посреди записи, а панель гасит модуль в любой момент.
        """
        if not self.dirty:
            return

        self.prune()
        payload = {"version": STATE_VERSION, "sent": self.sent}

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=".state-", suffix=".json", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
            self.dirty = False
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    # ---------- работа с историей ----------

    def seen(self, fingerprint: str) -> bool:
        return fingerprint in self.sent

    def mark(self, fingerprint: str) -> None:
        self.sent[fingerprint] = int(time.time())
        self.dirty = True

    def prune(self, max_age: int = MAX_AGE_SECONDS, max_entries: int = MAX_ENTRIES) -> None:
        """Удаляет устаревшие отметки и лишние по количеству."""
        if not self.sent:
            return

        threshold = int(time.time()) - max_age
        kept = {key: stamp for key, stamp in self.sent.items() if stamp >= threshold}

        if len(kept) > max_entries:
            newest = sorted(kept.items(), key=lambda item: item[1], reverse=True)[:max_entries]
            kept = dict(newest)

        if kept != self.sent:
            self.sent = kept
            self.dirty = True

    @property
    def size(self) -> int:
        return len(self.sent)
