"""
Точка входа модуля: GitHub → Telegram → провайдер нейросети.

Каркас повторяет example-module/bot.py:
  * пути считаются от файла, а не от текущего каталога;
  * логи в stdout с flush=True — иначе панель не увидит их вовремя;
  * остановка по сигналу завершается кодом 0, исключение — кодом 1;
  * флаг --once прогоняет один тик и штатно выходит.

Запуск под панелью-раннером:
    python bot.py

Автономно (для отладки):
    python bot.py --once     # один опрос GitHub и выход
    python bot.py --check    # только проверка трёх сервисов, без отправки
"""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

# Пути считаем от файла, а не от текущего каталога: панель запускает процесс
# с cwd = корень репозитория, но полагаться на это не нужно.
MODULE_ROOT = os.path.dirname(os.path.abspath(__file__))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

# Кириллица в логах не должна зависеть от кодовой страницы консоли панели.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# Коды выхода: панель различает штатную остановку и падение.
EXIT_OK = 0
EXIT_FAILED = 1

# Уровни логирования по убыванию подробности.
_LEVELS = {"debug": 0, "info": 1, "warn": 2}

# Синоним, который люди пишут в LOG_LEVEL по привычке к стандартному logging.
# core.config его уже понимает и приводит к "warn", но bot.log читает
# окружение независимо и до этого приведения не видел: "warning" попадал в
# _LEVELS.get(..., 1) как неизвестное значение, то есть в порог info, и
# уровень warn ничего не отключал.
_ALIASES = {"warning": "warn"}


def log(message: str, level: str = "info", always: bool = False) -> None:
    """Единая точка логирования: stdout + flush, иначе панель не увидит сразу.

    Уровень передаётся явно, потому что реальный порог известен только после
    чтения настроек: до этого пишем всё, кроме debug.

    always=True печатает строку независимо от уровня. Это нужно версии:
    при LOG_LEVEL=warn строка «старт модуля vX.Y.Z» отфильтровывалась, и в
    панели, где видно только лог, версию было не узнать — то есть смысл
    строки пропадал ровно в том режиме, ради которого её добавляли.
    """
    if not always:
        raw = os.getenv("LOG_LEVEL", "info").strip().lower()
        raw = _ALIASES.get(raw, raw)
        threshold = _LEVELS.get(raw, 1)
        if _LEVELS.get(level, 1) < threshold:
            return
    print(f"[gh-tg-ai] {message}", flush=True)


class Shutdown:
    """Флаг остановки и корректный перехват завершения.

    Панель гасит модуль по-разному: на Unix приходит SIGTERM (ловим и
    завершаемся штатно), на Windows terminate() убивает процесс сразу. Поэтому
    состояние сохраняется после каждого тика, а не только при выходе.
    """

    def __init__(self) -> None:
        self.requested = False
        self.reason = ""

    def install(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self._handle)
            except (ValueError, OSError):
                # На некоторых платформах сигнал недоступен — не критично.
                pass

    def _handle(self, signum, frame) -> None:
        self.reason = f"сигнал {signum}"
        log(f"получен {self.reason} — останавливаюсь", "warn")
        self.requested = True

    def sleep(self, seconds: float) -> None:
        """Ждёт с проверкой флага: остановка срабатывает сразу, а не через минуту."""
        waited = 0.0
        step = 0.5
        while waited < seconds and not self.requested:
            time.sleep(min(step, seconds - waited))
            waited += step


