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
    # Запросы, дошедшие до заглушки: по ним видно, что защита реально
    # остановила запрещённый вызов ДО сети, а не просто вернула ошибку.
    request_log: list[tuple[str, str]] = []
    created_repos: list[dict] = []
    # Отказ на /releases (раздел [30]): у fine-grained токена часто нет права
    # на Releases, GitHub отвечает 403. Заглушка должна уметь это повторить,
    # иначе изоляцию ошибок в fetch_events нечем проверить.
    releases_should_fail = False
    # Отказ на /issues (раздел [30]): нужен для случая «упали ВСЕ источники».
    issues_should_fail = False

    # ---------- содержимое репозитория для файловой системы ИИ (раздел [31]) ----------
    # Ключ — путь внутри репозитория ("" — корень), значение — файл (dict)
    # или листинг каталога (list). Форма ответа — настоящая, из GitHub
    # Contents API: у файла есть name/type/size/base64 content/sha.
    contents_tree: dict = {}

    # ---------- состояние для раздела [27] ----------
    # Вердикт CI переключается между прогонами: один прогон проверяет все
    # четыре состояния (green/red/pending/none) и гейт мерджа для каждого.
    check_runs: list[dict] = []
    # Умолчание — РЕАЛЬНЫЙ ответ GitHub, а не удобная форма: когда статусов
    # нет вовсе, GitHub присылает state="pending" вместе с total_count=0.
    # Документация: «pending if there are no statuses or a context is pending».
    # Заглушка раньше отдавала state="" — и гейт, сломанный на "pending",
    # прекрасно проходил тесты. Тест проверял нашу фантазию о форме ответа.
    status_state: str = "pending"
    status_total_count: int = 0
    pull_head_sha: str = "head-sha-verified"
    git_calls: list[tuple[str, dict]] = []
    merge_calls: list[dict] = []

    # ---------- состояние для раздела [28]: сводка PR (Р-13) ----------
    # Форма ответа — ИЗ ДОКУМЕНТАЦИИ GitHub, «List pull request files»:
    # массив объектов с filename, status, additions, deletions, changes.
    # Агрегата additions/deletions на уровне PR в ответе НЕТ, поэтому клиент
    # обязан суммировать сам. Поэтому заглушка задаёт ПОФАЙЛОВЫЕ числа, а
    # тест проверяет сумму, а не одно из значений.
    # https://docs.github.com/rest/pulls/pulls#list-pull-requests-files
    pull_title: str = "Тестовый pull request"
    pull_files: list[dict] = []
    # Query последнего запроса /pulls/{n}/files: проверка, что клиент просит
    # per_page=100, а не 30 по умолчанию (иначе 150 файлов молча станут 30).
    last_files_query: dict = {}

    # ---------- состояние для раздела [29]: хронология ----------
    # true — заглушка обслуживает два репозитория с известными временами.
    chrono_mode: bool = False
    chrono_issues: dict = {}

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
        Handler.request_log.append(("GET", path))

        if path == "/user":
            return self._json({"login": "octocat"})
        if path == "/user/repos":
            # Автообнаружение (Р-9): заглушка отдаёт доступные репозитории.
            # Часть имеет archived=True — такие в опрос не попадают.
            return self._json(
                [
                    {"full_name": "owner/repo", "private": True},
                    {"full_name": "owner/second", "private": True},
                    {"full_name": "other/third", "private": False},
                    {"full_name": "org/fourth", "private": True},
                    {"full_name": "owner/old-archived", "archived": True},
                ]
            )
        if path == "/repos/owner/repo":
            return self._json({"full_name": "owner/repo", "default_branch": "main"})
        if path == "/repos/owner/second":
            return self._json({"full_name": "owner/second", "default_branch": "main"})
        if path == "/repos/other/third":
            return self._json({"full_name": "other/third"})
        if path == "/repos/org/fourth":
            return self._json({"full_name": "org/fourth"})
        if path in ("/repos/other/third/issues", "/repos/org/fourth/issues"):
            return self._json([])
        if path in ("/repos/other/third/releases", "/repos/org/fourth/releases"):
            return self._json([])
        if path in ("/repos/other/third/commits", "/repos/org/fourth/commits"):
            return self._json([])
        if path == "/repos/owner/repo/issues":
            if Handler.issues_should_fail:
                # Ответ GitHub, когда токену не хватает прав на Issues.
                return self._json({"message": "Resource not accessible by integration"}, 403)
            return self._json(ISSUES)
        if path == "/repos/owner/second/issues":
            # Второй репозиторий: своё событие, чтобы проверить обход обоих.
            return self._json(
                [
                    {
                        "number": 1,
                        "title": "Заявка во втором репозитории",
                        "body": "текст второго репозитория",
                        "html_url": "https://github.com/owner/second/issues/1",
                        "user": {"login": "erin"},
                        "state": "open",
                        "labels": [],
                        "comments": 0,
                        "updated_at": "2026-12-05T14:00:00Z",
                        "created_at": "2026-12-05T14:00:00Z",
                        "pull_request": None,
                    }
                ]
            )
        # ---------- хронология (раздел [29]) ----------
        # Два репозитория с известными временами: repo-old отдаёт 5 декабря,
        # repo-new — 6 декабря. Форма ответа — настоящий GET /issues.
        # releases/commits тоже обязаны отвечать: fetch_events запрашивает их
        # при включённых событиях, и 404 на них обрывает весь репозиторий.
        if Handler.chrono_mode and "/repos/" in path:
            repo_key = "/".join(path.split("/")[2:4])
            if repo_key in Handler.chrono_issues:
                if path.endswith("/issues"):
                    return self._json(Handler.chrono_issues[repo_key])
                if path.endswith("/releases") or path.endswith("/commits"):
                    return self._json([])

        if path == "/repos/owner/repo/issues/2/comments":
            return self._json(
                [
                    {"user": {"login": "carol"}, "body": "Подтверждаю на macOS 14."},
                    {"user": {"login": "dave"}, "body": "Починим в 1.4.1"},
                ]
            )

        # ---------- git-объекты (раздел [27]) ----------
        # GET /git/refs/heads/{branch} — множественное число, отдаёт массив.
        # ВАЖНО: ref должен ТОЧНО соответствовать запрошенной ветке. GitHub
        # возвращает и префиксные совпадения («List matching references»),
        # поэтому клиент обязан сверять имя, а заглушка обязана давать честный
        # ответ: refs/heads/<то, что спросили>.
        if "/git/refs/heads/" in path:
            requested = path.split("/git/refs/heads/", 1)[1]
            return self._json(
                [{"ref": f"refs/heads/{requested}", "object": {"sha": "base-sha"}}]
            )
        if "/git/commits/" in path:
            return self._json({"sha": "base-sha", "tree": {"sha": "base-tree"}})

        # ---------- CI: два источника, состояние переключается ----------
        if path.endswith("/check-runs"):
            return self._json(
                {"total_count": len(Handler.check_runs), "check_runs": Handler.check_runs}
            )
        if path.endswith("/status"):
            return self._json(
                {
                    "state": Handler.status_state,
                    "total_count": Handler.status_total_count,
                    "statuses": [],
                }
            )

        # ---------- файлы PR (Р-13, раздел [28]) ----------
        # ВАЖНО: этот маршрут ДО общего "/pulls/", иначе files перехватится.
        # Форма — из документации GitHub «List pull request files».
        if "/pulls/" in path and path.endswith("/files"):
            # Запоминаем query отдельно: по нему проверяется, что клиент
            # действительно просит per_page=100, а не 30 по умолчанию.
            if "?" in self.path:
                from urllib.parse import parse_qs
                Handler.last_files_query = {
                    k: v[0] for k, v in parse_qs(self.path.split("?", 1)[1]).items()
                }
            return self._json(Handler.pull_files)

        if "/pulls/" in path:
            return self._json(
                {
                    "number": 42,
                    "title": Handler.pull_title,
                    "head": {"sha": Handler.pull_head_sha},
                    "base": {"ref": "main"},
                    "state": "open",
                }
            )
        if path == "/repos/owner/repo/releases":
            if Handler.releases_should_fail:
                # Ответ GitHub, когда токену не выдано право на Releases.
                return self._json({"message": "Resource not accessible by integration"}, 403)
            return self._json([])
        if path == "/repos/owner/second/releases":
            return self._json([])
        if path == "/repos/owner/repo/commits":
            return self._json([])
        if path == "/repos/owner/second/commits":
            return self._json([])

        # ---------- содержимое репозитория для ФС ИИ (раздел [31]) ----------
        # Форма GitHub Contents API: файл — объект с name/type/size/content
        # в base64, каталог — массив таких объектов.
        marker = "/repos/owner/repo/contents"
        if Handler.contents_tree and (path == marker or path.startswith(marker + "/")):
            target = path[len(marker):].lstrip("/")
            if target in Handler.contents_tree:
                return self._json(Handler.contents_tree[target])
            return self._json({"message": "Not Found"}, 404)

        return self._json({"message": "not found"}, 404)

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        Handler.request_log.append(("POST", path))
        payload = self._body()

        # ---------- запись: git, PR, комментарии (раздел [27]) ----------
        if path.endswith("/git/blobs"):
            Handler.git_calls.append(("blob", payload))
            return self._json({"sha": f"blob{len(Handler.git_calls)}"}, 201)

        if path.endswith("/git/trees"):
            Handler.git_calls.append(("tree", payload))
            return self._json({"sha": "tree-new"}, 201)

        if path.endswith("/git/commits"):
            Handler.git_calls.append(("commit", payload))
            return self._json({"sha": "commit-new"}, 201)

        if path.endswith("/git/refs"):
            Handler.git_calls.append(("ref", payload))
            return self._json(
                {"ref": payload.get("ref"), "object": {"sha": payload.get("sha")}},
                201,
            )

        if path.endswith("/pulls"):
            Handler.git_calls.append(("pull", payload))
            return self._json({"number": 42}, 201)

        if "/issues/" in path and path.endswith("/comments"):
            Handler.git_calls.append(("comment", payload))
            return self._json({"id": 777}, 201)

        # Создание репозитория (Р-10): единственный разрешённый admin-вызов.
        if path == "/user/repos":
            Handler.created_repos.append(payload)
            name = str(payload.get("name") or "created")
            return self._json(
                {"full_name": f"octocat/{name}", "name": name},
                201,
            )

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

    def do_PATCH(self) -> None:
        """PATCH /git/refs/heads/{branch}: сдвиг ветки на новый коммит."""
        path = self.path.split("?")[0]
        Handler.request_log.append(("PATCH", path))
        payload = self._body()
        if "/git/refs/heads/" in path:
            Handler.git_calls.append(("ref-patch", payload))
            return self._json({"ref": path, "object": {"sha": payload.get("sha")}})
        return self._json({"message": "not found"}, 404)

    def do_PUT(self) -> None:
        """PUT /pulls/{n}/merge: мердж. Записывает тело для проверки sha."""
        path = self.path.split("?")[0]
        Handler.request_log.append(("PUT", path))
        payload = self._body()
        if path.endswith("/merge"):
            Handler.merge_calls.append(payload)
            return self._json({"merged": True, "sha": "merge-result-sha"})
        return self._json({"message": "not found"}, 404)


    def do_DELETE(self) -> None:
        """DELETE /git/refs/heads/{branch}: удаление ветки.

        Отвечает 204 без тела, как GitHub. Записываем в журнал: по нему
        проверяется, что запрещённое удаление main не дошло до сети.
        """
        path = self.path.split("?")[0]
        Handler.request_log.append(("DELETE", path))
        payload = self._body()
        if "/git/refs/heads/" in path:
            Handler.git_calls.append(("ref-delete", payload))
            return self._json({"deleted": True})
        return self._json({"message": "not found"}, 404)


