"""Автономная проверка модуля без реальных GitHub, Telegram и провайдера.

Поднимает один HTTP-сервер на 127.0.0.1, который притворяется всеми тремя
сервисами сразу, и прогоняет полный цикл: проверка токенов → опрос GitHub →
сводка нейросети → отправка в Telegram → сохранение состояния.

Запуск:
    python smoke_local.py

Код 0 — все проверки прошли, код 1 — есть падения.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASSED.append(name)
        print(f"  ok   {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))


# ============================================================
# Заглушка трёх сервисов
# ============================================================

ISSUES = [
    {
        "number": 2,
        "title": "Кнопка «Сохранить» <b>не работает</b> в Safari",
        "body": "Шаги: открыть форму, нажать сохранить.\nОжидание: сохранение.\nФакт: ничего.",
        "html_url": "https://github.com/owner/repo/issues/2",
        "user": {"login": "alice"},
        "state": "open",
        "labels": [{"name": "bug"}],
        "comments": 2,
        "updated_at": "2026-12-05T10:00:00Z",
        "created_at": "2026-12-05T09:00:00Z",
        "pull_request": None,
    },
    {
        "number": 3,
        "title": "Добавить кэш ответов модели",
        "body": "Предлагаю кэшировать по хэшу запроса.",
        "html_url": "https://github.com/owner/repo/pull/3",
        "user": {"login": "bob"},
        "state": "open",
        "labels": [],
        "comments": 0,
        "updated_at": "2026-12-05T11:00:00Z",
        "created_at": "2026-12-05T11:00:00Z",
        "pull_request": {"draft": False},
    },
]


class Handler(BaseHTTPRequestHandler):
    """Отвечает на всё, что нужно модулю, и записывает отправленные сообщения."""

    sent_messages: list[dict] = []
    ai_requests: list[dict] = []
    ai_should_fail = False

    # ---------- служебное ----------

    def log_message(self, *args) -> None:  # тишина в выводе теста
        pass

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    # ---------- маршруты ----------

    def do_GET(self) -> None:
        path = self.path.split("?")[0]

        if path == "/user":
            return self._json({"login": "octocat"})
        if path == "/repos/owner/repo":
            return self._json({"full_name": "owner/repo"})
        if path == "/repos/owner/repo/issues":
            return self._json(ISSUES)
        if path == "/repos/owner/repo/issues/2/comments":
            return self._json(
                [
                    {"user": {"login": "carol"}, "body": "Подтверждаю на macOS 14."},
                    {"user": {"login": "dave"}, "body": "Починим в 1.4.1"},
                ]
            )
        if path == "/repos/owner/repo/releases":
            return self._json([])
        if path == "/repos/owner/repo/commits":
            return self._json([])

        return self._json({"message": "not found"}, 404)

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        payload = self._body()

        if path == "/chat/completions":
            Handler.ai_requests.append(payload)
            if Handler.ai_should_fail:
                return self._json({"error": {"message": "quota exceeded"}}, 429)
            return self._json(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "КРАТКО: пользователь не может сохранить форму\n"
                                "СОВЕТ: нужен фикс в обработчике кнопки, проверьте Safari"
                            }
                        }
                    ]
                }
            )

        if path.endswith("/getMe"):
            return self._json({"ok": True, "result": {"username": "test_bot"}})

        if path.endswith("/sendMessage"):
            Handler.sent_messages.append(payload)
            return self._json({"ok": True, "result": {"message_id": len(Handler.sent_messages)}})

        return self._json({"ok": False, "description": "unknown method"}, 404)


def serve() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ============================================================
# Проверки чистых функций
# ============================================================

def test_units() -> None:
    from core.ai import parse_summary
    from core.config import mask_secret
    from core.format import build_message, escape
    from core.github import Issue
    from core.telegram import split_message

    print("\n[1] разбор ответа модели")
    summary, advice = parse_summary("КРАТКО: сломан вход\nСОВЕТ: проверить токен")
    check("суть распознана", summary == "сломан вход", summary)
    check("совет распознан", advice == "проверить токен", advice)

    summary, advice = parse_summary("**КРАТКО:** упал релиз\n\nСОВЕТ: откатить тег")
    check("markdown вокруг метки снят", summary == "упал релиз", summary)
    check("совет после пустой строки распознан", advice == "откатить тег", advice)

    summary, advice = parse_summary("одна строка без меток")
    check("свободный текст уходит в суть", summary == "одна строка без меток" and advice == "")

    print("\n[2] экранирование HTML")
    check("угловые скобки экранированы", escape("<b>x</b>") == "&lt;b&gt;x&lt;/b&gt;")
    check("амперсанд экранирован", escape("a & b") == "a &amp; b")
    check("кавычки не трогаются", escape('"q"') == '"q"')

    print("\n[3] маскировка секретов")
    check("длинный токен замаскирован", "…" in mask_secret("ghp_1234567890abcdef"), mask_secret("x"))
    check("короткий токен скрыт звёздочками", set(mask_secret("short")) == {"*"})
    check("пустое значение — прочерк", mask_secret("") == "—")

    print("\n[4] деление длинного сообщения")
    long_text = "\n".join(f"строка номер {index} " + "x" * 40 for index in range(200))
    parts = split_message(long_text, limit=1000)
    check("сообщение поделено", len(parts) > 1, str(len(parts)))
    check("каждая часть в пределах лимита", all(len(part) <= 1000 for part in parts))
    check("ничего не потеряно", sum(len(part.split("\n")) for part in parts) == 200)
    huge = "a" * 5000
    check("одно длинное слово режется", all(len(p) <= 4096 for p in split_message(huge)))

    print("\n[5] сборка сообщения")
    issue = Issue(
        kind="issue",
        repo="owner/repo",
        number=7,
        title="Падает <b>на старте</b> & в логе пусто",
        url="https://github.com/owner/repo/issues/7",
        author="alice",
        body="текст",
        labels=["bug", "P1"],
        comments=3,
        updated_at="2026-12-05T10:00:00Z",
    )
    message = build_message(issue, "суть события", "что делать")
    check("заголовок типа на месте", "issue #7" in message, message[:80])
    check("репозиторий в разметке", "<code>owner/repo</code>" in message)
    check("ссылка на GitHub есть", 'href="https://github.com/owner/repo/issues/7"' in message)
    check("метки попали в сообщение", "bug, P1" in message)

    # Заголовок выводится только когда сводки модели нет — там и проверяем
    # экранирование: в заголовке issue регулярно встречаются < и &.
    fallback = build_message(issue)
    check("заголовок без сводки выводится", "Падает" in fallback, fallback[:120])
    check("опасные символы экранированы", "&lt;b&gt;" in fallback and "<b>на старте" not in fallback, fallback[:160])
    check("тело issue попало в фолбэк", "текст" in fallback)
    check("сводка заменяет заголовок", "<b>суть события</b>" in message)


def test_config_parsing() -> None:
    from core.config import ConfigError, _events, _repo

    print("\n[6] разбор GITHUB_REPO")
    check("owner/repo как есть", _repo("owner/repo") == "owner/repo")
    check("ссылка https приводится", _repo("https://github.com/owner/repo") == "owner/repo")
    check("ссылка с .git приводится", _repo("https://github.com/owner/repo.git") == "owner/repo")
    check("git-адрес приводится", _repo("git@github.com:owner/repo.git") == "owner/repo")

    try:
        _repo("простострока")
    except ConfigError as error:
        check("неверная форма репозитория отклонена", "owner/repo" in str(error))
    else:
        check("неверная форма репозитория отклонена", False, "исключения не было")

    print("\n[7] разбор GITHUB_EVENTS")
    result = _events("issues, pull_request; push")
    check("перечисление через запятую и ; работает", result == ("issues", "pull_request", "push"), str(result))
    check("дубликаты схлопываются", _events("issues, issues") == ("issues",))
    check("пусто даёт значение по умолчанию", "release" in _events(""))

    try:
        _events("issues, магия")
    except ConfigError as error:
        check("неизвестное событие отклонено", "магия" in str(error))
    else:
        check("неизвестное событие отклонено", False, "исключения не было")


# ============================================================
# Сквозной прогон на заглушке
# ============================================================

def test_end_to_end(base_url: str, state_dir: Path) -> None:
    from core.config import Settings
    from worker import Worker

    print("\n[8] настройки из окружения")
    settings = Settings.from_env(state_dir)
    check("репозиторий прочитан", settings.github_repo == "owner/repo", settings.github_repo)
    check("события прочитаны", "release" in settings.github_events)
    check("провайдер применён", settings.ai_provider == "deepseek", settings.ai_provider)
    check("модель из профиля провайдера", settings.ai_model == "deepseek-chat", settings.ai_model)
    check("маскировка не показывает ключ целиком", "…" in dict(settings.masked())["AI_API_KEY"])

    print("\n[9] первый опрос: история не отправляется")
    Handler.sent_messages.clear()
    worker = Worker(settings)
    worker.preflight()
    worker.tick(0)
    check("на первом запуске ничего не отправлено", len(Handler.sent_messages) == 0, str(len(Handler.sent_messages)))
    check("события запомнены как история", worker.state.size == 2, str(worker.state.size))
    check("файл состояния создан", settings.state_path.is_file())

    print("\n[10] повторный опрос: без новых событий молчим")
    worker2 = Worker(settings)
    worker2.tick(1)
    check("повтор ничего не отправил", len(Handler.sent_messages) == 0)
    check("события посчитаны как уже отправленные", worker2.skipped == 2, str(worker2.skipped))

    print("\n[11] новое событие: сводка и отправка")
    ISSUES.append(
        {
            "number": 4,
            "title": "Релиз 1.4.1 вышел",
            "body": "Исправлен баг с кнопкой.",
            "html_url": "https://github.com/owner/repo/issues/4",
            "user": {"login": "carol"},
            "state": "open",
            "labels": [{"name": "release"}],
            "comments": 0,
            "updated_at": "2026-12-05T12:00:00Z",
            "created_at": "2026-12-05T12:00:00Z",
            "pull_request": None,
        }
    )
    Handler.ai_requests.clear()
    worker3 = Worker(settings)
    worker3.tick(2)

    check("отправлено одно сообщение", len(Handler.sent_messages) == 1, str(len(Handler.sent_messages)))
    if Handler.sent_messages:
        text = Handler.sent_messages[0]["text"]
        check("чат задан верно", Handler.sent_messages[0]["chat_id"] == "-1001234567890")
        check("разметка HTML включена", Handler.sent_messages[0]["parse_mode"] == "HTML")
        check("превью ссылок выключено", Handler.sent_messages[0]["disable_web_page_preview"] is True)
        check("сводка модели попала в текст", "пользователь не может сохранить" in text, text[:200])
        check("ссылка на событие в тексте", "issues/4" in text)
        check("теги сбалансированы", text.count("<b>") == text.count("</b>"))

    check("запрос к модели был", len(Handler.ai_requests) == 1)
    if Handler.ai_requests:
        prompt_text = json.dumps(Handler.ai_requests[0], ensure_ascii=False)
        check("в промпте есть репозиторий", "owner/repo" in prompt_text)
        check("в промпте есть язык ответа", "Язык ответа: ru" in prompt_text)

    print("\n[12] провайдер упал: событие всё равно уходит")
    ISSUES.append(
        {
            "number": 5,
            "title": "Ещё одно событие",
            "body": "текст",
            "html_url": "https://github.com/owner/repo/issues/5",
            "user": {"login": "dave"},
            "state": "open",
            "labels": [],
            "comments": 0,
            "updated_at": "2026-12-05T13:00:00Z",
            "created_at": "2026-12-05T13:00:00Z",
            "pull_request": None,
        }
    )
    Handler.ai_should_fail = True
    Handler.sent_messages.clear()
    worker4 = Worker(settings)
    worker4.tick(3)
    Handler.ai_should_fail = False

    check("сообщение отправлено без сводки", len(Handler.sent_messages) == 1, str(len(Handler.sent_messages)))
    if Handler.sent_messages:
        text = Handler.sent_messages[0]["text"]
        check("есть пометка о недоступности", "сводка нейросети недоступна" in text, text[:200])
        check("заголовок события сохранён", "Ещё одно событие" in text)

    print("\n[13] состояние переживает перезапуск")
    from core.state import State

    reloaded = State.load(settings.state_path)
    check("файл читается заново", reloaded.size == 4, str(reloaded.size))
    check("отправленное помечено", worker4.state.size >= 4)

    print("\n[14] битый файл состояния не убивает модуль")
    settings.state_path.write_text("{это не json", encoding="utf-8")
    recovered = State.load(settings.state_path)
    check("пустое состояние вместо падения", recovered.size == 0)
    check("битый файл переименован", (settings.state_path.parent / "state.json.broken").exists())

    print("\n[15] атомарное сохранение")
    recovered.mark("issue:owner/repo:99@2026-12-05T00:00:00Z")
    recovered.save()
    check("состояние записано", settings.state_path.is_file())
    check("временных файлов не осталось", not list(settings.state_path.parent.glob(".state-*")))
    check("повторное чтение видит запись", State.load(settings.state_path).size == 1)


def test_missing_env() -> None:
    from core.config import ConfigError, Settings

    print("\n[16] отсутствие обязательных переменных")
    saved = {name: os.environ.get(name) for name in
             ("TELEGRAM_BOT_TOKEN", "GITHUB_TOKEN", "AI_API_KEY", "GITHUB_REPO")}
    for name in saved:
        os.environ.pop(name, None)
    try:
        Settings.from_env(MODULE_ROOT)
    except ConfigError as error:
        check("ошибка называет переменную", "TELEGRAM_BOT_TOKEN" in str(error), str(error))
        check("ошибка подсказывает, что делать", "BotFather" in str(error), str(error))
    else:
        check("отсутствие токена отклонено", False, "исключения не было")

    os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"
    os.environ["TELEGRAM_CHAT_ID"] = "-100"
    os.environ["GITHUB_TOKEN"] = "ghp_x"
    os.environ["GITHUB_REPO"] = "owner/repo"
    os.environ.pop("AI_API_KEY", None)
    try:
        Settings.from_env(MODULE_ROOT)
    except ConfigError as error:
        check("без ключа провайдера запуск отклонён", "AI_API_KEY" in str(error), str(error))

    os.environ["AI_PROVIDER"] = "ollama"
    os.environ["AI_BASE_URL"] = "http://127.0.0.1:11434/v1"
    try:
        Settings.from_env(MODULE_ROOT)
        check("локальной модели ключ не нужен", True)
    except ConfigError as error:
        check("локальной модели ключ не нужен", False, str(error))

    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


# ============================================================
# Запуск
# ============================================================

def main() -> int:
    server = serve()
    host, port = server.server_address
    base = f"http://{host}:{port}"

    os.environ.update(
        {
            "TELEGRAM_BOT_TOKEN": "123456:test-token-for-smoke",
            "TELEGRAM_CHAT_ID": "-1001234567890",
            "TELEGRAM_API_URL": base,
            "GITHUB_TOKEN": "ghp_test_token_1234567890",
            "GITHUB_REPO": "https://github.com/owner/repo",
            "GITHUB_API_URL": base,
            "GITHUB_EVENTS": "issues, pull_request, release",
            "AI_PROVIDER": "deepseek",
            "AI_API_KEY": "sk-test-key-1234567890",
            "AI_BASE_URL": base,
            "AI_MODEL": "",
            "AI_LANGUAGE": "ru",
            "POLL_SECONDS": "10",
            "LOG_LEVEL": "warn",
        }
    )

    temp_dir = Path(tempfile.mkdtemp(prefix="gh-tg-ai-smoke-"))
    print(f"Заглушка сервисов: {base}")
    print(f"Каталог данных:     {temp_dir}")

    try:
        test_units()
        test_config_parsing()
        test_end_to_end(base, temp_dir)
        test_missing_env()
    finally:
        server.shutdown()
        server.server_close()

    print("\n" + "=" * 60)
    print(f"Пройдено: {len(PASSED)}   Провалено: {len(FAILED)}")
    if FAILED:
        for name in FAILED:
            print(f"  FAIL {name}")
        return 1
    print("Все проверки прошли.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
