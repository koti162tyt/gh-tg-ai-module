"""Логика модуля, отделённая от запуска.

Worker ничего не знает про сигналы, stdin и код выхода — этим занимается
точка входа bot.py. Так логику можно прогнать в тесте без процессов и таймеров.

Один тик:
    1. GitHub отдаёт последние события включённых типов;
    2. события, чьи отпечатки уже в state.json, пропускаются;
    3. для нового события спрашивается сводка у нейросети;
    4. собирается HTML-сообщение и уходит в Telegram;
    5. отпечаток помечается отправленным.

Порядок «сначала отправили, потом пометили» важен: если процесс упадёт между
шагами, событие лучше отправить дважды, чем потерять совсем.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time

# Пакет core лежит рядом с этим файлом: путь считаем от файла, а не от cwd,
# потому что панель может запустить процесс из любого каталога.
MODULE_ROOT = os.path.dirname(os.path.abspath(__file__))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from core.ai import AIClient, AIError, FIX_SYSTEM_PROMPT, parse_summary
from core.config import Settings
from core.format import build_error_notice, build_message
from core.github import GitHubClient, Issue
from core.repofs import (
    FS_TOOLS,
    Draft,
    FsError,
    RepoFS,
    discard_draft,
    edit_file,
    show_draft,
    write_file,
)
from core.state import State
from core.telegram import TelegramClient, TelegramError

# Сколько событий за один тик максимум обрабатываем. При первом запуске
# история пуста, и без предела в чат улетело бы сразу 30 сообщений.
MAX_PER_TICK = 5

# Как часто повторять автообнаружение репозиториев. Список меняется редко,
# а /user/repos на каждый тик зря тратил бы лимит GitHub (5000 запросов в час).
DISCOVERY_INTERVAL_SECONDS = 15 * 60

# Репозиторий в команде: /fix @owner/repo задача или /fix owner/repo задача.
_REPO_TOKEN = re.compile(r"^@?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:\s+(.*))?$", re.S)

# Каркас модуля для /newmod (Р-11): минимум, чтобы репозиторий сразу был
# рабочим модулем панели.
MODULE_TEMPLATE = {
    "module.yaml": (
        "name: \"{name}\"\n"
        "description: \"{description}\"\n"
        "entry: bot.py\n\n"
        "env:\n"
        "  EXAMPLE_TOKEN:\n"
        "    required: true\n"
        "    secret: true\n"
        "    description: \"токен доступа\"\n"
    ),
    "requirements.txt": "# Зависимости модуля.\n",
    ".gitignore": "data/\n*.log\n.env\n__pycache__/\n.venv/\n",
    "bot.py": (
        "\"\"\"Точка входа модуля.\"\"\"\n\n"
        "from __future__ import annotations\n\n"
        "import os\n"
        "import sys\n"
        "import time\n\n"
        "def main() -> int:\n"
        "    token = (os.getenv(\"EXAMPLE_TOKEN\") or \"\").strip()\n"
        "    if not token:\n"
        "        print(\"[module] не задан EXAMPLE_TOKEN\", flush=True)\n"
        "        return 1\n"
        "    print(\"[module] старт\", flush=True)\n"
        "    while True:\n"
        "        time.sleep(60)\n\n"
        "if __name__ == \"__main__\":\n"
        "    sys.exit(main())\n"
    ),
    "README.md": "# {name}\n\n{description}\n",
}


class Worker:
    """Опрашивает GitHub и отправляет уведомления в Telegram."""

    def __init__(
        self,
        settings: Settings,
        *,
        github: GitHubClient | None = None,
        telegram: TelegramClient | None = None,
        ai: AIClient | None = None,
        state: State | None = None,
    ) -> None:
        self.settings = settings
        self.github = github or GitHubClient(
            settings.github_token, settings.github_api_url
        )
        # Список репозиториев изменяемый: create_repo добавляет созданный
        # репозиторий сюда, чтобы он начал опрашиваться без перезапуска.
        self.repos: list[str] = list(settings.github_repos)
        # Telegram не обязателен: без токена модуль работает через веб-чат
        # (core/webui.py), а Telegram-канал просто выключен.
        self.telegram_enabled = bool(settings.telegram_token.strip())
        self.telegram = telegram or TelegramClient(
            settings.telegram_token,
            settings.telegram_allowed_users,
            settings.telegram_api_url,
        )
        self.ai = ai or AIClient(
            settings.ai_key,
            settings.ai_base_url,
            settings.ai_model,
            temperature=settings.ai_temperature,
            max_tokens=settings.ai_max_tokens,
            timeout=settings.ai_timeout,
            language=settings.ai_language,
            panel_url=settings.ai_panel_url,
            panel_token=settings.ai_panel_token,
            retro_module=settings.ai_retro_module,
        )
        self.state = state or State.load(settings.state_path)

        # Счётчики для финальной строки в лог: по ним видно, что модуль жил.
        self.polls = 0
        self.sent = 0
        self.skipped = 0
        self.failed = 0
        self.ai_failures = 0

        # Отметка времени первой проверки: всё, что старше неё, при первом
        # запуске молча принимается как «история» и не отправляется.
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Первый опрос на пустой истории: без этого в новый чат прилетело бы
        # тридцать последних issue репозитория.
        self.baselined = False

        # Время последнего автообнаружения: список репозиториев обновляется
        # не каждый тик, а раз в DISCOVERY_INTERVAL_SECONDS.
        self.last_discovery = 0.0

        # Сколько сообщений принято из чата за всё время. Для /status.
        self.received = 0

        # История разговора по каждому человеку (role/content). Загружается с
        # диска из state.sessions, чтобы пережить перезапуск панели; в промпт
        # модели уходят последние 8 реплик.
        self.history: dict[int, list[dict[str, str]]] = {}
        for who, turns in (self.state.sessions or {}).items():
            try:
                key = int(who)
            except (TypeError, ValueError):
                continue
            self.history[key] = [dict(t) for t in turns][-8:]

        # Виртуальная файловая система поверх GitHub: ИИ читает репозитории
        # командами ls / cd / cat / pwd. Список репозиториев — callable,
        # потому что автообнаружение меняет его на лету.
        self.repofs = RepoFS(self.github, lambda: self.repos)

        # Текущий каталог у каждого человека свой: один сидит в одном
        # репозитории, другой в другом, и переходы не должны путаться.
        self.cwd: dict[int, str] = {}

        # Черновик правок у каждого человека свой: ИИ копит write_file/edit_file
        # в памяти, пока не опубликуем в ветку и PR. Так человек видит сводку
        # до того, как что-то уедет в GitHub.
        self.drafts: dict[int, Draft] = {}

        # Куда отправлять короткие ответы: Telegram или веб-интерфейс.
        # У веба нет chat_id, поэтому ответ копится в web_outbox, а веб
        # забирает его из результата /api/chat. По умолчанию — Telegram.
        self.web_outbox: list[dict] = []
        # Уведомления о событиях GitHub, когда Telegram выключен: показываются
        # в веб-чате вместо отправки в Telegram.
        self.web_events: list[dict] = []
        # Монотонный счётчик событий: по нему веб отличает новые от старых
        # для живого обновления (long polling /api/events).
        self.event_seq = 0
        self.web_reply_target: int | None = None

        # Идентификатор «веб-пользователя» для истории/черновика. Отдельный
        # от Telegram: у веба нет настоящего user id.
        self.WEB_USER = 0

        # Выбранный репозиторий для /fix: owner/repo на каждого собеседника.
        # Если не выбран — /fix берёт первый из доступных (и говорит об этом).
        self.selected_repo: dict[int, str] = {}

        # Гость в вебе (только чтение): задаётся WEB_GUEST_TOKEN. Такой
        # пользователь может смотреть и спрашивать, но не /fix, /stop, /new.
        # Флаг thread-local: веб-сервер многопоточный, и роль одного запроса
        # не должна протекать в другой.
        self._local = threading.local()

    # ---------- служебное ----------

    def log(self, message: str) -> None:
        if self.settings.log_level == "debug" or not message.startswith("debug:"):
            print(f"[worker] {message}", flush=True)

    def log_error(self, message: str, error: BaseException | None = None) -> None:
        """Пишет ошибку и подробный трейсбек: весь стек и цепочку причин.

        Одна строка «...: ошибка» не говорит, ГДЕ именно она возникла. При
        разборе сбоя по логу (из панели или из хранилища) нужен стек вызовов
        и вложенные причины (`raise ... from ...`), иначе остаётся только
        переспрашивать. Трейсбек идёт в тот же поток, что и остальной лог,
        поэтому попадает и в панель, и в хранилище.
        """
        self.log(message)
        if error is None:
            return
        import traceback

        details = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        ).rstrip()
        for line in details.splitlines():
            print(f"[worker]   {line}", flush=True)

    # ---------- входящий канал ----------

    def allowed_user(self, user_id: int) -> bool:
        """Пускать ли этого человека к командам (Р-8).

        Пустой белый список значит «никому нельзя». Иначе любой, кто нашёл
        бота в Telegram, смог бы менять код в репозитории.
        """
        return int(user_id) in self.settings.telegram_allowed_users

    def poll_updates(self) -> int:
        """Забирает новые сообщения из чата и продвигает отметки в state.

        Порядок отметок важен и неочевиден:
          taken — двигаем СРАЗУ после приёма пачки. Иначе падение до
            сохранения offset приведёт к повторной выдаче всей пачки.
          offset — двигаем после того, как сообщение разобрано. Иначе
            падение потеряет его навсегда.

        Пока разбора нет (следующая правка), считаем пачку обработанной:
        иначе при первом же запуске накопленные сообщения выдавались бы
        вечно. Это временно и будет заменено на разбор.
        """
        inbox = self.state.inbox
        offset = int(inbox.get("offset") or 0)

        updates = self.telegram.get_updates(offset=offset + 1, timeout=25)
        if not updates:
            return 0

        # Максимальный update_id в пачке — до него мы её «взяли».
        highest = max(int(item.get("update_id") or 0) for item in updates)
        inbox["taken"] = max(int(inbox.get("taken") or 0), highest)
        self.state.dirty = True
        self.state.save()

        accepted = 0
        for item in updates:
            update_id = int(item.get("update_id") or 0)
            if str(update_id) in inbox.get("ids", {}):
                continue

            callback = item.get("callback_query")
            if callback:
                # Нажатие кнопки подтверждения. Автор — callback.from, а не
                # message.from: у нажатия своего message нет.
                cb_id = callback.get("id")
                cb_from = (callback.get("from") or {}).get("id")
                cb_data = str(callback.get("data") or "")
                if cb_id:
                    try:
                        self.telegram.answer_callback(str(cb_id), "Обрабатываю")
                    except Exception:
                        pass
                if cb_from is not None:
                    if not self.allowed_user(cb_from):
                        self.log(f"кнопка от {cb_from} отклонена: нет в белом списке")
                    else:
                        accepted += 1
                        try:
                            self.handle_callback(int(cb_from), cb_data)
                        except Exception as error:
                            self.failed += 1
                            self.log_error(f"не смог обработать кнопку от {cb_from}: {error}", error)
                inbox.setdefault("ids", {})[str(update_id)] = int(time.time())
                inbox["offset"] = max(int(inbox.get("offset") or 0), update_id)
                self.state.dirty = True
                self.state.save()
                continue

            message = item.get("message") or {}
            sender = (message.get("from") or {}).get("id")
            if sender is None:
                continue

            if not self.allowed_user(sender):
                # Чужое сообщение не разбираем и не тратим на него модель.
                self.log(f"сообщение от {sender} отклонено: нет в белом списке")
            else:
                accepted += 1
                text = (message.get("text") or "").strip()
                if text:
                    self.log(f"принято от {sender}: {text[:60]}")
                    try:
                        self.handle_command(int(sender), text)
                    except Exception as error:
                        # Ответ не должен ронять тик и мешать уведомлениям.
                        self.failed += 1
                        self.log_error(f"не смог ответить {sender}: {error}", error)

            inbox.setdefault("ids", {})[str(update_id)] = int(time.time())
            inbox["offset"] = max(int(inbox.get("offset") or 0), update_id)
            self.state.dirty = True
            self.state.save()

        self.received += accepted
        return len(updates)

    # ---------- команды из чата ----------

    def handle_command(self, sender: int, text: str) -> None:
        """Разбирает сообщение: слэш-команда или свободный текст (Р-7).

        Слэш-команды — предсказуемые действия, свободный текст — разговор с
        моделью. Ответ уходит в личку тому, кто написал.
        """
        raw = text.strip()
        lowered = raw.lower()
        command = lowered.split()[0] if lowered else ""
        args = raw[len(command):].strip()

        # Гость (роль только чтение) не может менять ничего: ни /fix, ни
        # /stop, ни создавать репозитории. Чтение и вопрос — можно.
        write_commands = {
            "/stop", "/start", "/fix", "/new", "/newmod", "/cancel", "/publish",
        }
        if self.guest and command in write_commands:
            self.send_reply(sender, "Гостевой доступ только на чтение: эта команда недоступна.")
            return

        if command == "/stop":
            self.state.set_actions(False, by=sender)
            self.log(f"действия остановлены командой /stop от {sender}")
            self.send_reply(sender, "Действия остановлены. Уведомления продолжаю присылать. Включить: /start")
            return

        if command == "/start":
            self.state.set_actions(True, by=sender)
            self.log(f"действия включены командой /start от {sender}")
            self.send_reply(sender, "Действия включены. Уведомления идут.")
            return

        if command == "/status":
            self.send_reply(sender, self.status_text())
            return

        if command in ("/help", "/помощь"):
            self.send_reply(sender, self.help_text())
            return

        if command == "/repos":
            self.send_reply(sender, self.repos_text())
            return

        if command == "/issues":
            self.send_reply(sender, self.listing_text(sender, "issues", args))
            return

        if command == "/prs":
            self.send_reply(sender, self.listing_text(sender, "prs", args))
            return

        if command == "/repo":
            self.send_reply(sender, self.select_repo(sender, args))
            return

        if command == "/reset":
            self.state.clear_session(sender)
            self.history.pop(sender, None)
            self.send_reply(sender, "Контекст разговора очищен. Начинаем с чистого листа.")
            return

        if command in ("/new", "/newmod"):
            self.create_repo_command(sender, args, with_module=(command == "/newmod"))
            return

        if command == "/fix":
            if not self.state.actions_enabled():
                self.send_reply(sender, "Действия остановлены (/stop). Включи: /start, потом повтори /fix.")
                return
            task = args
            if not task:
                self.send_reply(sender, "Напиши задачу после команды: /fix почини опечатку в README")
                return
            self.handle_fix(sender, task)
            return

        if command == "/draft":
            self.send_reply(sender, self.show_draft_text(sender))
            return

        if command == "/cancel":
            if self.guest:
                self.send_reply(sender, "Гостевой доступ только на чтение.")
                return
            self.drafts.pop(sender, None)
            self.send_reply(sender, "Черновик правок очищен. В GitHub ничего не уходило.")
            return

        if command == "/publish":
            self.publish_draft(sender)
            return

        # Свободный текст — отвечает модель. Это разговор, а не действие.
        # Модель может листать репозитории инструментами ls / cd / cat / pwd.
        try:
            answer = self.ai.reply(
                raw,
                history=self.history.get(sender, []),
                tools=FS_TOOLS,
                run_tool=lambda name, args: self.run_fs_tool(sender, name, args),
            )
        except Exception as error:
            self.log_error(f"модель не ответила {sender}: {error}", error)
            self.send_reply(sender, f"Не смог ответить: {error}")
            return
        self.remember(sender, "user", raw)
        self.remember(sender, "assistant", answer)
        self.send_reply(sender, answer)

    # ---------- история разговора (на диске) ----------

    def remember(self, sender: int, role: str, content: str) -> None:
        """Дописывает реплику в историю: память worker и state.json.

        На диске — чтобы разговор пережил перезапуск панели. В промпт модели
        уходят только последние 8 реплик (см. AIClient.reply).
        """
        self.history.setdefault(sender, []).extend(
            [{"role": role, "content": content}]
        )
        self.history[sender] = self.history[sender][-8:]
        try:
            self.state.add_turn(sender, role, content)
        except Exception as error:
            self.log_error(f"история не сохранена: {error}", error)

    # ---------- команды чтения и создания ----------

    def repos_text(self) -> str:
        """Список репозиториев в опросе; выбранный помечен звёздочкой."""
        if not self.repos:
            return "Репозиториев в опросе нет."
        lines = ["Репозитории в опросе:"]
        for repo in self.repos:
            lines.append("  " + repo)
        return "\n".join(lines)

    def select_repo(self, sender: int, args: str) -> str:
        """/repo — показать текущий выбор, /repo owner/name — выбрать для /fix."""
        current = self.selected_repo.get(sender)
        wanted = (args or "").strip().lstrip("@")
        if not wanted:
            if not current:
                return ("Репозиторий для /fix не выбран — берётся первый из доступных. "
                        "Выбрать: /repo owner/repo")
            return f"Выбранный репозиторий: {current}. Сбросить: /repo auto"
        if wanted.lower() == "auto":
            self.selected_repo.pop(sender, None)
            return "Выбор репозитория сброшен — /fix снова берёт первый доступный."
        match = None
        for repo in self.repos:
            if repo == wanted or repo.split("/")[-1] == wanted:
                match = repo
                break
        if not match:
            return (
                f"Репозиторий {wanted!r} не найден в опросе. "
                f"Доступны: {', '.join(self.repos) or '(список пуст)'}"
            )
        self.selected_repo[sender] = match
        return f"Выбран репозиторий для /fix: {match}"

    def listing_text(self, sender: int, kind: str, args: str) -> str:
        """/issues и /prs: короткий список открытых (или с аргументом owner/repo)."""
        if args.strip():
            match = _REPO_TOKEN.match(args.strip())
            repo = match.group(1) if match else None
        else:
            repo = self.selected_repo.get(sender) or (self.repos[0] if self.repos else None)
        if not repo:
            return "Репозиториев в опросе нет."
        if repo not in self.repos and repo.split("/")[-1] not in [r.split("/")[-1] for r in self.repos]:
            return f"Репозиторий {repo!r} не в опросе."
        try:
            if kind == "issues":
                rows = self.github.list_issues(repo, state="open", limit=10)
                title = "Открытые issues"
            else:
                rows = self.github.list_pulls(repo, state="open", limit=10)
                title = "Открытые PR"
        except Exception as error:
            return f"Не смог получить список: {error}"
        if not rows:
            return f"{title} в {repo}: пусто."
        lines = [f"{title} в {repo}:"]
        for row in rows:
            number = row.get("number", "?")
            name = " ".join(str(row.get("title") or "").split())[:90]
            user = ((row.get("user") or {}).get("login")) or "—"
            if kind == "prs":
                head = ((row.get("head") or {}).get("ref")) or ""
                lines.append(f"  #{number} {name} — {user}" + (f" (ветка {head})" if head else ""))
            else:
                lines.append(f"  #{number} {name} — {user}")
        return "\n".join(lines)

    def create_repo_command(self, sender: int, args: str, with_module: bool) -> None:
        """/new <имя> — пустой репозиторий; /newmod <имя> — сразу с каркасом модуля."""
        if not self.state.actions_enabled():
            self.send_reply(sender, "Действия остановлены (/stop). Включи: /start.")
            return
        name = (args or "").strip().split()[0] if (args or "").strip() else ""
        if not name:
            self.send_reply(
                sender,
                "Укажи имя: /new my-bot — пустой репозиторий; "
                "/newmod my-bot — сразу с каркасом модуля.",
            )
            return
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name):
            self.send_reply(sender, "Имя репозитория: латиница, цифры, точка, дефис, подчёркивание.")
            return
        try:
            created = self.create_repo(name, private=True, description=(args or "")[len(name):].strip())
        except Exception as error:
            self.send_reply(sender, f"Не смог создать репозиторий: {error}")
            return
        if not with_module:
            self.send_reply(sender, f"Репозиторий {created} создан (приватный, с README) и добавлен в опрос.")
            return
        # Каркас модуля: один коммит в main нового репозитория. Это main
        # репозитория, который мы только что создали сами: Р-14 разрешает
        # запись только в ветки, поэтому коммитим в ветку от main? Нет —
        # новый пустой репозиторий без ветки: коммит в main напрямую запрещён
        # _forbid_protected_write, поэтому создаём ветку и PR невозможно без
        # базы. Создаём ветку ai/module от main, коммитим каркас и открываем PR.
        try:
            template = {
                path: text.format(name=created.split("/")[-1], description="Модуль панели")
                for path, text in MODULE_TEMPLATE.items()
            }
            branch = "ai/module-init"
            self.github.create_branch(created, branch, from_branch="main")
            self.github.commit_files(created, branch, template, "Каркас модуля (Р-11)")
            number = self.github.open_pull(
                created, title="Каркас модуля", head=branch, base="main",
                body="Создано ИИ из Telegram: /newmod. Файлы: " + ", ".join(sorted(template)),
            )
            self.send_reply(
                sender,
                f"Репозиторий {created} создан с каркасом: module.yaml, bot.py, README.md, "
                f"requirements.txt, .gitignore. Открыт PR #{number} — смерджи, и модуль готов.",
            )
        except Exception as error:
            self.send_reply(
                sender,
                f"Репозиторий {created} создан, но каркас не закоммичен: {error}",
            )

    # ---------- /fix: правки ИИ и публикация в ветку ----------

    def handle_fix(self, sender: int, task: str) -> None:
        """Просит модель сделать правки в черновике, потом публикует в ветку и PR.

        Правки идут только в черновик (в памяти), GitHub не трогается, пока
        модель не закончит. После публикации — сводка с кнопками «Да/Нет»;
        мердж в main только по «Да» и зелёному CI (Р-13, Р-16).

        Репозиторий: явно в задаче (/fix @owner/repo задача), иначе выбранный
        через /repo, иначе первый в опросе.
        """
        task = task.strip()
        repo = None
        match = _REPO_TOKEN.match(task)
        if match:
            wanted = match.group(1)
            rest = (match.group(2) or "").strip()
            for candidate in self.repos:
                if candidate == wanted or candidate.split("/")[-1] == wanted:
                    repo = candidate
                    break
            if repo is None:
                self.send_reply(
                    sender,
                    f"Репозиторий {wanted!r} не в опросе. Доступны: "
                    f"{', '.join(self.repos) or '(список пуст)'}",
                )
                return
            task = rest or task
        if repo is None:
            repo = self.selected_repo.get(sender) or (self.repos[0] if self.repos else None)
        if not repo:
            self.send_reply(sender, "Нет репозиториев для правки: сначала /new или настрой GITHUB_REPOS.")
            return

        self.drafts[sender] = Draft()
        # Модель должна знать, какой репозиторий правит: путь /0/repo/<имя>.
        short = repo.split("/")[-1]
        self.cwd[sender] = f"/0/repo/{short}"
        self.send_reply(sender, f"Берусь. Репозиторий: {repo}. Читаю и правлю файлы...")

        try:
            answer = self.ai.reply(
                task,
                history=[],
                tools=FS_TOOLS,
                run_tool=lambda name, args: self.run_fs_tool(sender, name, args),
                system=FIX_SYSTEM_PROMPT,
                max_steps=15,
            )
        except Exception as error:
            self.log_error(f"/fix модель не ответила {sender}: {error}", error)
            self.send_reply(sender, f"Модель не смогла: {error}")
            return

        self.remember(sender, "user", f"/fix {task}")
        self.remember(sender, "assistant", answer[:1000])

        draft = self.drafts.get(sender)
        if draft is None or draft.empty:
            self.send_reply(
                sender,
                "Готово, но правок нет: модель ничего не изменила. Ответ:\n" + answer[:1500],
            )
            return

        self.send_reply(sender, answer[:1500])
        self.publish_draft(sender)

    def show_draft_text(self, sender: int) -> str:
        draft = self.drafts.get(sender)
        if draft is None or draft.empty:
            return "Черновик пуст — правок нет."
        lines = [f"Черновик ({draft.repo}):"]
        for path, content in sorted(draft.files.items()):
            lines.append(f"  {path} — {len(content)} символов")
        lines.append("Опубликовать: /publish. Очистить: /cancel")
        return "\n".join(lines)

    def publish_draft(self, sender: int) -> None:
        """Публикует черновик: ветка ai/*, один коммит, PR, сводка с кнопками."""
        draft = self.drafts.get(sender)
        if draft is None or draft.empty:
            self.send_reply(sender, "Черновик пуст — публиковать нечего.")
            return
        if not self.state.actions_enabled():
            self.send_reply(sender, "Действия остановлены (/stop). Включи: /start.")
            return

        repo = draft.repo
        branch = f"ai/fix-{time.strftime('%m%d-%H%M%S')}"
        title = f"Правка ИИ: {', '.join(list(draft.files)[:3])}"

        try:
            # Ветка от default-ветки репозитория. Если имя занято — берём его.
            default_branch = self.repofs._branch(repo)
            try:
                self.github.create_branch(repo, branch, from_branch=default_branch)
            except Exception as error:
                if "уже существует" not in str(error):
                    raise
            commit_sha = self.github.commit_files(
                repo, branch, draft.files,
                "ИИ: правка из чата\n\n" + ", ".join(sorted(draft.files)),
            )
            number = self.github.open_pull(
                repo, title=title, head=branch, base=default_branch,
                body="Правка, предложенная ИИ из Telegram.\n\nФайлы: " + ", ".join(sorted(draft.files)),
            )
        except Exception as error:
            self.failed += 1
            self.log_error(f"публикация черновика не удалась: {error}", error)
            self.send_reply(sender, f"Не смог опубликовать: {error}")
            return

        self.drafts[sender] = Draft()

        # Сводка перед мерджем (Р-13): файлы, строки, статус проверок.
        try:
            summary = self.github.summarize_pull(repo, number).as_text()
        except Exception as error:
            summary = f"PR #{number} создан, сводка недоступна: {error}"

        plan_id = str(time.time_ns())
        entry = {
            "repo": repo, "branch": branch, "pr": number, "title": title,
            "files": sorted(draft.files), "commit": commit_sha, "sender": sender,
        }
        self.state.add_pending(plan_id, entry)

        text = (
            f"Готово. PR #{number} в {repo}\n"
            f"Ветка: {branch}\n"
            f"{summary}\n\n"
            "Слить в main? Ответь кнопкой (действует 30 минут)."
        )
        if sender == self.WEB_USER:
            # Веб: кнопок Telegram нет, план возвращается в ответе API.
            self.web_outbox.append(
                {"text": text, "plan": {"plan_id": plan_id, "title": title}}
            )
            return
        try:
            self.telegram.send_with_markup(
                text,
                [[("Да, слить", f"ok:{plan_id}"), ("Нет", f"no:{plan_id}")]],
                to=sender,
            )
        except Exception as error:
            self.log_error(f"сводка с кнопками не отправлена: {error}", error)
            self.send_reply(sender, text)

    def handle_callback(self, sender: int, data: str) -> None:
        """Нажатие кнопки под сводкой: ok:<plan_id> или no:<plan_id>."""
        if ":" not in data:
            return
        action, plan_id = data.split(":", 1)

        entry = self.state.get_pending(plan_id)
        if entry is None:
            self.send_reply(sender, "Этот план истёк или уже выполнен. Отправь /fix ещё раз.")
            return
        if int(entry.get("sender") or 0) not in (0, sender):
            self.send_reply(sender, "Этот план создан другим человеком.")
            return

        if action == "no":
            self.state.drop_pending(plan_id)
            self.send_reply(sender, f"Ок, PR #{entry.get('pr')} не сливаю. Ветка осталась, можно закрыть вручную.")
            return

        if action == "ok":
            if not self.state.actions_enabled():
                self.send_reply(sender, "Действия остановлены (/stop). Сначала /start.")
                return
            repo = str(entry.get("repo"))
            number = int(entry.get("pr") or 0)
            try:
                result = self.github.merge_pull(repo, number)
            except Exception as error:
                self.log_error(f"мердж PR #{number} отклонён: {error}", error)
                self.send_reply(sender, f"Мердж отклонён: {error}")
                return
            self.state.drop_pending(plan_id)
            self.send_reply(sender, f"PR #{number} смерджен в main. Коммит {str(result)[:10]}")

    def send_reply(self, chat_id: int, text: str) -> None:
        """Отправляет ответ в личку одному человеку. Ошибка не роняет тик.

        parse_mode=None: это обычный текст, а не наша HTML-разметка. В ответе
        модели или команды встречаются «<», «&» и прочее — с разметкой
        Telegram ответил бы 400 «can't parse entities».
        """
        if chat_id == self.WEB_USER:
            # Веб-пользователь: ответ отдаём через web_outbox, а не в Telegram.
            self.web_outbox.append({"text": str(text)})
            return
        try:
            self.telegram.send_html(text, to=chat_id, parse_mode=None)
        except Exception as error:
            self.failed += 1
            self.log_error(f"не смог отправить ответ {chat_id}: {error}", error)

    # ---------- веб-интерфейс (core/webui.py) ----------

    def web_state(self) -> dict:
        """Состояние для страницы: действия, репозитории, черновик, события."""
        draft = self.drafts.get(self.WEB_USER)
        return {
            "actions_enabled": self.state.actions_enabled(),
            "repos": list(self.repos),
            "sender": self.settings.telegram_allowed_users[0]
            if self.settings.telegram_allowed_users else None,
            "draft_files": sorted(draft.files) if draft and not draft.empty else [],
            "pending": sorted(self.state.pending.keys()),
            "received": self.received,
            "sent": self.sent,
            "failed": self.failed,
            "telegram_enabled": self.telegram_enabled,
            "events": self.web_events[-20:],
        }

    def web_drain(self) -> str:
        """Забирает накопленные ответы web_outbox и склеивает в один текст."""
        parts = [item.get("text", "") for item in self.web_outbox]
        self.web_outbox.clear()
        return "\n".join(p for p in parts if p).strip()

    def web_last_plan(self) -> dict | None:
        """План из последнего вывода веба — если публикация его создала."""
        for item in reversed(self.web_outbox):
            plan = item.get("plan")
            if plan:
                return plan
        # План мог появиться в state, но не попасть в outbox (ошибка отправки).
        if self.state.pending:
            plan_id = sorted(self.state.pending.keys())[-1]
            entry = self.state.pending.get(plan_id) or {}
            return {"plan_id": plan_id, "title": entry.get("title", "")}
        return None

    def web_message(self, text: str) -> dict:
        """Сообщение из веб-чата: команда или свободный текст.

        Обрабатывается тем же путём, что и Telegram (handle_command), но
        ответ уходит в web_outbox. Возвращает reply и, если опубликован
        план подтверждения, его данные для кнопок.
        """
        try:
            self.handle_command(self.WEB_USER, text)
        except Exception as error:
            self.failed += 1
            self.log_error(f"веб-сообщение не обработано: {error}", error)
            return {"reply": f"Ошибка: {error}", "error": str(error)}
        plan = self.web_last_plan()
        reply = self.web_drain()
        return {"reply": reply, "plan": plan}

    def web_ask(self, text: str) -> str:
        """Вопрос модели по репозиториям без команд (то же, что свободный текст)."""
        self.handle_command(self.WEB_USER, text)
        return self.web_drain()

    def web_command(self, text: str) -> dict:
        """Слэш-команда из веба (/status, /stop, /start, /fix ...)."""
        self.handle_command(self.WEB_USER, text)
        plan = self.web_last_plan()
        reply = self.web_drain()
        return {"reply": reply, "plan": plan}

    def web_confirm(self, plan_id: str, ok: bool) -> dict:
        """Нажатие «Да/Нет» в вебе для плана подтверждения."""
        self.handle_callback(self.WEB_USER, f"{'ok' if ok else 'no'}:{plan_id}")
        return {"reply": self.web_drain()}

    def web_history(self) -> list[dict]:
        """История разговора веб-пользователя (для восстановления страницы)."""
        return self.state.get_session(self.WEB_USER)

    def web_events_since(self, since: int) -> dict:
        """Новые события после seq=since — для живого обновления ленты."""
        fresh = [ev for ev in self.web_events if int(ev.get("seq") or 0) > since]
        return {"events": fresh, "seq": self.event_seq}

    def set_guest(self, guest: bool) -> None:
        """Роль текущего запроса: гость только читает и спрашивает.

        Хранится в thread-local: каждый HTTP-запрос обрабатывается своим
        потоком, и роль одного запроса не должна видна другому.
        """
        self._local.guest = bool(guest)

    @property
    def guest(self) -> bool:
        return bool(getattr(self._local, "guest", False))

    # ---------- инструменты файловой системы для модели ----------

    def run_fs_tool(self, sender: int, name: str, args: dict) -> str:
        """Выполняет инструмент модели: ls/cd/cat/pwd и write_file/edit_file.

        Чтение идёт в GitHub, запись — в черновик пользователя (в памяти), а
        не в репозиторий сразу. Публикация черновика в ветку и PR — отдельный
        шаг по команде /fix; мердж в main требует подтверждения (Р-13, Р-16).

        Возвращает строку — её увидит модель. Ошибка не вылетает наружу, а
        становится текстом «ошибка: ...»: модель должна прочитать причину и
        попробовать иначе, а не оборвать разговор.
        """
        cwd = self.cwd.get(sender, "/0/repo")
        draft = self.drafts.setdefault(sender, Draft())
        try:
            if name == "ls":
                return self.repofs.ls(str(args.get("path") or ""), cwd)
            if name == "pwd":
                return cwd
            if name == "cd":
                new_cwd = self.repofs.cd(str(args.get("path") or ""), cwd)
                self.cwd[sender] = new_cwd
                return f"текущий каталог: {new_cwd}"
            if name == "cat":
                return self.repofs.cat(
                    str(args.get("path") or ""),
                    cwd,
                    offset=int(args.get("offset") or 1),
                    limit=int(args.get("limit") or 200),
                )
            if name == "write_file":
                return write_file(
                    self.repofs, draft,
                    str(args.get("path") or ""),
                    str(args.get("content") or ""),
                    cwd,
                )
            if name == "edit_file":
                return edit_file(
                    self.repofs, draft,
                    str(args.get("path") or ""),
                    str(args.get("old_text") or ""),
                    str(args.get("new_text") or ""),
                    cwd,
                    bool(args.get("replace_all")),
                )
            if name == "show_draft":
                return show_draft(draft)
            if name == "discard_draft":
                return discard_draft(draft)
            return (
                f"неизвестный инструмент {name!r}. "
                "Доступны: ls, cd, cat, pwd, write_file, edit_file, show_draft, discard_draft"
            )
        except Exception as error:
            return f"ошибка: {error}"

    def status_text(self) -> str:
        """Короткий отчёт для /status: живое ли, что опрашивается."""
        enabled = self.state.actions_enabled()
        lines = [
            f"Действия: {'включены' if enabled else 'ОСТАНОВЛЕНЫ (/stop)'}",
            f"Репозиториев: {len(self.repos)}",
            f"Получателей: {len(self.settings.telegram_allowed_users)}",
            f"Принято сообщений: {self.received}",
            f"Отправлено уведомлений: {self.sent}",
            f"Ошибок: {self.failed}",
        ]
        return "\n".join(lines)

    @staticmethod
    def help_text() -> str:
        return (
            "/status — что происходит сейчас\n"
            "/stop — остановить действия ИИ (уведомления продолжат идти)\n"
            "/start — включить действия обратно\n"
            "/fix <задача> — ИИ правит файлы, открывает PR и просит подтверждение\n"
            "/fix @owner/repo <задача> — то же для указанного репозитория\n"
            "/repo <owner/repo> — выбрать репозиторий для /fix\n"
            "/repos — список репозиториев в опросе\n"
            "/issues [owner/repo] — открытые issues\n"
            "/prs [owner/repo] — открытые pull request'ы\n"
            "/draft — что лежит в черновике\n"
            "/cancel — очистить черновик\n"
            "/new <имя> — создать репозиторий\n"
            "/newmod <имя> — создать репозиторий с каркасом модуля\n"
            "/reset — очистить контекст разговора\n"
            "Свободный текст — просто ответ модели."
        )

    def describe(self) -> None:
        """Один раз печатает, с чем модуль запустился. Секреты — замаскированы."""
        self.log("настройки модуля:")
        for name, value in self.settings.masked():
            self.log(f"  {name}: {value}")
        self.log(f"  история отправок: {self.state.size} записей")

    # ---------- проверки на старте ----------

    def preflight(self) -> None:
        """Проверяет все три сервиса до начала цикла.

        Падать здесь дешевле: панель покажет причину сразу, а не после минуты
        тишины в чате, когда выяснится, что токен неверный.
        """
        # Автообнаружение до проверки доступа: иначе модуль, настроенный на
        # пару репозиториев, так и не узнал бы про остальные доступные.
        self.maybe_discover()

        login = self.github.verify(tuple(self.repos))
        self.log(
            f"GitHub: токен принят, владелец {login or '—'}, "
            f"репозиториев {len(self.repos)}: {', '.join(self.repos)}"
        )

        # Telegram не обязателен: без токена телеграм-канал выключен, модуль
        # работает через веб-интерфейс. Недоступность Telegram при заданном
        # токене тоже не должна валить запуск: веб-чат важнее.
        if not self.telegram_enabled:
            self.log("Telegram: токен не задан, канал выключен; работает веб-интерфейс")
        else:
            try:
                username = self.telegram.verify()
                self.log(
                    f"Telegram: бот @{username}, "
                    f"получателей {len(self.settings.telegram_allowed_users)}"
                )
                # Снимаем привязанный вебхук: пока он есть, getUpdates
                # возвращает 409 Conflict. drop_pending_updates не передаём.
                try:
                    self.telegram.delete_webhook()
                except Exception as error:
                    self.log_error(f"не смог снять вебхук: {error}", error)
            except Exception as error:
                self.telegram_enabled = False
                self.log_error(f"Telegram недоступен ({error}) — работаю без него, веб-чат доступен", error)

        # Дешёвая проверка модели: если она падает, модуль всё равно работает,
        # но об этом стоит сказать в логе сразу, а не на первом issue.
        try:
            probe = self.ai.complete(
                [
                    {"role": "system", "content": "Отвечай одним словом."},
                    {"role": "user", "content": "скажи: готов"},
                ]
            )
            self.log(f"провайдер {self.settings.ai_provider}/{self.settings.ai_model}: отвечает ({probe[:40]})")
        except AIError as error:
            if self.settings.ai_fail_open:
                self.log_error(f"провайдер недоступен, работаю без сводок: {error}", error)
            else:
                raise

    # ---------- работа ----------

    def tick(self, index: int) -> None:
        """Одна итерация: принять сообщения, забрать события, отправить новые."""
        self.polls += 1

        # Приём сообщений идёт ПЕРВЫМ и независимо от GitHub: даже если
        # GitHub недоступен, человек должен получать ответ на команды.
        # Long polling занимает часть тика (до 25 с) — это нормально, оно
        # само и есть пауза между опросами.
        if self.telegram_enabled:
            try:
                self.poll_updates()
            except Exception as error:
                # Ошибка Telegram не должна убивать процесс и не должна лишать
                # владельца уведомлений по GitHub. Пишем и продолжаем.
                self.failed += 1
                self.log_error(f"Telegram недоступен при приёме сообщений: {error}", error)

        # Новые репозитории подхватываются сами: владелец создал репозиторий
        # через GitHub — модуль увидит его без перезапуска панели.
        self.maybe_discover()

        events: list[Issue] = []
        for repo in list(self.repos):
            try:
                found = self.github.fetch_events(
                    repo, self.settings.github_events, self.settings.github_fetch_limit
                )
            except Exception as error:
                # Ошибка GitHub не должна убивать процесс: панель перезапускает
                # модуль, а на 5xx перезапуск ничего не исправит. Ждём следующий
                # тик. Один упавший репозиторий не должен лишать остальные
                # опроса — поэтому ошибка ловится внутри цикла по репозиториям.
                self.failed += 1
                self.log_error(f"GitHub недоступен для {repo}, пропускаю его в этом тике: {error}", error)
                continue
            events.extend(found)

        if self.settings.log_level == "debug":
            self.log(
                f"debug: тик {index}, репозиториев {len(self.repos)}, событий: {len(events)}"
            )

        fresh: list[Issue] = []
        for event in events:
            if self.state.seen(event.fingerprint):
                self.skipped += 1
                continue
            # Отпечаток у обновлённого issue другой (в нём updated_at), поэтому
            # одна и та же заявка с новой правкой выглядела бы новым событием.
            # Окно тишины по ключу события гасит такие повторы.
            if self.state.recently_sent(event.key):
                self.skipped += 1
                if self.settings.log_level == "debug":
                    self.log(f"debug: {event.heading} в окне тишины, не отправляю")
                continue
            fresh.append(event)

        # Первый опрос при пустой истории: запоминаем всё, что уже есть, но
        # ничего не отправляем. Иначе модуль, только что добавленный в чат,
        # вывалит туда тридцать старых issue. GITHUB_SEND_HISTORY=true
        # отключает это поведение.
        if not self.baselined and self.state.size == 0 and not self.settings.github_send_history:
            self.baselined = True
            for event in fresh:
                self.state.mark(event.fingerprint)
            self.state.save()
            self.log(
                f"первый запуск: {len(fresh)} событий приняты за историю и не отправлены "
                "(GITHUB_SEND_HISTORY=true, чтобы отправлять и их)"
            )
            return
        self.baselined = True

        # Сортировка ОДНА, здесь, после сбора по всем репозиториям и до отправки.
        #
        # GitHub сортирует события ВНУТРИ репозитория (новые сверху), но МЕЖДУ
        # репозиториями не сортирует ничего: склейка `events.extend(found)` идёт
        # в порядке настройки GITHUB_REPOS.
        #
        # Раньше здесь стоял `fresh.reverse()`. Он переворачивает склейку
        # целиком и НЕ сортирует, поэтому один и тот же поток событий читался
        # в чате по возрастанию времени или наоборот — в зависимости от того,
        # в каком порядке репозитории перечислены в настройках.
        #
        # Почему updated_at, а не created_at: владельцу важен момент, когда
        # событие стало актуальным. У issue с новым комментарием created_at
        # остаётся старым (заявка создана неделю назад), а updated_at — это
        # время того изменения, о котором и уведомление. Для release
        # updated_at заполняется published_at, для commit — датой коммита.
        #
        # Формат из GitHub — ISO-8601 вида "2026-12-05T09:00:00Z": такие строки
        # сравниваются лексикографически, преобразовывать не нужно.
        #
        # Событие без времени уходит в КОНЕЦ: неизвестное время не должно
        # опережать известное старое. `sorted` устойчив, поэтому при равных
        # временах сохраняется исходный порядок — результат детерминирован.
        fresh.sort(key=lambda item: (item.updated_at == "", item.updated_at))

        if not fresh:
            if self.polls == 1 or index % 10 == 0:
                self.log(f"новых событий нет (проверено {len(events)})")
            self.state.save()
            return

        self.log(f"новых событий: {len(fresh)}")

        for position, event in enumerate(fresh):
            if position >= MAX_PER_TICK:
                # Остаток не помечаем: он уйдёт следующим тиком, история не теряется.
                self.log(f"остальные {len(fresh) - position} событий — следующим тиком")
                break
            self.handle(event)

        self.state.save()

    def handle(self, event: Issue) -> None:
        """Обрабатывает одно событие: сводка, отправка, отметка."""
        # Событие-комментарий без текста бесполезно: значит, комментарий
        # удалили между запросами — тихо пропускаем.
        if event.kind == "issue_comment" and not event.last_comment:
            self.state.mark(event.fingerprint)
            return

        if event.kind in ("issue", "pull_request") and event.comments and not event.last_comment:
            try:
                author, text = self.github.fetch_last_comment(event.repo, event)
                event.last_comment_author = author
                event.last_comment = text
            except Exception as error:
                # Комментарий — украшение сообщения, не повод не отправить его.
                self.log_error(f"комментарий не получен для {event.heading}: {error}", error)

        summary, advice = "", ""
        try:
            answer = self.ai.summarize(event)
            summary, advice = parse_summary(answer)
        except AIError as error:
            self.ai_failures += 1
            self.log_error(f"сводка не получена для {event.heading}: {error}", error)
            if not self.settings.ai_fail_open:
                # fail-closed: событие не отправляем и не помечаем — попробуем
                # ещё раз следующим тиком, когда провайдер оживёт.
                return
            message = build_error_notice(event, str(error))
        else:
            message = build_message(event, summary, advice)

        if not self.telegram_enabled:
            # Telegram выключен: событие показываем в веб-чате, чтобы
            # уведомления не пропадали. История — последние 50.
            self.event_seq += 1
            self.web_events.append(
                {"seq": self.event_seq, "time": time.strftime("%H:%M:%S"), "text": message}
            )
            self.web_events[:] = self.web_events[-50:]
            self.state.mark(event.fingerprint, event.key)
            self.sent += 1
            self.log(f"в веб: {event.heading} — {event.short_title[:60]}")
            return
        try:
            parts = self.telegram.send_html(message)
        except TelegramError as error:
            self.failed += 1
            # Не помечаем: событие останется новым и уйдёт в следующий раз.
            self.log_error(f"отправка не удалась для {event.heading}: {error}", error)
            return

        self.state.mark(event.fingerprint, event.key)
        self.sent += 1
        self.log(f"отправлено: {event.heading} — {event.short_title[:60]} (частей: {parts})")

    # ---------- новые репозитории (Р-9) ----------

    def discover_repos(self) -> list[str]:
        """Добавляет к опросу все репозитории токена, когда списка нет.

        Автообнаружение (Р-9) — это РЕЖИМ НА СЛУЧАЙ ПУСТОГО СПИСКА, а не
        дополнение к нему. Владелец выбрал: «список главный, всё — только если
        списка нет». Поэтому при непустом GITHUB_REPOS метод ничего не делает:
        явный список — это ограничение того, за чем модуль следит, и разбавлять
        его чужими репозиториями нельзя.

        Уже известные репозитории не дублируются.
        """
        if self.settings.github_repos:
            # Страховка от прямого вызова: правило должно держаться не только
            # в maybe_discover(), иначе любой будущий код обойдёт его молча.
            return []

        try:
            found = self.github.list_repos()
        except Exception as error:
            self.log_error(f"автообнаружение репозиториев не удалось: {error}", error)
            return []

        added = [repo for repo in found if repo not in self.repos]
        for repo in added:
            self.repos.append(repo)
        if added:
            self.log(f"автообнаружение: добавлено {len(added)} репозиториев ({', '.join(added)})")
        return added

    def discovery_mode(self) -> bool:
        """Работает ли модуль в режиме «все доступные репозитории».

        Режим возможен только при ПУСТОМ списке и разрешённом обнаружении.
        При заполненном GITHUB_REPOS значение GITHUB_DISCOVER ни на что не
        влияет: список решающий.
        """
        return not self.settings.github_repos and self.settings.github_discover

    def maybe_discover(self) -> None:
        """Повторяет автообнаружение не чаще, чем раз в DISCOVERY_INTERVAL.

        Вызывается на старте и в цикле, но при заполненном списке репозиториев
        не делает НИЧЕГО — даже запроса в сеть. Иначе модуль, настроенный на
        два репозитория, начал бы опрашивать всё, что видит токен.
        """
        if not self.discovery_mode():
            return
        now = time.time()
        if self.last_discovery and now - self.last_discovery < DISCOVERY_INTERVAL_SECONDS:
            return
        self.last_discovery = now
        self.discover_repos()

    def create_repo(self, name: str, private: bool = True, description: str = "") -> str:
        """Создаёт репозиторий и сразу ставит его в очередь опроса.

        Возвращает owner/name созданного репозитория. Здесь же он попадает в
        список опроса — по Р-9 созданный репозиторий не требует перезапуска.
        """
        created = self.github.create_repo(name, private=private, description=description)
        if created not in self.repos:
            self.repos.append(created)
        self.log(f"создан репозиторий {created}, добавлен в опрос")
        return created

    # ---------- итоги ----------

    @property
    def stats(self) -> dict:
        """Состояние для финального лога и возможной отдачи наружу."""
        return {
            "polls": self.polls,
            "sent": self.sent,
            "skipped": self.skipped,
            "failed": self.failed,
            "ai_failures": self.ai_failures,
            "state_entries": self.state.size,
        }

    def summary_line(self) -> str:
        s = self.stats
        return (
            f"опросов: {s['polls']}, отправлено: {s['sent']}, "
            f"пропущено как отправленные: {s['skipped']}, "
            f"ошибок: {s['failed']}, без сводки: {s['ai_failures']}"
        )
