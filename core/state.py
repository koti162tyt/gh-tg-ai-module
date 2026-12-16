"""Состояние модуля: что уже отправлено.

Файл data/state.json хранит отпечатки отправленных событий. Без него модуль
после каждого перезапуска заново отправлял бы последние 30 issue — панель
перезапускает упавшие модули, так что это не редкий сценарий, а штатный.

Формат:
    {"version": 2,
     "sent":   {"issue:owner/repo:12@2026-12-05T10:00:00Z": 1764...},
     "recent": {"issue:owner/repo:12": 1764...}}

sent — отпечатки (ключ + updated_at): по ним видно, что именно уже ушло.
recent — время последнего уведомления по ключу события (без updated_at).
Второй словарь нужен, потому что updated_at меняется при каждом касании
issue: правка метки или новый комментарий обновляют дату, отпечаток
становится другим, и без окна тишины одно и то же issue уходило бы в чат
каждый тик. Ключ при этом остаётся прежним.

Значение — unix-время отметки. Старые отметки вычищаются: файл не должен
расти бесконечно на активном репозитории.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

STATE_VERSION = 3

# Храним отпечатки за 30 дней и не больше 2000 записей: этого хватает, чтобы
# переживать перезапуски, и достаточно мало, чтобы файл оставался мелким.
MAX_AGE_SECONDS = 30 * 24 * 3600
MAX_ENTRIES = 2000

# Сколько секунд после отправки событие считается «только что отправленным».
# За это время обновления того же issue/PR копятся молча, а в чат уходит
# одно сообщение вместо потока. 15 минут — компромисс: активное обсуждение
# всё равно попадёт в ленту, но не по строке на каждую правку.
DEFAULT_COOLDOWN_SECONDS = 15 * 60


def _backup_name(path: Path) -> Path:
    """Подбирает свободное имя для копии испорченного файла.

    Раньше копия всегда называлась `state.json.broken`, поэтому второе
    повреждение затирало первую копию: разобрать, что случилось в первый раз,
    было уже нельзя. Метка времени разводит копии по времени, а счётчик
    страхует случай, когда два повреждения попали в одну секунду.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_suffix(f"{path.suffix}.broken-{stamp}")
    if not candidate.exists():
        return candidate
    for index in range(2, 1000):
        candidate = path.with_suffix(f"{path.suffix}.broken-{stamp}-{index}")
        if not candidate.exists():
            return candidate
    # Теоретически недостижимо; любое свободное имя лучше затирания.
    return path.with_suffix(f"{path.suffix}.broken-{stamp}-{os.getpid()}")


def _backed_up(path: Path, reason: str) -> dict[str, int]:
    """Сохраняет испорченный файл под уникальным именем и возвращает {}.

    Пустой словарь возвращается намеренно: вызывающий код передаёт результат
    прямо в конструктор, а история начинается с чистого листа.
    """
    backup = _backup_name(path)
    try:
        path.replace(backup)
        print(f"[state] {reason}, сохранён как {backup.name}", flush=True)
    except OSError as error:
        # Переименовать не вышло (например, файл занят). Модуль всё равно
        # продолжает работу: состояние восстановится само.
        print(f"[state] {reason}, копию сохранить не удалось: {error}", flush=True)
    return {}


