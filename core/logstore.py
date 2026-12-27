"""Логи модуля в хранилище collibri-storage.

Модуль пишет логи в stdout, панель их показывает в своём интерфейсе. Чтобы
логи пережили перезапуск панели и были доступны вне её экрана, они
дублируются в локальный файл ``data/logs/YYYY-MM-DD.log`` и раз в интервал
выгружаются в модуль ``collibri-storage`` (через шину панели, ``link.py``)
под путём ``gh-tg-ai/logs/YYYY-MM-DD.log``.

Включается автоматически под панелью (заданы ``PANEL_URL`` и
``PANEL_INTERNAL_TOKEN``). Выключить: ``LOG_STORAGE=off``. Префикс в
хранилище: ``LOG_STORAGE_PREFIX`` (по умолчанию ``gh-tg-ai``).

Хранилище недоступно — модуль не падает: строки остаются в локальном
файле и выгрузятся при следующей попытке.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

DEFAULT_PREFIX = "gh-tg-ai"
DEFAULT_INTERVAL = 600.0
# Сколько последних байт дня выгружаем: файл в хранилище не должен расти
# без предела, а старые строки всё равно не поместятся в «хвост» лога.
MAX_TAIL_BYTES = 400_000


def _today() -> str:
    return time.strftime("%Y-%m-%d")


class _Tee:
    """Поток-обёртка: пишет и в исходный поток, и в лог-файл."""

    def __init__(self, stream, log: "StorageLog") -> None:
        self._stream = stream
        self._log = log

    def write(self, text):
        written = 0
        try:
            written = self._stream.write(text)
        except Exception:  # noqa: BLE001 — консоль не должна ронять модуль
            written = len(text)
        try:
            self._log.write(text)
        except Exception:  # noqa: BLE001
            pass
        return written

    def flush(self) -> None:
        try:
            self._stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def reconfigure(self, **kwargs):
        fn = getattr(self._stream, "reconfigure", None)
        if callable(fn):
            return fn(**kwargs)
        return None

    def __getattr__(self, name):
        return getattr(self._stream, name)


class StorageLog:
    """Копит строки локально и выгружает изменённые дни в хранилище."""

    def __init__(
        self,
        root: Path,
        storage,
        *,
        prefix: str = DEFAULT_PREFIX,
        interval: float = DEFAULT_INTERVAL,
        max_tail: int = MAX_TAIL_BYTES,
    ) -> None:
        self.root = Path(root)
        self.log_dir = self.root / "data" / "logs"
        self.storage = storage
        self.prefix = (prefix or DEFAULT_PREFIX).strip("/")
        self.interval = max(5.0, float(interval))
        self.max_tail = int(max_tail)

        self._lock = threading.Lock()
        self._dirty: set[str] = set()
        self._buffer = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._warned = 0
        self._restored: set[str] = set()
        self._orig: dict[str, object] = {}
        self._tees: dict[str, object] = {}

    # ---------- установка ----------

    def install(self) -> None:
        """Подменяет sys.stdout и sys.stderr на Tee."""
        for name in ("stdout", "stderr"):
            if name in self._tees:
                continue
            original = getattr(sys, name)
            tee = _Tee(original, self)
            setattr(sys, name, tee)
            self._orig[name] = original
            self._tees[name] = tee

    def uninstall(self) -> None:
        """Возвращает исходные потоки."""
        for name, tee in list(self._tees.items()):
            if getattr(sys, name) is tee:
                setattr(sys, name, self._orig[name])
        self._tees.clear()
        self._orig.clear()

    # ---------- запись ----------

    def write(self, text: str) -> None:
        """Принимает кусок текста от print(); режет на строки и пишет в файл."""
        if not text:
            return
        with self._lock:
            self._buffer += str(text)
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                self._append_locked(line + "\n")

    def _append_locked(self, line: str) -> None:
        day = _today()
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / f"{day}.log"
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(line)
            self._dirty.add(day)
        except OSError:
            pass

    # ---------- выгрузка ----------

    def _remote(self, day: str) -> str:
        return f"{self.prefix}/logs/{day}.log"

    def flush(self) -> int:
        """Выгружает изменённые дни. Возвращает число удачных файлов."""
        with self._lock:
            days = sorted(self._dirty)
            if not days:
                return 0
            payloads: list[tuple[str, bytes]] = []
            for day in days:
                path = self.log_dir / f"{day}.log"
                try:
                    data = path.read_bytes()[-self.max_tail:]
                except OSError:
                    self._dirty.discard(day)
                    continue
                payloads.append((day, data))
        uploaded = 0
        for day, data in payloads:
            try:
                self.storage.upload(
                    self._remote(day), data, message=f"логи {day}"
                )
            except Exception as error:  # noqa: BLE001 — сеть бывает недоступна
                if self._warned < 3:
                    self._warned += 1
                    print(
                        f"[gh-tg-ai] логи {day} не выгружены: {error}",
                        file=sys.__stderr__,
                        flush=True,
                    )
                break
            with self._lock:
                self._dirty.discard(day)
            uploaded += 1
        return uploaded

    def restore(self) -> None:
        """Докачивает сегодняшний лог из хранилища, если локальный меньше.

        Так перезапуск панели не затирает уже накопленный за день лог:
        модуль подхватывает удалённую копию и продолжает дописывать.
        """
        day = _today()
        if day in self._restored:
            return
        try:
            remote = self.storage.download(self._remote(day))
        except Exception:  # noqa: BLE001 — нет файла или хранилище недоступно
            return
        if not isinstance(remote, (bytes, bytearray)):
            return
        remote = bytes(remote)[-self.max_tail:]
        if not remote:
            return
        self._restored.add(day)
        path = self.log_dir / f"{day}.log"
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            existing = path.read_bytes() if path.exists() else b""
            if not existing or (len(remote) > len(existing) and remote.startswith(existing)):
                path.write_bytes(remote)
                self._dirty.add(day)
        except OSError:
            pass

    # ---------- фон ----------

    def start(self) -> None:
        """Запускает фоновую выгрузку: раз в interval секунд."""
        try:
            self.restore()
        except Exception:
            pass
        self._thread = threading.Thread(
            target=self._loop, name="logstore", daemon=True
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.restore()
                self.flush()
            except Exception:  # noqa: BLE001 — лог-поток не должен падать
                pass

    def close(self) -> None:
        """Останавливает поток, досылает остаток и возвращает потоки."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        try:
            self.flush()
        except Exception:
            pass
        self.uninstall()