def run(args: list[str]) -> int:
    """Основной сценарий. Возвращает код выхода процесса."""
    once = "--once" in args
    check_only = "--check" in args

    # Импорт внутри функции: без заданных переменных падение должно показывать
    # понятное сообщение из core.config, а не traceback импорта.
    from core import __version__
    from core.config import ConfigError, Settings
    from core.github import GitHubError

    try:
        settings = Settings.from_env(Path(MODULE_ROOT))
    except ConfigError as error:
        # Версию печатаем до разбора настроек: по логу панели должно быть
        # видно, какая версия упала, даже если запуск не дошёл до цикла.
        log(f"старт модуля v{__version__}", always=True)
        log(f"ошибка настроек: {error}", "warn")
        return EXIT_FAILED

    # Первая строка лога — версия: в панели видно только лог, и по нему
    # должно быть понятно, какая версия запущена и не устарел ли клон.
    # always=True: при LOG_LEVEL=warn версия не должна исчезать из лога.
    log(f"старт модуля v{__version__}", always=True)
    log(
        f"репозитории ({len(settings.github_repos)}): "
        f"{', '.join(settings.github_repos)}, интервал опроса {settings.poll_seconds:g} с"
    )

    # Каталог данных создаём здесь, но ошибку показываем понятной строкой:
    # если в корне лежит ФАЙЛ data вместо каталога, панель должна увидеть
    # «не могу создать каталог данных: <путь>», а не трейсбек FileExistsError.
    try:
        settings.ensure_dirs()
    except OSError as error:
        log(
            f"не могу создать каталог данных {settings.state_path.parent}: {error}",
            "warn",
        )
        return EXIT_FAILED

    # Логи в хранилище collibri-storage (если модуль работает под панелью):
    # stdout/stderr дублируются в data/logs/YYYY-MM-DD.log и выгружаются в
    # gh-tg-ai/logs/YYYY-MM-DD.log. При сбое хранилища модуль работает как
    # обычно, строки остаются локально. Ставится сразу после ensure_dirs,
    # чтобы в хранилище попали и строки старта, и все ошибки ниже.
    log_store = None
    try:
        from core import logstore

        log_store = logstore.install_from_env(Path(MODULE_ROOT))
        if log_store is not None:
            log(f"логи: {log_store.log_dir} -> {log_store.prefix}/logs/")
    except Exception as error:  # noqa: BLE001 — хранилище не должно ломать запуск
        log(f"логи в хранилище не включены: {type(error).__name__}: {error}", "warn")

    try:
        # Worker импортируется после настроек: он читает их при создании.
        from worker import Worker

        worker = Worker(settings)
        worker.describe()
        worker.preflight()

        if check_only:
            log("проверка окружения пройдена, выход по флагу --check")
            return EXIT_OK

        # Веб-интерфейс: чат с ИИ и запросы к репозиториям без Telegram.
        # Работает в фоновом потоке и не мешает основному циклу. Порт выдаёт
        # панель (PANEL_MODULE_PORT); автономно PORT или 8089.
        web_server = None
        if not once:
            try:
                from core import webui

                web_server, _thread = webui.start(
                    worker,
                    token=settings.web_token,
                    guest_token=settings.web_guest_token,
                )
                log(f"веб-интерфейс слушает {web_server.server_address[0]}:{web_server.server_address[1]}")
            except OSError as error:
                # Порт мог быть занят, но модуль без веба всё равно полезен:
                # уведомления в Telegram и команды из чата работают.
                log(f"веб-интерфейс не запущен: {error}", "warn")
            except Exception as error:  # noqa: BLE001
                log(f"веб-интерфейс не запущен: {type(error).__name__}: {error}", "warn")

        shutdown = Shutdown()
        shutdown.install()

        index = 0
        while not shutdown.requested:
            worker.tick(index)
            index += 1

            if once:
                log("режим --once: один опрос, штатный выход")
                break

            shutdown.sleep(settings.poll_seconds)

        if web_server is not None:
            try:
                web_server.shutdown()
                web_server.server_close()
            except Exception:
                pass

        log(f"остановлен штатно ({shutdown.reason or 'флаг --once'}) — {worker.summary_line()}")
        return EXIT_OK

    except GitHubError as error:
        log(f"GitHub: {error}", "warn")
        return EXIT_FAILED

    except KeyboardInterrupt:
        log("прервано с клавиатуры — штатная остановка", "warn")
        return EXIT_OK

    except Exception as error:
        # Подробности в лог панели: без traceback причина не видна.
        import traceback

        log(f"фатальная ошибка: {type(error).__name__}: {error}", "warn")
        traceback.print_exc()
        return EXIT_FAILED

    finally:
        # Досылаем логи в хранилище при ЛЮБОМ выходе: штатном, по ошибке или
        # по --check. close() сначала останавливает фоновый поток, потом
        # делает последнюю выгрузку, поэтому не гоняется с ним.
        if log_store is not None:
            try:
                log_store.close()
            except Exception:
                pass


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