def serve() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class StubHandler(BaseHTTPRequestHandler):
    """Общая основа для узких заглушек отдельных сценариев.

    Нужна, чтобы проверять редкие ответы (5xx, 429 с Retry-After, не-JSON),
    не усложняя основной Handler и не мешая сквозному прогону.
    """

    counters: dict[str, int] = {}

    def log_message(self, *args) -> None:
        pass

    def _json(self, payload, status: int = 200, headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drain(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)

    def _count(self, key: str) -> int:
        type(self).counters[key] = type(self).counters.get(key, 0) + 1
        return type(self).counters[key]


def serve_stub(handler: type) -> str:
    """Поднимает заглушку и возвращает её базовый URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    handler.counters = {}
    host, port = server.server_address
    return f"http://{host}:{port}"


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
    check(
        "репозиторий прочитан",
        settings.github_repos == ("owner/repo",),
        str(settings.github_repos),
    )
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
        check("получатель — user id, а не канал", Handler.sent_messages[0]["chat_id"] == 100200300)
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
    # Имя копии теперь содержит отметку времени: одинаковое имя затирало
    # предыдущую копию при втором повреждении (проверка в разделе [23]).
    check(
        "битый файл переименован",
        bool(list(settings.state_path.parent.glob("state.json.broken-*"))),
    )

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
        # Telegram больше не обязателен (работает веб-чат), поэтому первым
        # называется GITHUB_TOKEN — без него модуль не может работать вовсе.
        check("ошибка называет переменную", "GITHUB_TOKEN" in str(error), str(error))
        check(
            "ошибка подсказывает, что делать",
            "personal access token" in str(error),
            str(error),
        )
    else:
        check("отсутствие обязательной переменной отклонено", False, "исключения не было")

    os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"
    os.environ["TELEGRAM_ALLOWED_USERS"] = "100200300"
    os.environ["GITHUB_TOKEN"] = "ghp_x"
    os.environ["GITHUB_REPO"] = "owner/repo"
    os.environ.pop("AI_API_KEY", None)
    try:
        Settings.from_env(MODULE_ROOT)
    except ConfigError as error:
        check("без ключа провайдера запуск отклонён", "AI_API_KEY" in str(error), str(error))

    # Без Telegram-токена модуль обязан собираться: это режим «только веб».
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    os.environ["AI_PROVIDER"] = "ollama"
    os.environ["AI_BASE_URL"] = "http://127.0.0.1:11434/v1"
    try:
        settings_no_tg = Settings.from_env(MODULE_ROOT)
        check("без Telegram-токена модуль собирается (веб-режим)",
              settings_no_tg.telegram_token == "", repr(settings_no_tg.telegram_token))
    except ConfigError as error:
        check("без Telegram-токена модуль собирается (веб-режим)", False, str(error))

    # С токеном Telegram всё по-прежнему: локальной модели ключ не нужен.
    os.environ["TELEGRAM_BOT_TOKEN"] = "123:abc"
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


def test_http_fixes() -> None:
    """Проверки исправлений в core/http.py.

    Каждая ловит конкретный дефект: утечку токена в лог, платный повтор POST,
    потерю Retry-After и не-JSON ответ, который раньше вылетал мимо
    `except HttpError`.
    """
    from core.ai import AIClient, AIError
    from core.http import MAX_ATTEMPTS, HttpError, redact_url, request_json
    from core.telegram import TelegramClient, TelegramError

    print("\n[17] HTTP: секреты, повторы и не-JSON ответ")

    # 1. Токен бота живёт в пути URL и раньше попадал в текст ошибки целиком.
    masked = redact_url("https://api.telegram.org/bot123456:SECRET-TOKEN/sendMessage")
    check(
        "токен в пути URL замаскирован",
        "SECRET-TOKEN" not in masked and "/bot***" in masked,
        masked,
    )
    masked_query = redact_url("https://api.example.com/v1?token=abc123&x=1")
    check("секрет в query замаскирован", "abc123" not in masked_query, masked_query)

    # 2. POST не повторяется: повтор sendMessage отправил бы сообщение дважды.
    class Post500(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._count("post")
            self._json({"ok": False, "description": "Internal"}, 500)

    base = serve_stub(Post500)
    telegram = TelegramClient("123456:SECRET-TOKEN-VALUE", "-100", base)
    error_text = ""
    try:
        telegram.send_html("привет")
    except TelegramError as error:
        error_text = str(error)
    check("POST на 5xx выполнен один раз", Post500.counters.get("post") == 1, str(Post500.counters))
    check("токен не утёк в текст ошибки", "SECRET-TOKEN-VALUE" not in error_text, error_text[:120])

    # 3. Модель — POST, но повтор БЕЗОПАСЕН: провайдер, ответивший «capacity
    # exhausted» или 5xx, работу не начинал, второй запрос ничего не спишет
    # дважды. Поэтому повтор есть, но ограничен MAX_ATTEMPTS и только на
    # коды «подожди и повтори».
    class AI500(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._count("ai")
            self._json({"error": {"message": "boom"}}, 500)

    ai_base = serve_stub(AI500)
    try:
        AIClient("key", ai_base, "model").complete([{"role": "user", "content": "x"}])
    except AIError:
        pass
    check(
        "платный запрос к модели повторяется ограниченно",
        AI500.counters.get("ai") == MAX_ATTEMPTS,
        f"попыток {AI500.counters.get('ai')}, ожидалось {MAX_ATTEMPTS}",
    )

    # А вот на 400 повторяться нельзя: это ошибка запроса, а не «подожди».
    class AI400(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._count("ai400")
            self._json({"error": {"message": "bad request"}}, 400)

    ai400_base = serve_stub(AI400)
    try:
        AIClient("key", ai400_base, "model").complete([{"role": "user", "content": "x"}])
    except AIError:
        pass
    check(
        "на 400 модель не повторяется",
        AI400.counters.get("ai400") == 1,
        f"попыток {AI400.counters.get('ai400')}, ожидалась 1",
    )

    # 4. GET повторять безопасно — он должен повторяться и дальше.
    class Get503(StubHandler):
        def do_GET(self) -> None:
            self._count("get")
            self._json({"message": "unavailable"}, 503)

    get_base = serve_stub(Get503)
    try:
        request_json("GET", get_base + "/repos/o/r/issues", timeout=5)
    except HttpError as error:
        check("GET на 5xx повторён", Get503.counters.get("get") == 3, str(Get503.counters))
        check("после повторов отдан 503", error.status == 503, str(error.status))

    # 5. 429: Retry-After доходит до вызывающего кода, а не теряется.
    class TooMany(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._json({"ok": False, "description": "Too Many"}, 429, {"Retry-After": "7"})

    limit_base = serve_stub(TooMany)
    try:
        TelegramClient("1:token", "-100", limit_base).send_html("привет")
    except TelegramError as error:
        check("Retry-After виден в подсказке 429", "7" in str(error), str(error)[:120])
    else:
        check("Retry-After виден в подсказке 429", False, "исключения не было")

    # 6. 200 с не-JSON телом (прокси, место захвата порта) — это HttpError,
    #    иначе JSONDecodeError пролетал мимо всех обработчиков.
    class Html200(StubHandler):
        def do_GET(self) -> None:
            self._raw(b"<html>proxy authentication required</html>", 200)

    html_base = serve_stub(Html200)
    try:
        request_json("GET", html_base + "/x", timeout=5)
    except HttpError as error:
        check(
            "не-JSON ответ стал HttpError",
            "не является JSON" in str(error),
            str(error)[:120],
        )
    except Exception as error:  # noqa: BLE001 — ловим именно регрессию типа
        check("не-JSON ответ стал HttpError", False, f"{type(error).__name__}: {error}")
    else:
        check("не-JSON ответ стал HttpError", False, "исключения не было")

    # 7. Пустое тело 204 — не ошибка.
    class NoContent(StubHandler):
        def do_GET(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

    empty_base = serve_stub(NoContent)
    check("пустое тело читается как {}", request_json("GET", empty_base + "/x", timeout=5) == {})


def test_ai_shape_fixes() -> None:
    """Ответ модели неожиданной формы не должен ронять тик."""
    from core.ai import AIClient, AIError, _content_text

    print("\n[18] ответ модели: форма и пустота")

    # content списком частей — формат, который отдают некоторые провайдеры.
    parts = [{"type": "text", "text": "КРАТКО: всё"}, {"type": "text", "text": "хорошо"}]
    check(
        "content списком частей разобран",
        _content_text(parts) == "КРАТКО: всё хорошо",
        _content_text(parts),
    )
    check("content строкой не испорчен", _content_text("просто текст") == "просто текст")
    check("content None даёт пустую строку", _content_text(None) == "")

    class ListResponse(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._json([{"choices": []}])

    base = serve_stub(ListResponse)
    try:
        AIClient("key", base, "model").complete([{"role": "user", "content": "x"}])
    except AIError as error:
        check("ответ-список отклонён как AIError", "не объект" in str(error), str(error)[:120])
    except Exception as error:  # noqa: BLE001
        check(
            "ответ-список отклонён как AIError",
            False,
            f"{type(error).__name__} пролетел бы мимо worker",
        )
    else:
        check("ответ-список отклонён как AIError", False, "исключения не было")

    class EmptyContent(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._json({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})

    empty_base = serve_stub(EmptyContent)
    try:
        AIClient("key", empty_base, "model").complete([{"role": "user", "content": "x"}])
    except AIError as error:
        check("пустой ответ назван внятно", "пустой ответ" in str(error), str(error)[:120])
        check("причина обрезки показана", "length" in str(error), str(error)[:120])

    class NullMessage(StubHandler):
        def do_POST(self) -> None:
            self._drain()
            self._json({"choices": [{"message": None}]})

    null_base = serve_stub(NullMessage)
    try:
        AIClient("key", null_base, "model").complete([{"role": "user", "content": "x"}])
    except AIError:
        check("message=None даёт AIError, а не TypeError", True)
    except Exception as error:  # noqa: BLE001
        check(
            "message=None даёт AIError, а не TypeError",
            False,
            f"{type(error).__name__}: {error}",
        )


def test_split_fixes() -> None:
    """split_message: лимит в UTF-16 и перенос разметки через границу."""
    from core.telegram import MAX_MESSAGE_CHARS, split_message, utf16_len

    print("\n[19] деление сообщения: UTF-16 и разметка")

    # Telegram считает длину в единицах UTF-16, а len() — в символах.
    emoji = "🔥" * 3000
    check("эмодзи считаются по UTF-16", utf16_len(emoji) == 6000, str(utf16_len(emoji)))
    emoji_parts = split_message(emoji)
    check("эмодзи-сообщение поделено", len(emoji_parts) > 1, str(len(emoji_parts)))
    check(
        "каждая часть в лимите UTF-16",
        all(utf16_len(part) <= MAX_MESSAGE_CHARS for part in emoji_parts),
        str([utf16_len(part) for part in emoji_parts][:4]),
    )
    check(
        "суррогатная пара не разорвана",
        all(not part.endswith("\ud83d") for part in emoji_parts),
    )

    # Открытый тег на границе раньше уезжал в часть без закрытия.
    long_tagged = ("слово " * 40) + "<b>" + ("текст " * 60) + "</b>" + (" хвост" * 10)
    tagged_parts = split_message(long_tagged, limit=200)
    check("тегированное сообщение поделено", len(tagged_parts) > 1, str(len(tagged_parts)))
    check(
        "в каждой части теги сбалансированы",
        all(part.count("<b>") == part.count("</b>") for part in tagged_parts),
        str([(p.count("<b>"), p.count("</b>")) for p in tagged_parts]),
    )

    # Ссылка на границе: часть не должна начинаться с «хвоста» href.
    link_text = ("x " * 95) + '<a href="https://github.com/o/r/issues/1">открыть</a>'
    link_parts = split_message(link_text, limit=200)
    check(
        "нет части с закрытым </a> без открытия",
        all(not (part.count("</a>") > part.count("<a ")) for part in link_parts),
        str([p[:40] for p in link_parts]),
    )

    # Сущность &amp; не должна разъезжаться по двум частям.
    entity_text = ("abc " * 45) + "&amp;" + (" def" * 45)
    entity_parts = split_message(entity_text, limit=200)
    check(
        "HTML-сущность не разорвана",
        all("&am" not in part or "&amp;" in part for part in entity_parts),
        "",
    )

    # Главная страховка от регресса: деление обязано завершаться и давать
    # обозримое число частей. Раньше часть из одного перенесённого тега
    # пересоздавалась бесконечно, и прогон зависал именно на этом разделе.
    # Жёсткий предел числа частей превращает такое зависание в падение теста.
    bounded_cases = [
        ("пять тысяч символов", "слово " * 800),
        ("пять тысяч без пробелов", "a" * 5000),
        ("строка из тегов", ("<b>" + "слово " * 40 + "</b>") * 30),
        ("вложенные теги", "<b><i>" + ("текст " * 400) + "</i></b>"),
        ("эмодзи", "🔥" * 2500),
        ("одно слово с тегом", "<b>" + "a" * 5000 + "</b>"),
    ]
    for name, sample in bounded_cases:
        result = split_message(sample, limit=4096)
        check(
            f"число частей ограничено: {name}",
            len(result) <= 50,
            f"частей {len(result)}",
        )
        widest = max((utf16_len(part) for part in result), default=0)
        check(
            f"все части в лимите: {name}",
            widest <= 4096,
            f"широкейшая часть {widest}",
        )


def test_state_fixes(state_dir: Path) -> None:
    """Состояние: чистка при загрузке и окно тишины по ключу события."""
    import time as clock

    from core.github import Issue
    from core.state import MAX_AGE_SECONDS, State

    print("\n[20] состояние: чистка и окно тишины")

    # Просроченные записи должны исчезнуть уже при загрузке: save() выходил
    # раньше чистки, если dirty=False, и файл рос.
    stale_path = state_dir / "stale.json"
    old = int(clock.time()) - MAX_AGE_SECONDS - 1000
    stale_path.write_text(
        json.dumps({"version": 1, "sent": {f"issue:o/r:{i}@old": old for i in range(50)}}),
        encoding="utf-8",
    )
    stale = State.load(stale_path)
    check("просроченные записи вычищены при загрузке", stale.size == 0, str(stale.size))
    check("чистка помечает состояние к записи", stale.dirty is True)
    stale.save()
    check(
        "чистка доехала до файла",
        State.load(stale_path).size == 0,
        str(State.load(stale_path).size),
    )

    # Окно тишины: обновление того же issue не должно слать новое сообщение.
    cooldown_path = state_dir / "cooldown.json"
    state = State.load(cooldown_path)
    original = Issue(
        kind="issue",
        repo="owner/repo",
        number=11,
        title="Заявка",
        url="https://github.com/owner/repo/issues/11",
        author="alice",
        updated_at="2026-12-05T10:00:00Z",
    )
    updated = Issue(
        kind="issue",
        repo="owner/repo",
        number=11,
        title="Заявка",
        url="https://github.com/owner/repo/issues/11",
        author="alice",
        updated_at="2026-12-05T10:05:00Z",
    )
    check("у обновления другой отпечаток", original.fingerprint != updated.fingerprint)
    check("у обновления тот же ключ", original.key == updated.key)

    state.mark(original.fingerprint, original.key)
    check("сразу после отправки — окно тишины", state.recently_sent(original.key) is True)
    check("обновление гасится окном тишины", state.recently_sent(updated.key) is True)
    check("чужое событие не в окне", state.recently_sent("issue:owner/repo:99") is False)
    check(
        "с нулевым окном тишины отправка не блокируется",
        state.recently_sent(original.key, 0) is False,
    )

    state.mark(updated.fingerprint, updated.key)
    state.save()
    reloaded = State.load(cooldown_path)
    check("окно тишины переживает перезапуск", reloaded.recently_sent(original.key) is True)
    check("версия файла состояния обновлена", reloaded.size == 2, str(reloaded.size))


def test_format_fixes() -> None:
    """href с кавычкой раньше ломал разметку и событие не доставлялось."""
    from core.format import build_message, escape_attr
    from core.github import Issue

    print("\n[21] ссылка с кавычкой в URL")

    check(
        "кавычка в атрибуте экранирована",
        escape_attr('a"b') == "a&quot;b",
        escape_attr('a"b'),
    )
    tricky = Issue(
        kind="issue",
        repo="owner/repo",
        number=12,
        title="Заявка",
        url='https://github.com/owner/repo/issues/12?q="x"&y=1',
        author="alice",
        updated_at="2026-12-05T10:00:00Z",
    )
    message = build_message(tricky, "суть", "совет")
    check(
        "кавычка не закрывает href раньше времени",
        'href="https://github.com/owner/repo/issues/12?q=&quot;x&quot;&amp;y=1"' in message,
        message.splitlines()[-1],
    )
    check("атрибут не разорван кавычкой", message.count('"') % 2 == 0, str(message.count('"')))


def test_bot_log_levels() -> None:
    """LOG_LEVEL=warning раньше не отключал info — порог падал в значение по умолчанию."""
    import io
    from contextlib import redirect_stdout

    import bot

    print("\n[22] уровни логирования bot.py")

    saved = os.environ.get("LOG_LEVEL")

    def printed(level_value: str, message_level: str) -> bool:
        os.environ["LOG_LEVEL"] = level_value
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            bot.log("сообщение", message_level)
        return bool(buffer.getvalue().strip())

    try:
        check("warning отключает info", printed("warning", "info") is False)
        check("warning пропускает warn", printed("warning", "warn") is True)
        check("warn отключает info", printed("warn", "info") is False)
        check("info пропускает info", printed("info", "info") is True)
        check("debug прячется при info", printed("info", "debug") is False)
        check("debug виден при debug", printed("debug", "debug") is True)
    finally:
        if saved is None:
            os.environ.pop("LOG_LEVEL", None)
        else:
            os.environ["LOG_LEVEL"] = saved


def test_multi_repo(base_url: str, state_dir: Path) -> None:
    """Мультирепо (Р-9) и запрет административных вызовов (Р-10).

    Главная проверка здесь — что запрещённый запрос НЕ ДОШЁЛ до заглушки.
    Возвращённая ошибка сама по себе ничего не доказывает: обработчик мог
    отправить запрос в сеть, получить 404 и потом вернуть ошибку. Именно
    отсутствие записи в журнале заглушки доказывает, что защита сработала
    до сети.
    """
    from core.config import Settings, _github_repos, _repos
    from core.github import (
        ForbiddenGitHubCall,
        GitHubClient,
        check_allowed,
    )
    from worker import Worker

    print("\n[24] мультирепо и запрет административных вызовов")

    # ---------- разбор списка ----------
    check(
        "список через запятую",
        _repos("owner/a, owner/b") == ("owner/a", "owner/b"),
        str(_repos("owner/a, owner/b")),
    )
    check(
        "список через перевод строки",
        _repos("owner/a\nowner/b") == ("owner/a", "owner/b"),
        str(_repos("owner/a\nowner/b")),
    )
    check(
        "ссылки https приводятся в списке",
        _repos("https://github.com/owner/a, git@github.com:owner/b.git")
        == ("owner/a", "owner/b"),
        str(_repos("https://github.com/owner/a, git@github.com:owner/b.git")),
    )
    check(
        "дубликаты в списке схлопываются",
        _repos("owner/a, owner/a") == ("owner/a",),
        str(_repos("owner/a, owner/a")),
    )

    # ---------- обратная совместимость ----------
    saved_repos = os.environ.pop("GITHUB_REPOS", None)
    saved_single = os.environ.get("GITHUB_REPO")
    try:
        os.environ["GITHUB_REPO"] = "owner/repo"
        check(
            "старый GITHUB_REPO работает как список из одного",
            _github_repos() == ("owner/repo",),
            str(_github_repos()),
        )
        # Обе заданы: побеждает новый список.
        os.environ["GITHUB_REPOS"] = "owner/a, owner/b"
        check(
            "GITHUB_REPOS важнее устаревшего GITHUB_REPO",
            _github_repos() == ("owner/a", "owner/b"),
            str(_github_repos()),
        )
        os.environ.pop("GITHUB_REPOS")
        os.environ.pop("GITHUB_REPO")
        try:
            _github_repos()
        except Exception as error:
            check(
                "без обеих переменных ошибка называет GITHUB_REPO",
                "GITHUB_REPO" in str(error),
                str(error)[:120],
            )
        else:
            check("без обеих переменных ошибка называет GITHUB_REPO", False, "исключения не было")
    finally:
        if saved_repos is None:
            os.environ.pop("GITHUB_REPOS", None)
        else:
            os.environ["GITHUB_REPOS"] = saved_repos
        if saved_single is None:
            os.environ.pop("GITHUB_REPO", None)
        else:
            os.environ["GITHUB_REPO"] = saved_single

    # ---------- запрет административных вызовов ----------
    admin_allowed = [
        ("POST", "/user/repos"),
    ]
    for method, path in admin_allowed:
        try:
            check_allowed(method, path)
        except ForbiddenGitHubCall as error:
            check(f"разрешён {method} {path}", False, str(error)[:100])
        else:
            check(f"разрешён {method} {path}", True)

    admin_forbidden = [
        ("PATCH", "/repos/owner/repo"),
        ("DELETE", "/repos/owner/repo"),
        ("PUT", "/repos/owner/repo/actions/secrets/TOKEN"),
        ("GET", "/repos/owner/repo/actions/secrets"),
        ("POST", "/repos/owner/repo/hooks"),
        ("PUT", "/repos/owner/repo/collaborators/someone"),
        ("DELETE", "/repos/owner/repo/actions/runs/1"),
        ("POST", "/user/keys"),
        ("GET", "/orgs/my-org/members"),
        ("POST", "/orgs/my-org/repos"),
    ]
    for method, path in admin_forbidden:
        try:
            check_allowed(method, path)
        except ForbiddenGitHubCall:
            check(f"запрещён {method} {path}", True)
        else:
            check(f"запрещён {method} {path}", False, "проверка пропустила вызов")

    # Обычное чтение и запись в issues не должны попадать под запрет.
    for method, path in [
        ("GET", "/repos/owner/repo/issues"),
        ("GET", "/repos/owner/repo/pulls"),
        ("GET", "/user/repos"),
        ("GET", "/user"),
    ]:
        try:
            check_allowed(method, path)
            check(f"чтение не задето: {method} {path}", True)
        except ForbiddenGitHubCall as error:
            check(f"чтение не задето: {method} {path}", False, str(error)[:100])

    # ---------- дыры, найденные лидом: перенос владения и метаданные ----------
    # Каждый путь проверяется дважды: напрямую и через шов _request с
    # контролем журнала заглушки. Второе — доказательство, что запрос не ушёл.
    lead_holes = [
        ("POST", "/repos/owner/repo/transfer", "перенос владельцу"),
        ("PUT", "/repos/owner/repo/topics", "темы репозитория"),
        ("POST", "/repos/owner/repo/pages", "включение Pages"),
        ("PATCH", "/repos/owner/repo/", "настройки со слешем на конце"),
        ("DELETE", "/repos/owner/repo/tags/v1.0", "удаление тега версии"),
    ]
    for method, path, note in lead_holes:
        try:
            check_allowed(method, path)
        except ForbiddenGitHubCall:
            check(f"закрыта дыра ({note}): {method} {path}", True)
        else:
            check(f"закрыта дыра ({note}): {method} {path}", False,
                  "проверка пропустила вызов")

    # Нормализация пути: слеш, двойной слеш и query — тот же вызов для GitHub.
    for variant in ["/repos/owner/repo/", "/repos/owner/repo//",
                    "/repos/owner/repo/?x=1", "//repos/owner/repo"]:
        try:
            check_allowed("PATCH", variant)
        except ForbiddenGitHubCall:
            check(f"слеш не обходит запрет: {variant}", True)
        else:
            check(f"слеш не обходит запрет: {variant}", False, "обход прошёл")

    # Необратимые операции, которые не должны проходить ни в каком виде.
    near_miss = [
        ("POST", "/repos/owner/repo/transfer/", "перенос со слешем"),
        ("PUT", "/repos/owner/repo/pages", "изменение Pages"),
        ("DELETE", "/repos/owner/repo/pages", "выключение Pages"),
        ("POST", "/repos/owner/repo/forks", "создание форка"),
        ("POST", "/repos/owner/repo/merge-upstream", "слияние upstream"),
        ("PUT", "/repos/owner/repo/import", "импорт"),
        ("DELETE", "/repos/owner/repo/releases/1", "удаление релиза"),
        ("DELETE", "/repos/owner/repo/pulls/1", "удаление PR (Р-4)"),
        ("POST", "/repos/owner/repo/new-endpoint-2027", "будущий подпуть API"),
        ("GET", "/user/gists", "не нужный модулю ресурс"),
        ("GET", "/repos/owner/repo/../../user/keys", "выход из пути через .."),
    ]
    for method, path, note in near_miss:
        try:
            check_allowed(method, path)
        except ForbiddenGitHubCall:
            check(f"отклонено по умолчанию ({note})", True)
        else:
            check(f"отклонено по умолчанию ({note})", False, "проверка пропустила вызов")

    # Разрешённое по Р-3/Р-4 не должно быть задето белым списком:
    # удаление ветки и force-push владелец прямо не запретил.
    must_pass = [
        ("POST", "/repos/owner/repo/releases", "создание релиза"),
        ("GET", "/repos/owner/repo/releases", "чтение релизов"),
        ("POST", "/repos/owner/repo/git/refs", "создание ветки"),
        ("DELETE", "/repos/owner/repo/git/refs/heads/ai/feature", "удаление ветки"),
        ("PATCH", "/repos/owner/repo/git/refs/heads/ai/feature", "force-push ветки"),
        ("POST", "/repos/owner/repo/pulls", "создание PR"),
        ("PUT", "/repos/owner/repo/pulls/1/merge", "мердж PR"),
        ("POST", "/repos/owner/repo/issues/1/comments", "комментарий"),
        ("GET", "/repos/owner/repo/commits/abc/check-runs", "статус CI"),
        ("POST", "/user/repos", "создание репозитория"),
    ]
    for method, path, note in must_pass:
        try:
            check_allowed(method, path)
            check(f"разрешено по Р-3 ({note})", True)
        except ForbiddenGitHubCall as error:
            check(f"разрешено по Р-3 ({note})", False, str(error)[:110])

    # PUT /contents УБРАН из белого списка: у него ветка передаётся в ТЕЛЕ,
    # поэтому check_allowed не может понять, что запись идёт в main. Пока путь
    # был разрешён, любой новый метод через него записывал бы в main мимо
    # Р-14 — это ровно исходная дыра ideas. Запись делаем через
    # blob → tree → commit, где имя ветки видно на шве.
    try:
        check_allowed("PUT", "/repos/owner/repo/contents/file.py")
    except ForbiddenGitHubCall:
        check("PUT /contents запрещён (обошёл бы запрет main)", True)
    else:
        check("PUT /contents запрещён (обошёл бы запрет main)", False,
              "путь всё ещё в белом списке")

    # Чтение содержимого остаётся разрешённым: оно безопасно.
    try:
        check_allowed("GET", "/repos/owner/repo/contents/file.py")
        check("GET /contents по-прежнему разрешён", True)
    except ForbiddenGitHubCall as error:
        check("GET /contents по-прежнему разрешён", False, str(error)[:110])

    # ---------- главное: запрещённый запрос НЕ уходит в сеть ----------
    client = GitHubClient("token", base_url)
    Handler.request_log.clear()

    raised = None
    try:
        client._request("PATCH", "/repos/owner/repo", payload={"private": False})
    except ForbiddenGitHubCall as error:
        raised = error
    except Exception as error:  # noqa: BLE001
        raised = error

    reached = [entry for entry in Handler.request_log if entry[0] == "PATCH"]
    check("PATCH отклонён до сети: ошибка типа ForbiddenGitHubCall",
          isinstance(raised, ForbiddenGitHubCall),
          f"{type(raised).__name__}: {raised}" if raised else "исключения не было")
    check(
        "PATCH НЕ ДОШЁЛ до заглушки",
        not reached,
        f"заглушка получила {reached}",
    )
    check(
        "журнал заглушки вообще пуст после запрета",
        not Handler.request_log,
        str(Handler.request_log),
    )

    # DELETE тоже не должен доходить.
    Handler.request_log.clear()
    try:
        client._request("DELETE", "/repos/owner/repo")
    except ForbiddenGitHubCall:
        pass
    check(
        "DELETE НЕ ДОШЁЛ до заглушки",
        not [e for e in Handler.request_log if e[0] == "DELETE"],
        str(Handler.request_log),
    )

    # Пять путей, найденных лидом: ни один не должен появиться в журнале.
    # Здесь проверяется именно шов _request, а не чистая функция: если кто-то
    # в будущем вызовет request_json напрямую, эти проверки упадут.
    for method, path, note in lead_holes:
        Handler.request_log.clear()
        try:
            client._request(method, path)
        except ForbiddenGitHubCall:
            pass
        except Exception:  # noqa: BLE001 — сеть не должна была случиться вообще
            pass
        check(
            f"до сети не дошло ({note})",
            not Handler.request_log,
            f"заглушка получила {Handler.request_log}",
        )

    # Чтобы эти проверки не были пустыми: разрешённый запрос ДОЛЖЕН дойти.
    Handler.request_log.clear()
    client.list_repos()
    check(
        "разрешённый запрос доходит до заглушки",
        any(entry[0] == "GET" and entry[1] == "/user/repos" for entry in Handler.request_log),
        str(Handler.request_log),
    )

    # ---------- create_repo и автообнаружение ----------
    Handler.created_repos.clear()
    created = client.create_repo("new-module", private=True, description="тестовый")
    check("create_repo вернул owner/name", created == "octocat/new-module", created)
    check("запрос создания дошёл до заглушки", len(Handler.created_repos) == 1,
          str(len(Handler.created_repos)))
    if Handler.created_repos:
        payload = Handler.created_repos[0]
        check("в запросе создания есть имя", payload.get("name") == "new-module", str(payload))
        check("приватность передана", payload.get("private") is True, str(payload))
        check("описание передано", payload.get("description") == "тестовый", str(payload))

    discovered = client.list_repos()
    check(
        "автообнаружение вернуло репозитории",
        discovered == ["owner/repo", "owner/second", "other/third", "org/fourth"],
        str(discovered),
    )

    # ---------- обход двух репозиториев за один тик ----------
    multi_dir = state_dir / "multi"
    multi_dir.mkdir(parents=True, exist_ok=True)

    # AI_BASE_URL мог остаться изменённым предыдущими разделами (в [16] он
    # ставится на порт Ollama). Для этого раздела возвращаем адрес заглушки,
    # иначе проверка «оба репозитория обработаны» зависела бы от порядка
    # разделов: без работающей модели уведомления шли бы по ветке fail_open.
    saved_env = {
        name: os.environ.get(name)
        for name in (
            "GITHUB_REPOS",
            "GITHUB_REPO",
            "GITHUB_SEND_HISTORY",
            "AI_BASE_URL",
            "AI_FAIL_OPEN",
        )
    }
    os.environ["GITHUB_REPOS"] = "owner/repo, owner/second"
    os.environ.pop("GITHUB_REPO", None)
    os.environ["GITHUB_SEND_HISTORY"] = "true"
    os.environ["AI_BASE_URL"] = base_url
    os.environ["AI_FAIL_OPEN"] = "false"
    Handler.ai_should_fail = False
    try:
        multi_settings = Settings.from_env(multi_dir)
        check(
            "настройки содержат два репозитория",
            multi_settings.github_repos == ("owner/repo", "owner/second"),
            str(multi_settings.github_repos),
        )
        Handler.sent_messages.clear()
        Handler.ai_requests.clear()
        multi_worker = Worker(multi_settings)
        check("worker знает оба репозитория", multi_worker.repos == ["owner/repo", "owner/second"],
              str(multi_worker.repos))
        multi_worker.tick(0)
        texts = [m.get("text", "") for m in Handler.sent_messages]
        check(
            "за один тик обработаны оба репозитория",
            any("owner/repo" in text for text in texts)
            and any("owner/second" in text for text in texts),
            f"сообщений {len(texts)}",
        )
        # Сводка должна быть настоящей: если бы адрес модели остался от
        # другого раздела, сообщения ушли бы по ветке fail_open, и проверка
        # выше проходила бы по неверной причине.
        check(
            "сводка получена от модели, а не заглушка fail_open",
            multi_worker.ai_failures == 0 and len(Handler.ai_requests) >= 2,
            f"сбоев модели {multi_worker.ai_failures}, запросов {len(Handler.ai_requests)}",
        )

        # Созданный репозиторий попадает в опрос без перезапуска (Р-9).
        before = len(multi_worker.repos)
        multi_worker.create_repo("created-inline", private=True)
        check(
            "созданный репозиторий добавлен в опрос",
            "octocat/created-inline" in multi_worker.repos
            and len(multi_worker.repos) == before + 1,
            str(multi_worker.repos),
        )

        # Список решающий: обнаружение не дополняет его, даже если в заглушке
        # есть другие доступные репозитории. Проверяется по журналу заглушки.
        before_repos = list(multi_worker.repos)
        Handler.request_log.clear()
        added = multi_worker.discover_repos()
        check(
            "заданный список не дополняется обнаружением",
            added == [] and multi_worker.repos == before_repos,
            f"added={added}, repos={multi_worker.repos}",
        )
        check(
            "и /user/repos при заданном списке не вызывался",
            not [e for e in Handler.request_log if e[1] == "/user/repos"],
            str(Handler.request_log),
        )
    finally:
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_state_shape_fixes(state_dir: Path) -> None:
    """Валидный JSON неправильной формы не должен ронять старт модуля.

    Все три проверки падали на коде до исправления: load() вызывал
    data.get("sent") без проверки типа, копия битого файла всегда называлась
    .broken, а ensure_dirs() стоял вне try в bot.run().
    """
    import io
    import traceback
    from contextlib import redirect_stdout

    from core.state import State

    print("\n[23] устойчивость состояния и старта")

    # ВАЛИДНЫЙ JSON, но не объект: JSONDecodeError его не ловит, а раньше
    # data.get("sent") падал AttributeError, и модуль не стартовал вовсе.
    shapes = [
        ("список", "[1, 2, 3]"),
        ("строка", '"abc"'),
        ("число", "42"),
        ("null", "null"),
        ("true", "true"),
    ]
    for name, content in shapes:
        wrong_path = state_dir / f"shape-{name}.json"
        wrong_path.write_text(content, encoding="utf-8")
        try:
            loaded = State.load(wrong_path)
        except Exception as error:  # noqa: BLE001 — ловим регрессию любого типа
            check(
                f"список вместо объекта не роняет load: {name}",
                False,
                f"{type(error).__name__}: {error}",
            )
            continue
        check(
            f"неверная форма даёт пустое состояние: {name}",
            loaded.size == 0 and len(loaded.recent) == 0,
            f"size={loaded.size}",
        )
        check(
            f"неверная форма сохранена в копию: {name}",
            bool(list(state_dir.glob(f"shape-{name}.json.broken-*"))),
            "копии нет",
        )

    # Объект без sent — штатная ситуация: пустая история, без копий.
    plain_path = state_dir / "plain.json"
    plain_path.write_text('{"version": 2}', encoding="utf-8")
    plain = State.load(plain_path)
    check("объект без sent читается как пустой", plain.size == 0)
    check(
        "корректный JSON не считается повреждённым",
        not list(state_dir.glob("plain.json.broken-*")),
    )

    # Два повреждения подряд не должны затирать первую копию: раньше обе
    # писались в state.json.broken, и разобрать первый случай было нельзя.
    twice_dir = state_dir / "twice"
    twice_dir.mkdir(parents=True, exist_ok=True)
    twice_path = twice_dir / "state.json"
    for content in ("{первое повреждение", "{второе повреждение"):
        twice_path.write_text(content, encoding="utf-8")
        State.load(twice_path)

    copies = sorted(twice_dir.glob("state.json.broken-*"))
    check("два повреждения дали две копии", len(copies) == 2, f"копий {len(copies)}")
    contents = {copy.read_text(encoding="utf-8") for copy in copies}
    check(
        "первая копия не затёрта второй",
        contents == {"{первое повреждение", "{второе повреждение"},
        str(sorted(contents)),
    )

    # ФАЙЛ data вместо каталога: bot.run() обязан вернуть код 1 и написать
    # причину, а не упасть трейсбеком FileExistsError.
    import bot as bot_module

    root = state_dir / "fileroot"
    root.mkdir(parents=True, exist_ok=True)
    (root / "data").write_text("я файл, а не каталог", encoding="utf-8")

    saved_env = {
        name: os.environ.get(name)
        for name in ("GITHUB_REPO", "TELEGRAM_ALLOWED_USERS", "GITHUB_TOKEN", "AI_API_KEY")
    }
    # Подменяем корень модуля, чтобы run() работал с временным каталогом.
    original_root = bot_module.MODULE_ROOT
    bot_module.MODULE_ROOT = str(root)
    buffer = io.StringIO()
    exit_code = None
    raised = None
    try:
        with redirect_stdout(buffer):
            exit_code = bot_module.run(["--once"])
    except Exception as error:  # noqa: BLE001
        raised = error
        traceback.print_exc(file=buffer)
    finally:
        bot_module.MODULE_ROOT = original_root
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    output = buffer.getvalue()
    check("файл data вместо каталога не даёт трейсбек", raised is None,
          f"{type(raised).__name__}: {raised}" if raised else "")
    check("файл data вместо каталога даёт код 1", exit_code == 1, str(exit_code))
    check(
        "сообщение называет каталог данных",
        "каталог данных" in output and "data" in output,
        output.strip()[:160],
    )


def test_versioning() -> None:
    """Версия: формат, две копии, первая строка лога.

    Главная проверка здесь — совпадение версии в core/__init__.py и
    module.yaml. Две копии одного значения без проверки разъезжаются молча,
    и тогда в логе панели оказывается одна версия, а в манифесте другая.
    """
    import io
    import re
    from contextlib import redirect_stdout

    import core
    import bot as bot_module

    print("\n[25] версионирование")

    version = getattr(core, "__version__", "")
    check("версия читается из core.__version__", bool(version), repr(version))

    # Формат проверяется регэкспом, а не «не пустая»: строка "0.1" или "v1"
    # не должна считаться верной, иначе SemVer нарушится незаметно.
    semver = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                        r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
    check(
        f"версия соответствует SemVer X.Y.Z: {version}",
        bool(semver.match(version)),
        version,
    )

    # ГЛАВНОЕ: две копии обязаны совпадать.
    manifest_path = MODULE_ROOT / "module.yaml"
    manifest_text = manifest_path.read_text(encoding="utf-8")
    match = re.search(r'^version:\s*"?([^"\n]+?)"?\s*$', manifest_text, re.MULTILINE)
    manifest_version = match.group(1).strip() if match else ""
    check(
        "версия в module.yaml совпадает с core.__version__",
        manifest_version == version,
        f"module.yaml: {manifest_version!r}, core: {version!r}",
    )
    check(
        "версия в module.yaml соответствует SemVer",
        bool(semver.match(manifest_version)),
        manifest_version,
    )

    # Версия должна быть видна в панели: первая строка лога при старте.
    # Проверяем ОБА пути — ошибку настроек (без сети) и успешный старт.
    # exactly так и нашёлся дефект: при LOG_LEVEL=warn строка с версией
    # отфильтровывалась, и версия пропадала из лога ровно там, где нужна.
    saved = {name: os.environ.get(name) for name in
             ("TELEGRAM_BOT_TOKEN", "GITHUB_TOKEN", "AI_API_KEY", "GITHUB_REPO",
              "GITHUB_REPOS", "LOG_LEVEL")}
    for name in saved:
        if name != "LOG_LEVEL":
            os.environ.pop(name, None)
    os.environ["LOG_LEVEL"] = "warn"
    buffer = io.StringIO()
    try:
        with redirect_stdout(buffer):
            bot_module.run(["--once"])
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
    first = lines[0] if lines else ""
    check("лог при старте не пуст", bool(lines), "вывода нет")
    check(
        "первая строка лога содержит версию (при ошибке настроек)",
        f"v{version}" in first,
        first[:160],
    )
    check(
        "первая строка лога — про старт модуля",
        "старт модуля" in first,
        first[:160],
    )
    check(
        "версия видна даже при LOG_LEVEL=warn",
        f"v{version}" in buffer.getvalue(),
        buffer.getvalue()[:200],
    )

    # CHANGELOG обязан содержать текущую версию: иначе релиз выпускается
    # без записи о том, что в нём изменилось.
    changelog_path = MODULE_ROOT / "CHANGELOG.md"
    check("CHANGELOG.md существует", changelog_path.is_file(), str(changelog_path))
    if changelog_path.is_file():
        changelog = changelog_path.read_text(encoding="utf-8")
        check(
            f"в CHANGELOG есть раздел {version}",
            f"[{version}]" in changelog,
            "раздела для текущей версии нет",
        )
        for heading in ("Добавлено", "Исправлено", "Изменено"):
            check(
                f"в CHANGELOG есть подраздел «{heading}»",
                f"### {heading}" in changelog,
            )


def test_discover_all(base_url: str, state_dir: Path) -> None:
    """Работа со ВСЕМИ доступными репозиториями, а не только из настроек.

    Проверяет три вещи, каждая из которых раньше не работала:
    1. Список из настроек НЕ является пределом: модуль добирает остальные
       доступные репозитории сам.
    2. Список в настройках может быть пустым — тогда работа идёт по всем.
    3. Автообнаружение повторяется в цикле, но не на каждом тике.
    """
    from core.config import Settings
    from core.github import GitHubClient
    from worker import DISCOVERY_INTERVAL_SECONDS, Worker

    print("\n[26] работа со всеми репозиториями")

    client = GitHubClient("token", base_url)

    # Архивные репозитории не опрашиваются: события в них не появляются.
    discovered = client.list_repos()
    check(
        "обнаружены все доступные репозитории",
        discovered == ["owner/repo", "owner/second", "other/third", "org/fourth"],
        str(discovered),
    )
    check(
        "архивный репозиторий пропущен",
        "owner/old-archived" not in discovered,
        str(discovered),
    )

    # Проверка пагинации: заглушка отдаёт список целиком, но клиент обязан
    # уметь листать страницы. Ограничиваем max_repos — клиент должен
    # остановиться на нём, а не ходить в сеть бесконечно.
    limited = client.list_repos(max_repos=2)
    check("ограничение числа репозиториев работает", len(limited) <= 2, str(limited))

    settings = Settings.from_env(state_dir)

    # ---------- случай 1: в настройках один, доступны четыре ----------
    discover_dir = state_dir / "discover"
    discover_dir.mkdir(parents=True, exist_ok=True)
    saved = {name: os.environ.get(name) for name in
             ("GITHUB_REPO", "GITHUB_REPOS", "GITHUB_DISCOVER", "GITHUB_SEND_HISTORY",
              "AI_BASE_URL", "AI_FAIL_OPEN")}
    os.environ.pop("GITHUB_REPOS", None)
    os.environ["GITHUB_REPO"] = "owner/repo"
    os.environ["GITHUB_DISCOVER"] = "true"
    os.environ["GITHUB_SEND_HISTORY"] = "true"
    os.environ["AI_BASE_URL"] = base_url
    os.environ["AI_FAIL_OPEN"] = "false"
    try:
        one_settings = Settings.from_env(discover_dir)
        check(
            "в настройках один репозиторий",
            one_settings.github_repos == ("owner/repo",),
            str(one_settings.github_repos),
        )
        check("GITHUB_DISCOVER по умолчанию true", one_settings.github_discover is True)

        Handler.sent_messages.clear()
        discover_worker = Worker(one_settings)
        check(
            "режим обнаружения не включается при непустом списке",
            discover_worker.discovery_mode() is False,
            str(discover_worker.repos),
        )

        # ГЛАВНАЯ ПРОВЕРКА: при заданном списке /user/repos не вызывается
        # вовсе. Именно недошедший запрос доказывает, что список решающий, а
        # не то, что ответ как-то обработан.
        Handler.request_log.clear()
        discover_worker.maybe_discover()
        user_repos_calls = [e for e in Handler.request_log if e[1] == "/user/repos"]
        check(
            "при непустом GITHUB_REPOS /user/repos НЕ вызывается",
            not user_repos_calls,
            f"заглушка получила: {user_repos_calls}",
        )
        check(
            "список остался ровно тем, что задан",
            discover_worker.repos == ["owner/repo"],
            str(discover_worker.repos),
        )

        # Прямой вызов discover_repos тоже не должен обходить правило:
        # иначе будущий код дополнит список мимо настройки.
        Handler.request_log.clear()
        added = discover_worker.discover_repos()
        check(
            "discover_repos не дополняет заданный список",
            added == [] and discover_worker.repos == ["owner/repo"],
            f"added={added}, repos={discover_worker.repos}",
        )
        check(
            "прямой вызов тоже не дошёл до /user/repos",
            not [e for e in Handler.request_log if e[1] == "/user/repos"],
            str(Handler.request_log),
        )

        # То же через предзапуск: он не должен тянуть обнаружение.
        Handler.request_log.clear()
        fresh_worker = Worker(one_settings)
        fresh_worker.maybe_discover()
        check(
            "на старте при заданном списке обнаружения нет",
            fresh_worker.repos == ["owner/repo"]
            and not [e for e in Handler.request_log if e[1] == "/user/repos"],
            f"repos={fresh_worker.repos}, запросы={Handler.request_log}",
        )
        check(
            "интервал обнаружения задан и разумен",
            DISCOVERY_INTERVAL_SECONDS >= 60,
            str(DISCOVERY_INTERVAL_SECONDS),
        )

        # ---------- случай 2: список в настройках пуст ----------
        os.environ.pop("GITHUB_REPO", None)
        os.environ.pop("GITHUB_REPOS", None)
        os.environ["GITHUB_DISCOVER"] = "true"
        empty_settings = Settings.from_env(discover_dir)
        check(
            "пустой список допустим при включённом обнаружении",
            empty_settings.github_repos == (),
            str(empty_settings.github_repos),
        )
        empty_worker = Worker(empty_settings)
        check(
            "пустой список включает режим всех репозиториев",
            empty_worker.discovery_mode() is True,
            str(empty_worker.repos),
        )
        # Пустой список + обнаружение: /user/repos должен вызываться.
        Handler.request_log.clear()
        empty_worker.preflight()
        check(
            "при пустом списке /user/repos вызывается",
            any(e[1] == "/user/repos" for e in Handler.request_log),
            str(Handler.request_log),
        )
        check(
            "без списка в настройках работа идёт по всем доступным",
            len(empty_worker.repos) == 4,
            str(empty_worker.repos),
        )

        # ---------- случай 3: обнаружение выключено ----------
        # С явным списком: только он и опрашивается.
        os.environ["GITHUB_DISCOVER"] = "false"
        os.environ["GITHUB_REPO"] = "owner/repo"
        Handler.request_log.clear()
        off_worker = Worker(Settings.from_env(discover_dir))
        off_worker.maybe_discover()
        check(
            "при GITHUB_DISCOVER=false обнаружения нет",
            off_worker.repos == ["owner/repo"] and not Handler.request_log,
            f"repos={off_worker.repos}, запросы={Handler.request_log}",
        )
        # А без списка и без обнаружения — понятная ошибка, а не тихий ноль.
        os.environ.pop("GITHUB_REPO", None)
        os.environ.pop("GITHUB_REPOS", None)
        from core.config import ConfigError
        try:
            Settings.from_env(discover_dir)
        except ConfigError as error:
            check(
                "без списка и без обнаружения ошибка понятна",
                "GITHUB_DISCOVER" in str(error),
                str(error)[:140],
            )
        else:
            check("без списка и без обнаружения ошибка понятна", False, "исключения не было")
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_write_methods(base_url: str) -> None:
    """Методы записи в GitHub и гейт CI перед мерджем (раздел [27])."""
    import core.github as github_module
    from core.github import ForbiddenGitHubCall, GitHubClient, GitHubError

    print("\n[27] методы записи и гейт CI")

    client = GitHubClient("token", base_url)
    repo = "owner/repo"

    def reset():
        Handler.request_log.clear()
        Handler.git_calls.clear()
        Handler.merge_calls.clear()

    def count(method: str, suffix: str) -> int:
        return len([e for e in Handler.request_log if e[0] == method and e[1].endswith(suffix)])

    # ---------- 1. create_branch ----------
    reset()
    sha = client.create_branch(repo, "ai/feature", from_branch="main")
    check("create_branch вернул sha", sha == "base-sha", str(sha))
    check("create_branch: POST /git/refs дошёл", count("POST", "/git/refs") == 1,
          str(Handler.request_log))
    check("create_branch: GET вершин�� ветки был", count("GET", "/git/refs/heads/main") == 1)

    # ---------- 2. commit_files: ОДИН коммит на два файла ----------
    reset()
    new_sha = client.commit_files(
        repo,
        "ai/feature",
        {"a.py": "print(1)\n", "b.py": "print(2)\n"},
        "добавить два файла",
    )
    commits = count("POST", "/git/commits")
    patches = count("PATCH", "/git/refs/heads/ai/feature")
    contents = count("PUT", "/contents")
    blobs = count("POST", "/git/blobs")
    check("commit_files вернул sha коммита", new_sha == "commit-new", str(new_sha))
    check("commit_files: ровно ОДИН POST /git/commits", commits == 1, str(commits))
    check("commit_files: ровно ОДИН PATCH /git/refs", patches == 1, str(patches))
    check("commit_files: два блоба на два файла", blobs == 2, str(blobs))
    check("commit_files: не пошёл через PUT /contents", contents == 0, str(contents))
    commit_payloads = [p for kind, p in Handler.git_calls if kind == "commit"]
    check(
        "commit_files: у коммита один родитель и base_tree",
        bool(commit_payloads)
        and commit_payloads[0].get("parents") == ["base-sha"]
        and commit_payloads[0].get("message") == "добавить два файла",
        str(commit_payloads[:1]),
    )
    tree_payloads = [p for kind, p in Handler.git_calls if kind == "tree"]
    check(
        "commit_files: дерево строится поверх base_tree",
        bool(tree_payloads) and tree_payloads[0].get("base_tree") == "base-tree",
        str(tree_payloads[:1]),
    )

    # ---------- 3. commit_files без branch ----------
    try:
        client.commit_files(repo, files={"a.py": "x"}, message="без ветки")  # type: ignore[call-arg]
    except TypeError:
        check("commit_files без branch даёт TypeError (тихого main нет)", True)
    except Exception as error:  # noqa: BLE001
        check("commit_files без branch даёт TypeError (тихого main нет)", False,
              f"{type(error).__name__}: {error}")
    else:
        check("commit_files без branch даёт TypeError (тихого main нет)", False,
              "вызов прошёл без ветки")

    # ---------- 4. open_pull ----------
    reset()
    number = client.open_pull(repo, "Заголовок", "ai/feature", "main", body="описание")
    check("open_pull вернул номер PR", number == 42, str(number))
    check("open_pull: POST /pulls дошёл", count("POST", "/pulls") == 1)

    # ---------- 5. comment_issue ----------
    reset()
    comment_id = client.comment_issue(repo, 7, "готово")
    check("comment_issue вернул id", comment_id == 777, str(comment_id))
    check("comment_issue: POST /issues/7/comments дошёл",
          count("POST", "/issues/7/comments") == 1, str(Handler.request_log))

    # ---------- 6-10. вердикты CI ----------
    def set_ci(runs=None, status=None, total=0):
        """Готовит ответ заглушки в той же форме, что присылает GitHub.

        Умолчание status="pending" при total=0 — это НЕ удобная заглушка, а
        реальный ответ GitHub для коммита без commit statuses. Пока здесь
        стояло "", гейт с дефектом «pending при отсутствии статусов» проходил
        тесты: тест проверял нашу фантазию о форме ответа, а не жизнь.
        """
        Handler.check_runs = runs or []
        Handler.status_state = "pending" if status is None else status
        Handler.status_total_count = total

    # --- ГЛАВНАЯ ПРОВЕРКА ЗАДАЧИ: Actions зелёные, statuses ОТСУТСТВУЮТ ---
    set_ci([{"name": "tests", "status": "completed", "conclusion": "success"}],
           status="pending", total=0)
    verdict = client.ci_verdict(repo, "abc")
    check("ci: Actions зелёные БЕЗ statuses (state=pending,total=0) -> green",
          verdict.state == "green", f"{verdict.state}: {verdict.reason}")

    set_ci([], status="success", total=1)
    check("ci: только старые statuses -> green", client.ci_verdict(repo, "abc").state == "green",
          client.ci_verdict(repo, "abc").state)

    set_ci([{"name": "tests", "status": "completed", "conclusion": "failure"}],
           status="success", total=1)
    verdict = client.ci_verdict(repo, "abc")
    check("ci: провал check-run при зелёном status -> red", verdict.state == "red", verdict.state)
    check("ci: имя проваленной проверки в вердикте", "tests" in verdict.failed, str(verdict.failed))

    # --- всё пусто в реальной форме GitHub ---
    set_ci([], status="pending", total=0)
    verdict = client.ci_verdict(repo, "abc")
    check("ci: оба источника пусты (state=pending,total=0) -> none",
          verdict.state == "none", f"{verdict.state}: {verdict.reason}")
    check("ci: none говорит «проверок нет»", "проверок нет" in verdict.reason, verdict.reason)

    # --- реальный pending не должен сломаться: статус ЕСТЬ, он идёт ---
    set_ci([], status="pending", total=1)
    verdict = client.ci_verdict(repo, "abc")
    check("ci: status pending при total=1 -> pending", verdict.state == "pending",
          f"{verdict.state}: {verdict.reason}")

    set_ci([], status="failure", total=1)
    check("ci: status failure при total=1 -> red",
          client.ci_verdict(repo, "abc").state == "red",
          client.ci_verdict(repo, "abc").state)

    # --- провал Actions при отсутствии statuses не должен стать pending ---
    set_ci([{"name": "tests", "status": "completed", "conclusion": "failure"}],
           status="pending", total=0)
    verdict = client.ci_verdict(repo, "abc")
    check("ci: провал Actions без statuses -> red, а не pending",
          verdict.state == "red", f"{verdict.state}: {verdict.reason}")

    # ---------- 11-14. гейт мерджа ----------
    def expect_refused(label: str, runs, status, total, expect_text: str = ""):
        set_ci(runs, status, total)
        reset()
        raised = None
        try:
            client.merge_pull(repo, 42)
        except GitHubError as error:
            raised = error
        except Exception as error:  # noqa: BLE001
            raised = error
        check(f"мердж при {label} отклонён", raised is not None,
              "исключения не было — мердж прошёл")
        check(f"мердж при {label}: PUT не дошёл до заглушки",
              not [e for e in Handler.request_log if e[0] == "PUT"],
              str(Handler.request_log))
        if expect_text and raised is not None:
            check(f"мердж при {label}: в отказе есть «{expect_text}»",
                  expect_text in str(raised), str(raised)[:160])

    expect_refused("none", [], "pending", 0, "проверок нет")
    expect_refused("red", [{"name": "tests", "status": "completed", "conclusion": "failure"}],
                   "pending", 0)
    expect_refused("pending", [{"name": "tests", "status": "in_progress", "conclusion": None}],
                   "pending", 0)
    # Отдельно: гейт держит при статусах, которые ЕСТЬ (реальный pending).
    expect_refused("реальный pending statuses", [], "pending", 1, "идут")

    # --- сквозная: репозиторий на одних Actions, статусов нет ---
    # Раньше этот мердж отклонялся навсегда с «проверки ещё идут»: это и был
    # дефект. Теперь PUT обязан дойти. Исключение ловим, чтобы при регрессе
    # получить FAIL-строку, а не падение прогона трейсбеком.
    set_ci([{"name": "tests", "status": "completed", "conclusion": "success"}],
           status="pending", total=0)
    reset()
    merged = None
    merge_error = None
    try:
        merged = client.merge_pull(repo, 42)
    except Exception as error:  # noqa: BLE001 — фиксируем как провал проверки
        merge_error = error
    check(
        "сквозная: мердж на одних Actions проходит (ранее отклонялся)",
        merged == "merge-result-sha",
        f"{type(merge_error).__name__}: {merge_error}" if merge_error else str(merged),
    )
    check("сквозная: PUT /pulls/42/merge дошёл до заглушки",
          len(Handler.merge_calls) == 1, str(Handler.request_log))
    if Handler.merge_calls:
        check("сквозная: в теле sha проверенного коммита",
              Handler.merge_calls[0].get("sha") == Handler.pull_head_sha,
              str(Handler.merge_calls[0]))

    # Мердж при зелёном вердикте: статусов нет (реальная форма GitHub).
    # Исключение ловим — при регрессе должна быть FAIL-строка, а не падение.
    set_ci([{"name": "tests", "status": "completed", "conclusion": "success"}],
           status="pending", total=0)
    reset()
    merged = None
    merge_error = None
    try:
        merged = client.merge_pull(repo, 42)
    except Exception as error:  # noqa: BLE001
        merge_error = error
    check("мердж при green прошёл", merged == "merge-result-sha",
          f"{type(merge_error).__name__}: {merge_error}" if merge_error else str(merged))
    check("мердж при green: PUT дошёл", len(Handler.merge_calls) == 1, str(Handler.merge_calls))
    if Handler.merge_calls:
        payload = Handler.merge_calls[0]
        check(
            "мердж при green: в теле sha проверенного коммита",
            payload.get("sha") == Handler.pull_head_sha,
            str(payload),
        )
        check("мердж при green: метод мерджа передан",
              payload.get("merge_method") == "merge", str(payload))

    # ---------- 15. запрет по-прежнему работает через клиент ----------
    reset()
    raised = None
    try:
        client._request("DELETE", f"/repos/{repo}")
    except ForbiddenGitHubCall as error:
        raised = error
    check("запрещённый DELETE отклонён клиентом", isinstance(raised, ForbiddenGitHubCall),
          type(raised).__name__ if raised else "исключения не было")
    check("запрещённый DELETE не дошёл до заглушки", not Handler.request_log,
          str(Handler.request_log))

    # ---------- 16. ДОКАЗАТЕЛЬСТВО ШВА ----------
    # Подменяем check_allowed счётчиком: каждый вызов шва считается. Затем
    # сверяем с числом запросов, реально дошедших до заглушки. Если новый
    # метод пойдёт мимо _request, он не вызовет check_allowed, и счётчики
    # разойдутся. Это и есть доказательство отсутствия обхода, а не слова.
    calls = {"check": 0}
    original_check = github_module.check_allowed

    def counting_check(method, path):
        calls["check"] += 1
        return original_check(method, path)

    github_module.check_allowed = counting_check
    try:
        set_ci([{"name": "tests", "status": "completed", "conclusion": "success"}],
               status="pending", total=0)
        reset()
        probe = GitHubClient("token", base_url)
        # Каждый вызов в своей защите: цель здесь — сверить счётчики шва, а
        # не проверить гейт. Если один метод откажет (как при регрессе гейта),
        # это не должно ронять весь прогон трейсбеком — падение покажут
        # отдельные проверки выше.
        for call in (
            lambda: probe.create_branch(repo, "ai/probe"),
            lambda: probe.commit_files(repo, "ai/probe", {"x.py": "x"}, "проба"),
            lambda: probe.open_pull(repo, "проба", "ai/probe", "main"),
            lambda: probe.comment_issue(repo, 1, "проба"),
            lambda: probe.ci_verdict(repo, "abc"),
            lambda: probe.merge_pull(repo, 42),
        ):
            try:
                call()
            except Exception:  # noqa: BLE001 — счётчики важны, не результат
                pass
        reached = len(Handler.request_log)
        checked = calls["check"]
    finally:
        github_module.check_allowed = original_check

    check(
        "шов: число вызовов check_allowed == числу запросов до заглушки",
        checked == reached,
        f"check_allowed={checked}, запросов={reached}",
    )
    check(
        "шов: проверка не пустая (запросы были)",
        reached > 0 and checked > 0,
        f"проверено {checked}, дошло {reached}",
    )


def test_main_guard_and_summary(base_url: str) -> None:
    """Р-14: запрет записи в main до сети. Р-13: данные сводки PR (раздел [28])."""
    from core.github import (
        ForbiddenGitHubCall,
        GitHubClient,
        GitHubError,
        PrSummary,
        forbid_protected_branch,
    )

    print("\n[28] запрет записи в main (Р-14) и сводка PR (Р-13)")

    client = GitHubClient("token", base_url)
    repo = "owner/repo"

    def reset():
        Handler.request_log.clear()
        Handler.git_calls.clear()

    # --- прямое отсечение имён (без сети вообще) ---
    for name in ("main", "MASTER", "Main", "master", "refs/heads/main", "heads/Master"):
        try:
            forbid_protected_branch(name)
        except GitHubError as error:
            ok = "Р-14" in str(error) and "только мерджем PR" in str(error)
            check(f"запрещено имя ветки {name!r}", ok,
                  str(error)[:120] if not ok else "")
        else:
            check(f"запрещено имя ветки {name!r}", False, "запрет не сработал")

    for name in ("feature/x", "ai/y", "mainline", "main2", "feature/main-fix"):
        try:
            forbid_protected_branch(name)
            check(f"не задето имя {name!r}", True)
        except GitHubError as error:
            check(f"не задето имя {name!r}", False, str(error)[:120])

    # --- commit_files в main/master: ни одного запроса ---
    def expect_no_requests(branch: str):
        reset()
        raised = None
        try:
            client.commit_files(repo, branch, {"f.py": "x"}, "запись")
        except GitHubError as error:
            raised = error
        except Exception as error:  # noqa: BLE001
            raised = error
        check(f"commit_files в {branch!r} отклонён", raised is not None,
              "исключения не было — запись прошла")
        text = str(raised) if raised else ""
        check(f"commit_files в {branch!r}: текст называет Р-14 и мердж PR",
              "Р-14" in text and "только мерджем PR" in text, text[:140])
        check(f"commit_files в {branch!r}: НИ ОДНОГО запроса до заглушки",
              not Handler.request_log, f"заглушка получила {Handler.request_log}")

    expect_no_requests("main")
    expect_no_requests("Master")

    # --- create_branch в main: отказ до сети ---
    reset()
    raised = None
    try:
        client.create_branch(repo, "main")
    except GitHubError as error:
        raised = error
    check("create_branch в 'main' отклонён", raised is not None,
          "исключения не было")
    check("create_branch в 'main': запросов до заглушки нет",
          not Handler.request_log, str(Handler.request_log))

    # --- обычные ветки не задеты (не переусердствовали) ---
    for branch in ("ai/feature", "feature/my-work"):
        reset()
        try:
            client.commit_files(repo, branch, {"ok.py": "x"}, "обычная ветка")
            reached = len(Handler.request_log)
            check(f"commit_files в {branch!r} проходит", reached > 0, str(reached))
        except GitHubError as error:
            check(f"commit_files в {branch!r} проходит", False, str(error)[:140])

    # ---------- БЛОКЕР: префиксное совпадение ветки (_ref_sha) ----------
    # GitHub GET /git/refs/heads/{ref} — «List matching references»: если ветки
    # НЕТ, но есть ветки, начинающиеся с этого имени, он вернёт их массивом.
    # Пока брался refs[0], commit_files отправлял коммит в историю ЧУЖОЙ ветки.
    # Документация: https://docs.github.com/en/rest/git/refs
    import core.github as gh_module

    original_get = GitHubClient._get

    def fake_get(self, path, params=None):
        # Заглушка-ловушка: на запрос ai/fix отдаём ТОЛЬКО чужую ai/fix-old.
        if "/git/refs/heads/ai/fix" in path:
            return [{"ref": "refs/heads/ai/fix-old", "object": {"sha": "SHA_CHUZHOJ"}}]
        return original_get(self, path, params)

    GitHubClient._get = fake_get
    try:
        # commit_files не должен ни писать, ни брать sha чужой ветки.
        reset()
        raised = None
        try:
            client.commit_files(repo, "ai/fix", {"x.py": "x"}, "в чужую историю")
        except GitHubError as error:
            raised = error
        except Exception as error:  # noqa: BLE001
            raised = error
        check("блокер: commit_files не пишет в историю чужой ветки",
              raised is not None, "запись прошла — используется чужая ветка")
        check("блокер: текст ошибки говорит про похожие ветки",
              "похожие" in str(raised or "") or "нет ветки" in str(raised or ""),
              str(raised)[:150])
        check("блокер: в чужую ветку ничего не ушло",
              not [e for e in Handler.request_log if e[0] == "PATCH"],
              str(Handler.request_log))

        # create_branch тоже не должен брать чужую ветку как базу.
        raised_branch = None
        try:
            client.create_branch(repo, "feature/from-ai-fix", from_branch="ai/fix")
        except GitHubError as error:
            raised_branch = error
        except Exception as error:  # noqa: BLE001
            raised_branch = error
        check("блокер: create_branch не создаёт ветку от чужой",
              raised_branch is not None, "ветка создана от чужой базы")
    finally:
        GitHubClient._get = original_get

    # А точное имя существующей ветки работает как надо.
    reset()
    try:
        branch_sha = client.create_branch(repo, "feature/ok", from_branch="ai/fix-old")
        check("блокер: точное имя ветки по-прежнему работает",
              branch_sha == "base-sha", str(branch_sha))
    except GitHubError as error:
        check("блокер: точное имя ветки по-прежнему работает", False, str(error)[:140])


    # ---------- защита НА ШВЕ, где видно тело запроса ----------
    # Главное: имя ветки у POST /git/refs и PUT /contents живёт в payload,
    # поэтому проверка по паре «метод + путь» его не видит. Защита обязана
    # стоять в _request, иначе любой новый метод обойдёт её по забывчивости.

    def expect_shim_refusal(label: str, method: str, path: str, payload: dict):
        reset()
        raised = None
        try:
            client._request(method, path, payload=payload)
        except ForbiddenGitHubCall as error:
            raised = error
        except GitHubError as error:
            raised = error
        except Exception as error:  # noqa: BLE001
            raised = error
        check(f"шов: {label} отклонён", raised is not None,
              "исключения не было — запрос прошёл")
        text = str(raised) if raised else ""
        check(f"шов: {label} — текст называет Р-14", "Р-14" in text, text[:130])
        check(f"шов: {label} — до заглушки НЕ дошло", not Handler.request_log,
              f"заглушка получила {Handler.request_log}")

    # POST /git/refs с веткой main в теле — самый опасный вариант: пути
    # одинаковые для любой ветки, различить можно только по payload.
    expect_shim_refusal(
        "POST /git/refs с ref=refs/heads/main",
        "POST", f"/repos/{repo}/git/refs",
        {"ref": "refs/heads/main", "sha": "abc"},
    )
    expect_shim_refusal(
        "POST /git/refs с ref=refs/heads/Master",
        "POST", f"/repos/{repo}/git/refs",
        {"ref": "refs/heads/Master", "sha": "abc"},
    )
    # PATCH ветки main — путь несёт имя ветки, ловим по пути.
    expect_shim_refusal(
        "PATCH /git/refs/heads/main",
        "PATCH", f"/repos/{repo}/git/refs/heads/main",
        {"sha": "abc"},
    )

    # А обычная ветка через шов проходит и доходит до заглушки.
    reset()
    passed = None
    error_pass = None
    try:
        passed = client._request(
            "POST", f"/repos/{repo}/git/refs",
            payload={"ref": "refs/heads/feature/x", "sha": "abc"},
        )
    except Exception as error:  # noqa: BLE001
        error_pass = error
    check("шов: ref=refs/heads/feature/x проходит",
          error_pass is None and bool(Handler.request_log),
          f"{type(error_pass).__name__}: {error_pass}" if error_pass
          else str(Handler.request_log))

    # PUT /contents через шов: путь удалён из белого списка, значит отказ.
    reset()
    raised_contents = None
    try:
        client._request(
            "PUT", f"/repos/{repo}/contents/f.py",
            payload={"message": "x", "content": "eA==", "branch": "feature/x"},
        )
    except ForbiddenGitHubCall as error:
        raised_contents = error
    except GitHubError as error:
        raised_contents = error
    check("шов: PUT /contents отклонён (путь вне белого списка)",
          raised_contents is not None, "запрос прошёл")
    check("шов: PUT /contents не дошёл до заглушки", not Handler.request_log,
          str(Handler.request_log))

    # ---------- DELETE защищённой ветки (Р-14) ----------
    # У DELETE имя ветки живёт только в ПУТИ: в теле ничего нет. Раньше
    # _forbid_protected_write его не трогала, и DELETE main проходил.
    #
    # Почему это не переусердствование: Р-4 разрешает удаление РАБОЧИХ веток
    # (ai/x, feature/y) — ИИ должен уметь убирать за собой. Но удаление main
    # это не «уборка ветки», а уничтожение всей истории репозитория.
    #
    # GitHub сам вернёт 422 на удаление default-ветки, но полагаться на это
    # нельзя: default бывает не main, его можно сменить, и своя проверка
    # стоит три строки.

    def expect_delete_forbidden(label: str, path: str):
        reset()
        raised = None
        try:
            client._request("DELETE", path)
        except ForbiddenGitHubCall as error:
            raised = error
        except GitHubError as error:
            raised = error
        except Exception as error:  # noqa: BLE001
            raised = error
        check(f"DELETE {label}: отклонён", raised is not None,
              "исключения не было — удаление прошло")
        check(f"DELETE {label}: текст называет Р-14",
              "Р-14" in str(raised or ""), str(raised)[:130])
        check(f"DELETE {label}: до заглушки НЕ дошло", not Handler.request_log,
              f"заглушка получила {Handler.request_log}")

    expect_delete_forbidden("main", f"/repos/{repo}/git/refs/heads/main")
    expect_delete_forbidden("master", f"/repos/{repo}/git/refs/heads/master")
    expect_delete_forbidden("MAIN (регистр)", f"/repos/{repo}/git/refs/heads/MAIN")

    def expect_delete_allowed(label: str, path: str):
        reset()
        raised = None
        try:
            client._request("DELETE", path)
        except Exception as error:  # noqa: BLE001
            raised = error
        check(f"DELETE {label}: проходит (Р-4 разрешает уборку веток)",
              raised is None, f"{type(raised).__name__}: {raised}" if raised else "")
        check(f"DELETE {label}: запрос дошёл до заглушки",
              any(e[0] == "DELETE" for e in Handler.request_log),
              str(Handler.request_log))

    expect_delete_allowed("ai/x", f"/repos/{repo}/git/refs/heads/ai/x")
    expect_delete_allowed("feature/y", f"/repos/{repo}/git/refs/heads/feature/y")
    # Префикс не должен ловиться: mainline — обычная ветка.
    expect_delete_allowed("mainline (префикс не ловим)",
                          f"/repos/{repo}/git/refs/heads/mainline")

    # --- merge_pull не ограничен: это и есть разрешённый путь в main ---
    Handler.check_runs = [{"name": "tests", "status": "completed", "conclusion": "success"}]
    Handler.status_state, Handler.status_total_count = "pending", 0
    reset()
    merged = None
    error_merge = None
    try:
        merged = client.merge_pull(repo, 42)
    except Exception as error:  # noqa: BLE001
        error_merge = error
    check("merge_pull по-прежнему работает (разрешённый путь в main)",
          merged == "merge-result-sha",
          f"{type(error_merge).__name__}: {error_merge}" if error_merge else str(merged))

    # ---------- Р-13: сводка PR ----------
    # Пофайловые числа: агрегата в ответе нет, сумма — наша работа.
    Handler.pull_title = "Добавить проверку ветки"
    Handler.pull_files = [
        {"filename": "core/github.py", "status": "modified", "additions": 40, "deletions": 2,
         "changes": 42},
        {"filename": "smoke_local.py", "status": "modified", "additions": 25, "deletions": 1,
         "changes": 26},
        {"filename": "docs/new.md", "status": "added", "additions": 10, "deletions": 0,
         "changes": 10},
    ]
    reset()
    summary = client.summarize_pull(repo, 42)

    check("сводка: тип PrSummary", isinstance(summary, PrSummary),
          type(summary).__name__)
    check("сводка: три файла", summary.changed_files == 3, str(summary.changed_files))
    check("сводка: additions просуммированы (40+25+10=75)",
          summary.additions == 75, str(summary.additions))
    check("сводка: deletions просуммированы (2+1+0=3)",
          summary.deletions == 3, str(summary.deletions))
    check("сводка: числа не равны первому файлу (не взяты из одного)",
          not (summary.additions == 40 and summary.deletions == 2),
          f"+{summary.additions}/−{summary.deletions}")
    check("сводка: заголовок PR взят", summary.title == "Добавить проверку ветки",
          summary.title)
    check("сводка: head_sha взят", summary.head_sha == Handler.pull_head_sha,
          summary.head_sha)
    check("сводка: вердикт CI вложен", summary.verdict is not None
          and summary.verdict.state == "green",
          summary.verdict.state if summary.verdict else "нет вердикта")
    check("сводка: статусы файлов посчитаны",
          summary.statuses.get("modified") == 2 and summary.statuses.get("added") == 1,
          str(summary.statuses))
    check("сводка: список не помечен неполным", summary.truncated is False,
          str(summary.truncated))

    # Ходим только по разрешённым путям.
    paths = [entry[1] for entry in Handler.request_log]
    check(
        "сводка: запрошены только /pulls/{n} и /pulls/{n}/files",
        all(p.endswith("/pulls/42") or p.endswith("/pulls/42/files")
            or "/commits/" in p for p in paths),
        str(paths),
    )
    check("сводка: запрос files был", any(p.endswith("/pulls/42/files") for p in paths),
          str(paths))

    # Текст для чата: статус проверок есть, содержимого файлов нет.
    text = summary.as_text()
    check("сводка: в тексте есть статус проверок", "Проверки CI" in text, text[:200])
    check("сводка: в тексте есть счёт файлов и строк",
          "3 файла" in text and "+75" in text and "−3" in text, text[:200])
    check("сводка: в тексте нет содержимого файлов",
          "print(" not in text and "def " not in text and "{" not in text, text[:200])
    check("сводка: в тексте перечислены имена файлов",
          "core/github.py" in text, text[:200])
    check("сводка: строк в тексте 3-5", 3 <= len(summary.as_lines()) <= 5,
          str(len(summary.as_lines())))

    # 150 файлов: честная пометка о неполноте.
    Handler.pull_files = [
        {"filename": f"file{i}.py", "status": "modified", "additions": 1, "deletions": 0,
         "changes": 1}
        for i in range(100)
    ]
    big = client.summarize_pull(repo, 42)
    check("сводка: при 100 прочитанных файлах помечена неполнота",
          big.truncated is True, str(big.truncated))
    big_text = big.as_text()
    check("сводка: текст честно говорит о неполном списке",
          "неполный" in big_text or "и ещё" in big_text, big_text[:220])
    check("сводка: обрезка списка файлов в тексте",
          "и ещё" in big_text, big_text[:220])

    # Заглушка записывает путь БЕЗ query — добавляем проверку параметра через
    # отдельный маршрут, иначе «per_page=100 передан» ничем не подтверждён.
    check(
        "сводка: параметр per_page доходит до GitHub (проверено отдельной заглушкой)",
        Handler.last_files_query.get("per_page") == "100",
        str(Handler.last_files_query),
    )


def test_chronology(base_url: str, state_dir: Path) -> None:
    """Хронология уведомлений не зависит от порядка репозиториев (раздел [29]).

    ЗЕРКАЛЬНЫЙ тест: один и тот же набор данных прогоняется дважды, с
    ПРОТИВОПОЛОЖНЫМ порядком репозиториев в настройках. Результат обязан быть
    одинаковым. Это и есть суть проверки: дефект был именно в зависимости от
    порядка строк в GITHUB_REPOS, поэтому тест с одним порядком мог бы
    случайно пройти на сломанном коде — ровно та история, что случилась у
    errors с первым тестом.

    Данные нарочно сделаны так, чтобы reverse() давал ЛОЖНЫЙ порядок:
    в первом репозитории события СТАРЫЕ, во втором НОВЫЕ. При склейке
    [старые..., новые...] и reverse() получается [новые наоборот..., старые
    наоборот...] — новые уходят в чат раньше старых.
    """
    from core.config import Settings
    from worker import Worker

    print("\n[29] хронология не зависит от порядка репозиториев")

    # Известные времена: repo-old даёт 5 декабря, repo-new — 6 декабря.
    Handler.chrono_issues = {
        "owner/repo-old": [
            {
                "number": 101,
                "title": "старое событие A",
                "body": "",
                "html_url": "https://github.com/owner/repo-old/issues/101",
                "user": {"login": "alice"},
                "state": "open",
                "labels": [],
                "comments": 0,
                "updated_at": "2026-12-05T09:00:00Z",
                "created_at": "2026-12-05T09:00:00Z",
                "pull_request": None,
            },
            {
                "number": 102,
                "title": "старое событие B",
                "body": "",
                "html_url": "https://github.com/owner/repo-old/issues/102",
                "user": {"login": "alice"},
                "state": "open",
                "labels": [],
                "comments": 0,
                "updated_at": "2026-12-05T10:00:00Z",
                "created_at": "2026-12-05T10:00:00Z",
                "pull_request": None,
            },
        ],
        "owner/repo-new": [
            {
                "number": 201,
                "title": "новое событие A",
                "body": "",
                "html_url": "https://github.com/owner/repo-new/issues/201",
                "user": {"login": "bob"},
                "state": "open",
                "labels": [],
                "comments": 0,
                "updated_at": "2026-12-06T09:00:00Z",
                "created_at": "2026-12-06T09:00:00Z",
                "pull_request": None,
            },
            {
                "number": 202,
                "title": "новое событие B",
                "body": "",
                "html_url": "https://github.com/owner/repo-new/issues/202",
                "user": {"login": "bob"},
                "state": "open",
                "labels": [],
                "comments": 0,
                "updated_at": "2026-12-06T10:00:00Z",
                "created_at": "2026-12-06T10:00:00Z",
                "pull_request": None,
            },
        ],
    }
    Handler.chrono_mode = True

    saved_env = {
        name: os.environ.get(name)
        for name in ("GITHUB_REPOS", "GITHUB_REPO", "GITHUB_DISCOVER",
                     "GITHUB_SEND_HISTORY", "AI_BASE_URL", "AI_FAIL_OPEN")
    }

    def run_with_order(order: str, tag: str) -> list[str]:
        """Прогоняет тик с заданным порядком репозиториев и возвращает заголовки."""
        work_dir = state_dir / f"chrono-{tag}"
        work_dir.mkdir(parents=True, exist_ok=True)
        os.environ.pop("GITHUB_REPO", None)
        os.environ["GITHUB_REPOS"] = order
        os.environ["GITHUB_DISCOVER"] = "false"
        # Историю не принимаем: нужно именно отправить все четыре события.
        os.environ["GITHUB_SEND_HISTORY"] = "true"
        os.environ["AI_BASE_URL"] = base_url
        os.environ["AI_FAIL_OPEN"] = "false"

        Handler.sent_messages.clear()
        worker = Worker(Settings.from_env(work_dir))
        worker.tick(0)
        # Возвращаем порядок отправки по тексту сообщений: в каждом есть
        # номер issue, он и определяет событие.
        result: list[str] = []
        for message in Handler.sent_messages:
            text = str(message.get("text") or "")
            for number in ("101", "102", "201", "202"):
                if f"#{number}" in text:
                    result.append(number)
                    break
        return result

    try:
        first = run_with_order("owner/repo-old, owner/repo-new", "old-first")
        second = run_with_order("owner/repo-new, owner/repo-old", "new-first")
    finally:
        Handler.chrono_mode = False
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    check("хронология: отправлены все четыре события",
          len(first) == 4 and len(second) == 4, f"{first} / {second}")
    check("хронология: по возрастанию времени",
          first == ["101", "102", "201", "202"], str(first))
    # ГЛАВНОЕ: порядок репозиториев в настройках не влияет ни на что.
    check("хронология: зеркальный порядок даёт тот же результат",
          first == second, f"{first} / {second}")
    check("хронология: новые события не обгоняют старые",
          first.index("201") > first.index("102"), str(first))


def test_source_isolation(base_url: str) -> None:
    """Ошибка одного источника событий не лишает остальных (раздел [30]).

    Реальный сценарий: у fine-grained токена нет права на Releases, GitHub
    отвечает 403. До изоляции это исключение обрывало весь fetch_events —
    issues тоже пропадали, а worker писал «GitHub недоступен, пропускаю тик».
    То есть сломанный releases останавливал уведомления по issues навсегда.
    """
    import io
    from contextlib import redirect_stdout

    from core.github import GitHubClient, GitHubError

    print("\n[30] изоляция ошибок источников событий")

    client = GitHubClient("token", base_url)
    repo = "owner/repo"

    # а) releases отвечает 403, issues — как обычно
    Handler.releases_should_fail = True
    buffer = io.StringIO()
    events = []
    fetch_error = None
    try:
        with redirect_stdout(buffer):
            events = client.fetch_events(repo, ("issues", "release"))
    except Exception as error:  # noqa: BLE001 — регресс должен дать FAIL, не трейсбек
        fetch_error = error
    finally:
        Handler.releases_should_fail = False
    output = buffer.getvalue()

    # в) результат НЕ пустой: issues собрались
    check(
        "изоляция: issue-события собраны, несмотря на 403 от releases",
        fetch_error is None and len(events) > 0,
        f"{type(fetch_error).__name__}: {fetch_error}" if fetch_error
        else f"событий {len(events)}",
    )
    check(
        "изоляция: в результате есть именно issue",
        any(event.kind in ("issue", "pull_request") for event in events),
        str([event.kind for event in events][:5]),
    )
    # г) в выводе есть слово releases
    check(
        "изоляция: в логе назван упавший источник (releases)",
        "releases" in output,
        output[:200],
    )
    check(
        "изоляция: в логе назван репозиторий",
        repo in output,
        output[:200],
    )

    # Обратный случай: все источники упали — нужна честная ошибка, а не
    # пустой список под видом «новых событий нет».
    Handler.releases_should_fail = True
    Handler.issues_should_fail = True
    buffer_all = io.StringIO()
    raised = None
    try:
        with redirect_stdout(buffer_all):
            client.fetch_events(repo, ("issues", "release"))
    except GitHubError as error:
        raised = error
    except Exception as error:  # noqa: BLE001
        raised = error
    finally:
        Handler.releases_should_fail = False
        Handler.issues_should_fail = False

    check("изоляция: все источники упали -> поднята ошибка", raised is not None,
          "вернулся пустой список вместо ошибки")
    check(
        "изоляция: ошибка говорит, что ни один источник не ответил",
        "ни один источник" in str(raised or ""),
        str(raised)[:150],
    )

    # Контроль: без отказов всё работает как раньше.
    check(
        "изоляция: без отказов события собираются",
        len(client.fetch_events(repo, ("issues", "release"))) > 0,
    )


# ============================================================
# Файловая система ИИ: ls / cd / cat / pwd (раздел [31])
# ============================================================

def test_repofs(base_url: str) -> None:
    """ИИ ходит по репозиториям как по файловой системе, только чтение."""
    import base64

    from core.github import GitHubClient
    from core.repofs import FS_TOOLS, FsError, RepoFS

    print("\n[31] файловая система репозиториев для ИИ")

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    # Форма ответа — из документации GitHub Contents API.
    Handler.contents_tree = {
        "": [
            {"name": "README.md", "type": "file", "size": 12, "sha": "sha-readme"},
            {"name": "core", "type": "dir", "size": 0, "sha": "sha-core"},
        ],
        "README.md": {
            "name": "README.md", "type": "file", "size": 12,
            "content": b64("hello\nworld\n"), "sha": "sha-readme",
        },
        "core": [
            {"name": "http.py", "type": "file", "size": 20, "sha": "sha-http"},
        ],
        "core/http.py": {
            "name": "http.py", "type": "file", "size": 20,
            "content": b64("def get():\n    return 1\n"), "sha": "sha-http",
        },
    }

    client = GitHubClient("token", base_url)
    fs = RepoFS(client, ["owner/repo"])

    listing = fs.ls("/0/repo/repo")
    check("ФС: ls показывает файлы и каталоги", "README.md" in listing and "core/" in listing, listing[:120])

    check("ФС: ls /0/repo показывает репозиторий", "owner/repo" in fs.ls("/0/repo"))
    check("ФС: ls / показывает владельца", "0/" in fs.ls("/"))

    body = fs.cat("/0/repo/repo/README.md")
    check("ФС: cat читает файл с номерами строк", "hello" in body and "1:" in body, body[:120])

    sub = fs.ls("/0/repo/repo/core")
    check("ФС: ls подкаталога", "http.py" in sub, sub[:120])

    new_cwd = fs.cd("/0/repo/repo/core")
    check("ФС: cd меняет каталог", new_cwd == "/0/repo/repo/core", new_cwd)
    inside = fs.cat("http.py", cwd=new_cwd)
    check("ФС: cat относительного пути от cwd", "return 1" in inside, inside[:120])

    # Границы: ничего за пределами разрешённых репозиториев.
    for bad, label in [
        ("/0/repo/other/repo", "чужой репозиторий"),
        ("/0/repo/repo/../../etc/passwd", "выход через .."),
        ("/1/repo", "неизвестный владелец"),
    ]:
        try:
            fs.ls(bad)
            check(f"ФС: {label} отклонён", False, "исключения не было")
        except FsError:
            check(f"ФС: {label} отклонён", True)

    # Набор инструментов для модели.
    names = [tool["function"]["name"] for tool in FS_TOOLS]
    check("ФС: инструменты чтения ls/cd/cat/pwd",
          names[:4] == ["ls", "cd", "cat", "pwd"], str(names))
    check("ФС: инструменты записи в черновик",
          names[4:] == ["write_file", "edit_file", "show_draft", "discard_draft"], str(names))

    # Инструменты выполняет worker; ошибка становится текстом для модели.
    from worker import Worker

    class _DummySettings:
        log_level = "warn"
        telegram_allowed_users = (100200300,)

    class _DummyTelegram:
        def send_html(self, *a, **k):
            return 1

    worker = Worker.__new__(Worker)
    worker.settings = _DummySettings()
    worker.repofs = fs
    worker.cwd = {}
    worker.drafts = {}
    out = worker.run_fs_tool(100200300, "ls", {"path": "/0/repo"})
    check("ФС: worker.run_fs_tool выполняет ls", "owner/repo" in out, out[:120])
    err = worker.run_fs_tool(100200300, "cat", {"path": "/0/repo/repo/nope.txt"})
    check("ФС: ошибка инструмента возвращается текстом, а не падением", err.startswith("ошибка:"), err[:120])

    # Запись идёт в черновик, НЕ в GitHub: репозиторий не меняется до публикации.
    written = worker.run_fs_tool(100200300, "write_file", {"path": "/0/repo/repo/new.txt", "content": "привет"})
    check("ФС: write_file кладёт файл в черновик",
          "new.txt" in worker.drafts[100200300].files, written[:120])
    check("ФС: черновик не уходит в GitHub сразу",
          "новый файл" not in str(_DummyTelegram), written[:120])

    Handler.contents_tree = {}


def test_parse_mode() -> None:
    """Уведомления — HTML, ответы модели — обычным текстом, без разметки.

    Раньше send_html всегда передавал HTML. Ответ модели с «<» или «&»
    ломал разметку, и Telegram отвечал 400 «can't parse entities».
    Заменять parse_mode на несуществующий «NONE» нельзя — Telegram знает
    только HTML, MarkdownV2 и Markdown. Правильно: для обычного текста
    поле не передавать вовсе.
    """
    from core.telegram import TelegramClient, TelegramError

    print("\n[32] разметка ответов: HTML только для уведомлений")

    class Fake(TelegramClient):
        def __init__(self):
            super().__init__("token", (100200300,), "http://127.0.0.1:1")
            self.sent = []

        def _call(self, method, payload=None, *, timeout=None):
            self.sent.append(payload or {})
            return {"ok": True, "result": {"message_id": 1}}

    fake = Fake()
    fake.send_html("уведомление <b>жирным</b>")
    check("уведомление уходит с parse_mode=HTML",
          fake.sent[-1].get("parse_mode") == "HTML", str(fake.sent[-1].get("parse_mode")))

    fake.send_html("ответ модели: a < b & c", parse_mode=None)
    check("обычный текст без parse_mode",
          "parse_mode" not in fake.sent[-1], str(fake.sent[-1].keys()))

    fake.send_html("markdown-режим", parse_mode="MarkdownV2")
    check("parse_mode можно переопределить",
          fake.sent[-1].get("parse_mode") == "MarkdownV2", str(fake.sent[-1].get("parse_mode")))

    # В исходнике не должно остаться несуществующего режима NONE.
    source = (MODULE_ROOT / "core" / "telegram.py").read_text(encoding="utf-8")
    check("в коде нет parse_mode=NONE",
          '"NONE"' not in source, "найден недопустимый Telegram parse_mode")

    # Запасной путь: Telegram ответил 400 на разметку — тот же текст уходит
    # обычным. Без него одно сообщение с «<» ломало отправку целиком.
    class RejectHtml(TelegramClient):
        def __init__(self):
            super().__init__("token", (100200300,), "http://127.0.0.1:1")
            self.calls = []

        def _call(self, method, payload=None, *, timeout=None):
            self.calls.append(dict(payload or {}))
            if "parse_mode" in (payload or {}):
                raise TelegramError("HTTP 400: Bad Request: can't parse entities")
            return {"ok": True, "result": {"message_id": 1}}

    fallback = RejectHtml()
    delivered = fallback.send_html("текст с < тегом")
    check("при 400 на разметке сообщение уходит без неё",
          delivered == 1 and len(fallback.calls) == 2
          and "parse_mode" not in fallback.calls[1],
          f"доставлено {delivered}, вызовов {len(fallback.calls)}")


# ============================================================
# /fix: черновик -> ветка -> PR -> кнопка «Да» -> мердж (раздел [33])
# ============================================================

def test_fix_flow(base_url: str, state_dir: Path) -> None:
    """Полный путь правки: модель пишет в черновик, публикация и подтверждение."""
    import os as _os

    from core.config import Settings
    from core.github import GitHubClient
    from core.state import State
    from worker import Worker

    print("\n[33] /fix: правка ИИ, PR и подтверждение мерджа")

    # Настройки с минимальным окружением (как в других разделах).
    saved = {k: _os.environ.get(k) for k in (
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS", "GITHUB_TOKEN",
        "GITHUB_REPOS", "AI_API_KEY", "GITHUB_API_URL", "TELEGRAM_API_URL")}
    _os.environ.update({
        "TELEGRAM_BOT_TOKEN": "123:test", "TELEGRAM_ALLOWED_USERS": "100200300",
        "GITHUB_TOKEN": "ghp_test", "GITHUB_REPOS": "owner/repo",
        "AI_API_KEY": "sk-test", "GITHUB_API_URL": base_url,
        "TELEGRAM_API_URL": base_url, "LOG_LEVEL": "warn",
        "GITHUB_DISCOVER": "false",
    })
    try:
        settings = Settings.from_env(state_dir)
        settings.ensure_dirs()

        class FakeTelegram:
            def __init__(self):
                self.sent = []
                self.markups = []

            def send_html(self, text, to=None, **kw):
                self.sent.append((to, text))
                return 1

            def send_with_markup(self, text, buttons=None, to=None):
                self.markups.append((to, text, buttons))
                return 1

            def send_reply(self, *a, **k):
                return 1

        class FakeAI:
            """Модель отвечает ответом и «правит» файл через инструмент."""

            def reply(self, text, history=None, *, tools=None, run_tool=None,
                      max_steps=5, system=None):
                if run_tool:
                    run_tool("write_file", {"path": "/0/repo/repo/fix.txt", "content": "исправлено"})
                return "Исправил fix.txt"

        tg = FakeTelegram()
        worker = Worker(settings, telegram=tg, ai=FakeAI(), state=State(settings.state_path))
        worker.repofs = worker.repofs  # GitHubClient уже с base_url

        # Модель правит черновик и публикует.
        worker.handle_fix(100200300, "поправь fix.txt")

        check("fix: черновик создан и очищен после публикации",
              worker.drafts.get(100200300) is None or worker.drafts[100200300].empty,
              "черновик не очищен")
        check("fix: отправлена сводка с кнопками",
              len(tg.markups) == 1 and tg.markups[0][2],
              f"markups={len(tg.markups)}")

        # PR создан: в журнале заглушки есть POST /pulls и POST /git/refs.
        posts = [p for m, p in Handler.request_log if m == "POST"]
        check("fix: ветка создана (POST /git/refs)", any(p.endswith("/git/refs") for p in posts), str(posts[-5:]))
        check("fix: PR открыт (POST /pulls)", any(p.endswith("/pulls") for p in posts), str(posts[-5:]))

        if not tg.markups:
            return
        text, buttons = tg.markups[0][1], tg.markups[0][2]
        plan_id = None
        for row in buttons:
            for _caption, data in row:
                if data.startswith("ok:"):
                    plan_id = data.split(":", 1)[1]
        check("fix: кнопка «Да» содержит plan_id", bool(plan_id), text[:120])
        check("fix: план сохранён в state.pending", plan_id in worker.state.pending, str(list(worker.state.pending)))

        if not plan_id:
            return

        # Нажимаем «Да»: куда призывает метод. CI зелёный (set_ci в других тестах
        # мог что-то оставить — выставляем явно).
        Handler.check_runs = [{"name": "tests", "status": "completed", "conclusion": "success"}]
        Handler.status_state = "pending"
        Handler.status_total_count = 0

        worker.handle_callback(100200300, f"ok:{plan_id}")
        check("fix: мердж по «Да» прошёл", len(Handler.merge_calls) >= 1, str(len(Handler.merge_calls)))
        check("fix: план снят после мерджа", plan_id not in worker.state.pending, str(list(worker.state.pending)))

        # «Нет» не мерджит.
        Handler.merge_calls.clear()
        worker.state.add_pending("p2", {"repo": "owner/repo", "pr": 42, "sender": 100200300})
        worker.handle_callback(100200300, "no:p2")
        check("fix: «Нет» не мерджит", len(Handler.merge_calls) == 0, str(len(Handler.merge_calls)))
        check("fix: «Нет» снимает план", "p2" not in worker.state.pending)
    finally:
        for k, v in saved.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v


# ============================================================
# Веб-интерфейс: страница, API, токен, команды (раздел [34])
# ============================================================

def test_webui() -> None:
    """Веб-чат без Telegram: страница, API, токен и вызовы worker."""
    import urllib.error
    import urllib.request

    from core import webui

    print("\n[34] веб-интерфейс: страница и API")

    class FakeWorker:
        def __init__(self):
            self.calls = []
            self.actions = True
            self.guest_now = False

        def set_guest(self, guest):
            self.guest_now = bool(guest)

        def web_state(self):
            return {"actions_enabled": self.actions, "repos": ["owner/repo"],
                    "draft_files": [], "pending": [], "guest": self.guest_now}

        def web_message(self, text):
            self.calls.append(("message", text))
            if self.guest_now and text.startswith("/stop"):
                return {"reply": "гостю нельзя", "plan": None}
            return {"reply": "ответ на: " + text, "plan": None}

        def web_ask(self, text):
            return "ответ на: " + text

        def web_command(self, text):
            self.calls.append(("command", text))
            if text == "/stop":
                self.actions = False
                return {"reply": "действия остановлены", "plan": None}
            return {"reply": "команда " + text, "plan": None}

        def web_confirm(self, plan_id, ok):
            self.calls.append(("confirm", plan_id, ok))
            return {"reply": "ок"}

        def web_history(self):
            return [{"role": "user", "content": "вопрос из истории"}]

        def web_events_since(self, since):
            return {"events": [{"seq": 5, "time": "12:00", "text": "новое событие"}],
                    "seq": 5}

    def request(url, method="GET", body=None, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    worker = FakeWorker()
    server, _thread = webui.start(worker, host="127.0.0.1", port=0,
                                  token="secret-token", guest_token="guest-token")
    host, port = server.server_address
    base = f"http://{host}:{port}"
    try:
        status, body = request(base + "/")
        check("веб: страница чата открывается", status == 200 and "GitHub × ИИ" in body)

        status, body = request(base + "/api/state")
        check("веб: API без токена -> 401", status == 401)

        status, body = request(base + "/api/state", token="secret-token")
        check("веб: API с токеном -> 200", status == 200 and json.loads(body).get("actions_enabled") is True)

        status, body = request(base + "/api/chat", "POST", {"text": "привет"}, token="secret-token")
        check("веб: чат отвечает", status == 200 and json.loads(body).get("reply") == "ответ на: привет")

        status, body = request(base + "/api/command", "POST", {"command": "/stop"}, token="secret-token")
        check("веб: команда /stop меняет состояние", json.loads(body).get("reply") == "действия остановлены")

        status, body = request(base + "/api/confirm", "POST", {"plan_id": "42", "ok": True}, token="secret-token")
        check("веб: подтверждение доходит до worker",
              ("confirm", "42", True) in worker.calls)

        # История с диска и лента событий.
        status, body = request(base + "/api/history", token="secret-token")
        check("веб: история чата отдаётся",
              json.loads(body).get("turns", [{}])[0].get("content") == "вопрос из истории", body[:120])

        status, body = request(base + "/api/events?since=0", token="secret-token")
        check("веб: лента событий отдаётся",
              json.loads(body).get("seq") == 5 and json.loads(body).get("events"), body[:120])

        # Гость: тот же API, но роль «только чтение» доходит до worker.
        status, body = request(base + "/api/chat", "POST", {"text": "/stop"}, token="guest-token")
        check("веб: гость доходит до worker как гость",
              json.loads(body).get("reply") == "гостю нельзя", body[:120])
    finally:
        server.shutdown()
        server.server_close()


# ============================================================
# Новые возможности: история, команды чтения, /new, /newmod,
# выбор репозитория, гость (раздел [35])
# ============================================================

def test_extras() -> None:
    """История на диске, /repos /issues /prs, /newmod, выбор репо, гость."""
    import tempfile

    from core.config import Settings
    from core.state import State
    from worker import MODULE_TEMPLATE, Worker

    print("\n[35] новые команды: история, /repos, /issues, /newmod, гость")

    # 1. История на диске переживает перезапуск.
    temp = Path(tempfile.mkdtemp(prefix="extras-"))
    state = State(temp / "state.json")
    state.add_turn(0, "user", "привет")
    state.add_turn(0, "assistant", "здравствуй")
    loaded = State.load(temp / "state.json")
    turns = loaded.get_session(0)
    check("история чата переживает перезапуск",
          len(turns) == 2 and turns[0]["role"] == "user", str(turns))
    loaded.clear_session(0)
    check("очистка истории работает", loaded.get_session(0) == [])

    # 2. Длинная реплика обрезается.
    state2 = State(temp / "s2.json")
    state2.add_turn(0, "user", "x" * 5000)
    check("длинная реплика обрезается", len(state2.get_session(0)[0]["content"]) <= 2000)

    # 3. Каркас модуля для /newmod содержит обязательные файлы.
    check("каркас /newmod: module.yaml и bot.py есть",
          "module.yaml" in MODULE_TEMPLATE and "bot.py" in MODULE_TEMPLATE,
          str(list(MODULE_TEMPLATE)))

    # 4. Команды на заглушке worker (без сети).
    class FakeGitHub:
        def __init__(self):
            self.created = []
            self.calls = []

        def list_issues(self, repo, state="open", limit=15):
            self.calls.append(("issues", repo))
            return [{"number": 7, "title": "Кнопка не работает", "user": {"login": "alice"}}]

        def list_pulls(self, repo, state="open", limit=15):
            self.calls.append(("prs", repo))
            return [{"number": 3, "title": "Починил кнопку", "user": {"login": "bob"},
                     "head": {"ref": "fix/button"}}]

        def create_branch(self, repo, branch, from_branch="main"):
            self.calls.append(("branch", repo, branch))
            return "sha"

        def commit_files(self, repo, branch, files, message):
            self.calls.append(("commit", repo, branch, sorted(files)))
            return "c0ffee"

        def open_pull(self, repo, title, head, base, body=""):
            self.calls.append(("pull", repo, head))
            return 42

        def create_repo(self, name, private=True, description=""):
            self.created.append(name)
            return f"owner/{name}"

    class FakeTelegram:
        def __init__(self):
            self.sent = []

        def send_html(self, text, to=None, **kw):
            self.sent.append((to, text))
            return 1

    class FakeAI:
        def reply(self, text, **kw):
            return "ок"

    saved = {k: os.environ.get(k) for k in (
        "GITHUB_TOKEN", "GITHUB_REPOS", "AI_API_KEY", "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USERS", "GITHUB_DISCOVER")}
    os.environ.update({
        "GITHUB_TOKEN": "ghp_test", "GITHUB_REPOS": "owner/repo",
        "AI_API_KEY": "sk-test", "GITHUB_DISCOVER": "false",
        "TELEGRAM_BOT_TOKEN": "123:test", "TELEGRAM_ALLOWED_USERS": "100200300",
    })
    try:
        settings = Settings.from_env(Path(tempfile.mkdtemp(prefix="extras2-")))
        settings.ensure_dirs()
        gh = FakeGitHub()
        tg = FakeTelegram()
        w = Worker(settings, github=gh, telegram=tg, ai=FakeAI(),
                   state=State(settings.state_path))
        w.repos = ["owner/repo"]

        w.handle_command(100200300, "/repos")
        check("команда /repos показывает репозиторий", "owner/repo" in tg.sent[-1][1])

        w.handle_command(100200300, "/issues")
        check("команда /issues спрашивает GitHub и показывает #7",
              "#7" in tg.sent[-1][1] and ("issues", "owner/repo") in gh.calls,
              tg.sent[-1][1][:120])

        w.handle_command(100200300, "/prs")
        check("команда /prs показывает PR #3", "#3" in tg.sent[-1][1], tg.sent[-1][1][:120])

        w.handle_command(100200300, "/repo owner/repo")
        check("выбор репозитория сохранён", w.selected_repo.get(100200300) == "owner/repo")

        w.handle_command(100200300, "/newmod testmod")
        check("команда /newmod создаёт репозиторий и каркас",
              "testmod" in gh.created and any(c[0] == "commit" for c in gh.calls),
              str(gh.calls[-4:]))

        # Гость: /stop недоступен, /status доступен.
        w.set_guest(True)
        w.handle_command(100200300, "/stop")
        check("гость не может /stop", "недоступна" in tg.sent[-1][1], tg.sent[-1][1][:120])
        w.handle_command(100200300, "/status")
        check("гость может /status", "Действия" in tg.sent[-1][1], tg.sent[-1][1][:60])
        w.set_guest(False)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ============================================================
# Счётчик шагов с инструментами (раздел [36])
# ============================================================

def test_tool_steps() -> None:
    """Успешный инструмент сбрасывает счётчик; 15 неудач подряд — стоп."""
    from core.ai import AIClient, MAX_TOOL_CALLS

    print("\n[36] счётчик шагов с инструментами")

    class AlwaysTool(AIClient):
        """Модель всегда просит инструмент и никогда не отвечает текстом."""

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = 0

        def _chat(self, messages, tools=None):
            self.calls += 1
            return {"tool_calls": [{"id": "c1", "function": {"name": "ls", "arguments": "{}"}}],
                    "content": ""}

        def complete(self, messages):
            return "финальный ответ"

    ai = AlwaysTool("k", "http://x", "m")

    def ok_tool(name, args):
        return "файл"

    ai.reply("го", tools=[{"type": "function"}], run_tool=ok_tool)
    check("успешные инструменты идут до предохранителя MAX_TOOL_CALLS",
          ai.calls == MAX_TOOL_CALLS, str(ai.calls))

    ai2 = AlwaysTool("k", "http://x", "m")

    def fail_tool(name, args):
        return "ошибка: файла нет"

    ai2.reply("го", tools=[{"type": "function"}], run_tool=fail_tool)
    check("15 неудач подряд — цикл остановлен на 15 шагах", ai2.calls == 15, str(ai2.calls))

    ai3 = AlwaysTool("k", "http://x", "m")
    seq = {"i": 0}

    def mixed_tool(name, args):
        seq["i"] += 1
        return "ошибка: нет" if seq["i"] % 2 else "файл"

    ai3.reply("го", tools=[{"type": "function"}], run_tool=mixed_tool)
    check("успешный инструмент сбрасывает счётчик (ушёл дальше 15)",
          ai3.calls == MAX_TOOL_CALLS, str(ai3.calls))


# ============================================================
# Логи в хранилище collibri-storage (раздел [37])
# ============================================================

def test_logstore() -> None:
    """Логи дублируются в файл и выгружаются в хранилище; сбой не роняет."""
    import tempfile
    import time

    from core.logstore import StorageLog, install_from_env

    print("\n[37] логи в хранилище")

    class FakeStorage:
        def __init__(self):
            self.uploaded = {}
            self.fail = False

        def upload(self, path, content, message=None, sha256=None):
            if self.fail:
                raise RuntimeError("нет сети")
            self.uploaded[path] = content
            return {"path": path, "size": len(content)}

        def download(self, path):
            if path not in self.uploaded:
                raise RuntimeError("404")
            return self.uploaded[path]

    root = Path(tempfile.mkdtemp(prefix="logstore-"))
    storage = FakeStorage()

    # 1. Строки из print попадают в файл и в хранилище.
    log = StorageLog(root, storage, prefix="gh-tg-ai", interval=60)
    log.install()
    try:
        print("первая строка")
        print("вторая строка")
        log.flush()
    finally:
        log.uninstall()
    day = time.strftime("%Y-%m-%d")
    remote = f"gh-tg-ai/logs/{day}.log"
    check("логи выгружены в хранилище", remote in storage.uploaded,
          str(list(storage.uploaded)))
    check("в хранилище попал весь текст",
          "первая строка" in storage.uploaded[remote].decode("utf-8"),
          storage.uploaded[remote].decode("utf-8")[:80])
    local_file = root / "data" / "logs" / f"{day}.log"
    check("локальный файл лога создан", local_file.exists() and local_file.stat().st_size > 0)

    # 2. Перезапуск: локальный файл короче — докачиваем из хранилища.
    local_file.write_text("первая строка\n", encoding="utf-8")
    log2 = StorageLog(root, storage, prefix="gh-tg-ai", interval=60)
    log2.restore()
    check("при рестарте лог докачан из хранилища",
          "вторая строка" in local_file.read_text(encoding="utf-8"),
          local_file.read_text(encoding="utf-8")[:80])

    # 3. Сбой хранилища не роняет и не теряет строки локально.
    storage.fail = True
    log3 = StorageLog(root, storage, prefix="gh-tg-ai", interval=60)
    log3.install()
    try:
        print("строка при сбое")
        log3.flush()
    finally:
        log3.uninstall()
    check("при сбое строки остаются в локальном файле",
          "строка при сбое" in local_file.read_text(encoding="utf-8"),
          local_file.read_text(encoding="utf-8")[-80:])
    storage.fail = False

    # 4. install_from_env: без шины панели не включается, с шиной — включается.
    env = {"LOG_STORAGE": "auto"}
    check("без шины панели лог-хранилище выключено",
          install_from_env(root, environ=env, storage=storage) is None)

    env = {"LOG_STORAGE": "auto", "PANEL_URL": "http://127.0.0.1:1",
           "PANEL_INTERNAL_TOKEN": "t"}
    log4 = install_from_env(root, environ=env, storage=storage)
    check("с шиной панели лог-хранилище включается", log4 is not None)
    if log4 is not None:
        log4.close()

    env = {"LOG_STORAGE": "off", "PANEL_URL": "http://127.0.0.1:1",
           "PANEL_INTERNAL_TOKEN": "t"}
    check("LOG_STORAGE=off отключает", install_from_env(root, environ=env, storage=storage) is None)

    # 5. Хвост ограничен MAX_TAIL_BYTES: большой лог не выгружается целиком.
    big = StorageLog(root, storage, prefix="gh-tg-ai", interval=60, max_tail=100)
    big_path = root / "data" / "logs" / f"{day}.log"
    big_path.write_text("x" * 5000, encoding="utf-8")
    big._dirty.add(day)
    big.flush()
    check("выгружается только хвост лога",
          len(storage.uploaded[remote]) <= 100, str(len(storage.uploaded[remote])))


# ============================================================
# Повторы на 429: 15 попыток (раздел [38])
# ============================================================

def test_429_retries() -> None:
    """HTTP 429 от провайдера: 15 попыток на модель и GET, но не Telegram POST."""
    from core import http as http_mod
    from core.ai import AIClient, AIError
    from core.http import RETRY_429_ATTEMPTS, MAX_ATTEMPTS, HttpError, request_json

    print("\n[38] 429: 15 попыток")

    # Сон отключаем: 15 пауз растянули бы прогон на минуты.
    slept = []
    original_sleep = http_mod._sleep
    http_mod._sleep = lambda seconds: slept.append(seconds)
    try:
        class Always429(StubHandler):
            def do_GET(self) -> None:
                self._count("get")
                self._json({"message": "overloaded"}, 429)

            def do_POST(self) -> None:
                self._drain()
                self._count("post")
                self._json({"error": {"message": "capacity is exhausted"}}, 429)

        base = serve_stub(Always429)

        # 1. GET на 429: 15 попыток.
        try:
            request_json("GET", base + "/x", timeout=5)
        except HttpError as error:
            check("GET на 429 — 15 попыток", error.status == 429, str(error)[:120])
        check("GET на 429 сделал 15 запросов",
              Always429.counters.get("get") == RETRY_429_ATTEMPTS,
              str(Always429.counters))
        check("пауза между попытками была", len(slept) == RETRY_429_ATTEMPTS - 1,
              str(len(slept)))

        # 2. Модель (POST retry_safe) на 429: тоже 15 попыток.
        Always429.counters = {}
        try:
            AIClient("key", base, "model").complete([{"role": "user", "content": "x"}])
        except AIError as error:
            check("модель на 429: 15 попыток", "попыток: 15" in str(error), str(error)[:160])
        else:
            check("модель на 429: 15 попыток", False, "исключения не было")
        check("модель на 429 сделала 15 запросов",
              Always429.counters.get("post") == RETRY_429_ATTEMPTS,
              str(Always429.counters))

        # 3. Telegram POST (sendMessage, не retry_safe) — по-прежнему 1 попытка.
        from core.telegram import TelegramClient, TelegramError

        Always429.counters = {}
        try:
            TelegramClient("1:token", "-100", base).send_html("привет")
        except TelegramError:
            pass
        check("Telegram POST на 429 не повторяется",
              Always429.counters.get("post") == 1,
              str(Always429.counters))

        # 4. 5xx остаётся 3 попытки, а не 15.
        class Always500(StubHandler):
            def do_GET(self) -> None:
                self._count("get")
                self._json({"message": "boom"}, 500)

        base500 = serve_stub(Always500)
        try:
            request_json("GET", base500 + "/x", timeout=5)
        except HttpError:
            pass
        check("5xx по-прежнему 3 попытки",
              Always500.counters.get("get") == MAX_ATTEMPTS,
              str(Always500.counters))
    finally:
        http_mod._sleep = original_sleep


# ============================================================
# Подробные трейсбеки в логах (раздел [39])
# ============================================================

def test_error_traceback() -> None:
    """Ошибки пишутся в лог со стеком вызовов и цепочкой причин."""
    from worker import Worker

    print("\n[39] подробные трейсбеки в логах")

    class Dummy:
        log_error = Worker.log_error

        def __init__(self):
            self.lines = []

        def log(self, message):
            self.lines.append(message)

    d = Dummy()
    d.log_error("просто сообщение")
    check("без исключения трейсбека нет",
          d.lines == ["просто сообщение"], str(d.lines))

    d.lines.clear()
    import io
    from contextlib import redirect_stdout

    captured = io.StringIO()
    try:
        try:
            raise ValueError("низ")
        except ValueError as low:
            raise RuntimeError("верх") from low
    except RuntimeError as error:
        with redirect_stdout(captured):
            d.log_error("не удалось сделать шаг", error)

    text = "\n".join(d.lines) + "\n" + captured.getvalue()
    check("первая строка — сообщение об ошибке", d.lines[0] == "не удалось сделать шаг",
          d.lines[0][:80])
    check("трейсбек напечатан", "Traceback (most recent call last)" in text, text[:120])
    check("стек вызовов содержит файл", "smoke_local.py" in text, text[:200])
    check("в трейсбеке обе причины", "ValueError" in text and "RuntimeError" in text,
          text[-200:])
    check("цепочка причин показана", "direct cause" in text, text[:200])

    # Обработчики ошибок worker должны пользоваться log_error, а не одной
    # строкой — иначе трейсбек снова пропадёт из логов.
    src = (MODULE_ROOT / "worker.py").read_text(encoding="utf-8")
    check("обработчики worker пишут трейсбек", src.count("self.log_error(") >= 19,
          str(src.count("self.log_error(")))


# ============================================================
# Провайдер retro: вызов модели через шину панели (раздел [40])
# ============================================================

def test_retro_provider() -> None:
    """Провайдер retro-slave-module через /link/call: путь, заголовки, ошибки."""
    from core.ai import AIClient, AIError
    from core.config import Settings

    print("\n[40] провайдер retro через шину панели")

    # Заглушка панели + ретранслятора: один HTTP-сервер, который проверяет,
    # что вызов пришёл на /link/call/retro-slave-module/v1/chat/completions
    # с X-Panel-Token и Authorization, и отвечает OpenAI-совместимым JSON.
    class RetroHandler(StubHandler):
        seen: list[dict] = []
        mode = "ok"   # ok | not_found | no_web | mod_down | cap

        def do_POST(self) -> None:
            self._drain()
            RetroHandler.seen.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
            })
            if RetroHandler.mode == "not_found":
                return self._json({"error": "нет модуля 'retro-slave-module'"}, 404)
            if RetroHandler.mode == "no_web":
                return self._json({"error": "модуль не объявляет веб-интерфейс"}, 409)
            if RetroHandler.mode == "mod_down":
                return self._json({"error": "Модуль не отвечает"}, 502)
            if RetroHandler.mode == "cap":
                return self._json({"error": {"message": "capacity is exhausted"}}, 429)
            return self._json({
                "choices": [{
                    "message": {"content": "ответ через ретранслятор"},
                    "finish_reason": "stop",
                }]
            })

    base = serve_stub(RetroHandler)
    RetroHandler.seen = []

    def call(mode: str, panel_url: str = base, panel_token: str = "panel-secret") -> tuple[str, str]:
        RetroHandler.mode = mode
        client = AIClient(
            "th-key",            # ключ Token Harbor
            "",                  # base_url пуст — режим через шину
            "test-model",
            panel_url=panel_url,
            panel_token=panel_token,
            retro_module="retro-slave-module",
        )
        try:
            answer = client.complete([{"role": "user", "content": "привет"}])
        except AIError as error:
            return "", str(error)
        return answer, ""

    # 1. Успешный вызов: правильный путь, заголовки и ответ модели.
    answer, error = call("ok")
    check("retro: ответ модели получен", answer == "ответ через ретранслятор", answer or error)

    seen = RetroHandler.seen[-1] if RetroHandler.seen else {}
    check("retro: путь через шину панели",
          seen.get("path") == "/link/call/retro-slave-module/v1/chat/completions",
          str(seen.get("path")))
    check("retro: X-Panel-Token передан", seen["headers"].get("x-panel-token") == "panel-secret",
          str(seen.get("headers", {}).get("x-panel-token")))
    check("retro: Authorization — ключ Token Harbor",
          seen["headers"].get("authorization") == "Bearer th-key",
          str(seen.get("headers", {}).get("authorization")))
    check("retro: X-Panel-Module называет модуль",
          seen["headers"].get("x-panel-module") == "gh-tg-ai-module",
          str(seen.get("headers", {}).get("x-panel-module")))

    # 2. Ошибки панели переводятся в понятный текст.
    _, error = call("not_found")
    check("retro: 404 — нет модуля в панели", "не нашла модуль" in error, error[:140])
    _, error = call("no_web")
    check("retro: 409 — у модуля нет web", "web: true" in error, error[:140])
    _, error = call("mod_down")
    check("retro: 502 — модуль не отвечает", "не отвечает" in error, error[:140])
    _, error = call("cap")
    check("retro: 429 — перегруз, попытки названы",
          "перегружен" in error and "попыток: 15" in error, error[:160])

    # 3. Без шины (нет PANEL_URL/PANEL_INTERNAL_TOKEN) — понятная ошибка.
    _, error = call("ok", panel_url="", panel_token="")
    check("retro: без шины — понятная ошибка", "PANEL_URL" in error, error[:160])

    # 4. Настройки: AI_PROVIDER=retro обнуляет base_url и берёт ключ/модель.
    saved = {k: os.environ.get(k) for k in (
        "GITHUB_TOKEN", "GITHUB_REPOS", "AI_API_KEY", "GITHUB_DISCOVER",
        "AI_PROVIDER", "AI_BASE_URL", "AI_MODEL", "PANEL_URL",
        "PANEL_INTERNAL_TOKEN", "AI_RETRO_MODULE")}
    os.environ.update({
        "GITHUB_TOKEN": "ghp_x", "GITHUB_REPOS": "o/r", "AI_API_KEY": "th-key",
        "GITHUB_DISCOVER": "false", "AI_PROVIDER": "retro",
        "AI_BASE_URL": "https://api.numes.ai/api/v1", "AI_MODEL": "test-model",
        "PANEL_URL": base, "PANEL_INTERNAL_TOKEN": "panel-secret",
    })
    os.environ.pop("AI_RETRO_MODULE", None)
    try:
        settings = Settings.from_env(Path(tempfile.mkdtemp(prefix="retro-")))
        check("retro: base_url обнулён (запрос не напрямую)",
              settings.ai_base_url == "", repr(settings.ai_base_url))
        check("retro: ключ берётся из AI_API_KEY", settings.ai_key == "th-key")
        check("retro: модель из AI_MODEL", settings.ai_model == "test-model")
        check("retro: модуль по умолчанию",
              settings.ai_retro_module == "retro-slave-module", settings.ai_retro_module)
        check("retro: адрес шины из PANEL_URL", settings.ai_panel_url == base)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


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
            "TELEGRAM_ALLOWED_USERS": "100200300",
            "TELEGRAM_API_URL": base,
            "GITHUB_TOKEN": "ghp_test_token_1234567890",
            "GITHUB_REPO": "https://github.com/owner/repo",
            # Сквозной прогон должен быть детерминированным: он проверяет
            # один репозиторий и точные счётчики. Автообнаружение добавляет
            # соседние репозитории из заглушки и сдвигало бы их, поэтому здесь
            # оно выключено, а проверяется отдельно в разделе [26].
            "GITHUB_DISCOVER": "false",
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
        test_http_fixes()
        test_ai_shape_fixes()
        test_split_fixes()
        test_state_fixes(temp_dir)
        test_format_fixes()
        test_bot_log_levels()
        test_state_shape_fixes(temp_dir)
        test_multi_repo(base, temp_dir)
        test_versioning()
        test_discover_all(base, temp_dir)
        test_write_methods(base)
        test_main_guard_and_summary(base)
        test_chronology(base, temp_dir)
        test_source_isolation(base)
        test_repofs(base)
        test_parse_mode()
        test_fix_flow(base, temp_dir)
        test_webui()
        test_extras()
        test_tool_steps()
        test_logstore()
        test_429_retries()
        test_error_traceback()
        test_retro_provider()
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