def install_from_env(root: Path, *, environ=None, storage=None) -> StorageLog | None:
    """Создаёт и запускает StorageLog, если хранилище включено.

    LOG_STORAGE: auto (по умолчанию; включается, когда есть шина панели),
    on (включать принудительно), off (не включать).
    """
    env = os.environ if environ is None else environ
    mode = (env.get("LOG_STORAGE") or "auto").strip().lower()
    if mode in ("off", "0", "false", "no", "выкл"):
        return None
    # Явно переданное хранилище — это намерение теста/вызова включить лог,
    # даже без шины панели; авто-режим без шины выключаем.
    if storage is None:
        if mode == "auto" and not (
            (env.get("PANEL_URL") or "").strip()
            and (env.get("PANEL_INTERNAL_TOKEN") or "").strip()
        ):
            return None
        from link import Link
        from storage_client import StorageClient

        storage = StorageClient(Link(), prefix="")
    elif mode == "auto" and not (
        (env.get("PANEL_URL") or "").strip()
        and (env.get("PANEL_INTERNAL_TOKEN") or "").strip()
    ):
        # Авто-режим: без шины панели не включаем, даже если передан storage.
        return None
    prefix = (env.get("LOG_STORAGE_PREFIX") or DEFAULT_PREFIX).strip()
    try:
        interval = float(env.get("LOG_STORAGE_INTERVAL") or DEFAULT_INTERVAL)
    except ValueError:
        interval = DEFAULT_INTERVAL
    log = StorageLog(root, storage, prefix=prefix, interval=interval)
    log.install()
    log.start()
    return log