class State:
    """Набор отпечатков отправленных событий с сохранением на диск."""

    def __init__(
        self,
        path: Path,
        sent: dict[str, int] | None = None,
        recent: dict[str, int] | None = None,
        inbox: dict | None = None,
        actions: dict | None = None,
    ) -> None:
        self.path = path
        self.sent: dict[str, int] = sent or {}
        self.recent: dict[str, int] = recent or {}
        # Приём сообщений Telegram. Две отметки, обе на диске:
        # taken — до какого update_id ВЗЯЛИ в работу (пишется сразу после
        #   getUpdates: защита от повторной выдачи при падении);
        # offset — до какого успешно ОБРАБОТАЛИ (защита от потери той же
        #   пачки: getUpdates отдаёт до 100 обновлений за раз).
        # ids — обработанные update_id, чтобы отсечь дубль после падения
        #   между приёмом и сохранением offset.
        self.inbox: dict = inbox or {}
        # Рубильник Р-15. Отсутствие ключа означает «включено»: старый файл
        # версии 2 про рубильник не знает, и после обновления модуль не должен
        # оказаться в «всё выключено» без ведома владельца.
        # actions = {"enabled": bool, "since": int, "by": int}
        self.actions: dict = actions if actions is not None else {}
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
            return cls(path, _backed_up(path, f"файл повреждён ({error})"))

        # Валидный JSON может быть не объектом: [1,2,3], "abc", 42, null.
        # Раньше вызов data.get("sent") падал AttributeError мимо обработчика
        # JSONDecodeError, и модуль не стартовал с правдоподобным файлом.
        if not isinstance(data, dict):
            return cls(
                path,
                _backed_up(path, f"вместо объекта записан {type(data).__name__}"),
            )

        sent = data.get("sent")
        if not isinstance(sent, dict):
            return cls(path)

        recent_raw = data.get("recent")
        recent: dict[str, int] = {}
        if isinstance(recent_raw, dict):
            for key, value in recent_raw.items():
                try:
                    recent[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue

        cleaned: dict[str, int] = {}
        for key, value in sent.items():
            try:
                cleaned[str(key)] = int(value)
            except (TypeError, ValueError):
                continue

        inbox_raw = data.get("inbox")
        inbox: dict = {"taken": 0, "offset": 0, "ids": {}}
        if isinstance(inbox_raw, dict):
            for name in ("taken", "offset"):
                try:
                    inbox[name] = int(inbox_raw.get(name) or 0)
                except (TypeError, ValueError):
                    inbox[name] = 0
            ids_raw = inbox_raw.get("ids")
            if isinstance(ids_raw, dict):
                for key, value in ids_raw.items():
                    try:
                        inbox["ids"][str(key)] = int(value)
                    except (TypeError, ValueError):
                        continue

        actions_raw = data.get("actions")
        actions: dict = {}
        if isinstance(actions_raw, dict):
            if "enabled" in actions_raw:
                actions["enabled"] = bool(actions_raw["enabled"])
            for name in ("since", "by"):
                try:
                    if actions_raw.get(name) is not None:
                        actions[name] = int(actions_raw[name])
                except (TypeError, ValueError):
                    continue

        state = cls(path, cleaned, recent, inbox, actions)
        # Чистим сразу при загрузке, а не только в save(): save() выходит
        # раньше самой чистки, если dirty=False, и файл с просроченными
        # записями оставался бы расти. При загрузке модуль всё равно
        # прочитал файл целиком — подрезать его здесь ничего не стоит.
        state.prune()
        return state

    def save(self) -> None:
        """Пишет состояние атомарно: временный файл и замена.

        Прямая запись поверх может оставить полупустой JSON, если процесс
        остановят посреди записи, а панель гасит модуль в любой момент.
        """
        if not self.dirty:
            return

        self.prune()
        payload = {
            "version": STATE_VERSION,
            "sent": self.sent,
            "recent": self.recent,
            "inbox": self.inbox,
            "actions": self.actions,
        }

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

    # ---------- рубильник действий (Р-15) ----------

    def actions_enabled(self) -> bool:
        """Разрешены ли действия ИИ.

        Отсутствие ключа — значит «включено»: файл старой версии про рубильник
        не знает, и модуль после обновления не должен оказаться в «всё
        выключено» без ведома владельца.
        """
        if "enabled" not in self.actions:
            return True
        return bool(self.actions["enabled"])

    def set_actions(self, enabled: bool, by: int | None = None) -> None:
        """Переключает рубильник и сохраняет на диск.

        На диск — обязательно: флаг в памяти перезапуск панели сбросит, и
        рубильник сработает один раз и тихо перестанет защищать.
        """
        self.actions["enabled"] = bool(enabled)
        if by is not None:
            self.actions["by"] = int(by)
        self.actions["since"] = int(time.time())
        self.dirty = True
        self.save()

    # ---------- работа с историей ----------

    def seen(self, fingerprint: str) -> bool:
        return fingerprint in self.sent

    def mark(self, fingerprint: str, event_key: str = "") -> None:
        """Помечает отпечаток отправленным.

        event_key (вид issue:owner/repo:12) запоминается отдельно, чтобы
        следующее обновление того же события можно было отличить от нового
        события и придержать в окне тишины.
        """
        stamp = int(time.time())
        self.sent[fingerprint] = stamp
        if event_key:
            self.recent[event_key] = stamp
        self.dirty = True

    def recently_sent(self, event_key: str, cooldown: float = DEFAULT_COOLDOWN_SECONDS) -> bool:
        """Было ли уведомление по этому событию в последние cooldown секунд.

        Нужно, чтобы updated_at не превращал каждую правку issue в новое
        сообщение: отпечаток у обновления другой, а ключ — тот же.
        """
        if cooldown <= 0:
            return False
        stamp = self.recent.get(event_key)
        if stamp is None:
            return False
        return int(time.time()) - stamp < cooldown

    def prune(self, max_age: int = MAX_AGE_SECONDS, max_entries: int = MAX_ENTRIES) -> None:
        """Удаляет устаревшие отметки и лишние по количеству."""
        if not self.sent and not self.recent:
            return

        threshold = int(time.time()) - max_age
        kept = {key: stamp for key, stamp in self.sent.items() if stamp >= threshold}
        recent = {key: stamp for key, stamp in self.recent.items() if stamp >= threshold}

        if len(kept) > max_entries:
            newest = sorted(kept.items(), key=lambda item: item[1], reverse=True)[:max_entries]
            kept = dict(newest)

        if len(recent) > max_entries:
            newest = sorted(recent.items(), key=lambda item: item[1], reverse=True)[:max_entries]
            recent = dict(newest)

        if kept != self.sent or recent != self.recent:
            self.sent = kept
            self.recent = recent
            self.dirty = True

    @property
    def size(self) -> int:
        return len(self.sent)
