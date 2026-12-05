"""Клиент GitHub REST API на стандартной библиотеке.

Модуль опрашивает репозиторий, а не принимает вебхуки: модулю под раннером
запрещено открывать порт (это делает панель), а входящий вебхук требует
публичного адреса и проверки подписи.

Что делаем:
  * issues и pull_request — один и тот же эндпоинт /issues, различаются полем
    pull_request в ответе;
  * release — /releases;
  * push — /commits (сжато, до 5 последних сообщений);
  * issue_comment — последний комментарий к новом issue, его тянем отдельно.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .http import HttpError, request_json

# GitHub отдаёт тело issue без ограничений: в разборе оно может быть на
# десятки тысяч символов, а в модель столько не нужно.
MAX_BODY_CHARS = 6000

# Сколько последних сообщений коммита брать для события push.
MAX_COMMITS_SHOWN = 5


class GitHubError(RuntimeError):
    """GitHub вернул ошибку, которую не исправить повтором."""


class ForbiddenGitHubCall(GitHubError):
    """Запрос отклонён кодом до отправки: так решено владельцем."""


# ------------------------------------------------------------------
# Запрет административных вызовов (Р-4, Р-10)
# ------------------------------------------------------------------
#
# Важный факт, ради которого написан этот код. В GitHub создание репозитория
# (POST /user/repos) и изменение настроек репозитория (PATCH /repos/{owner}/{repo})
# требуют ОДНОГО И ТОГО ЖЕ права — Administration: write. Разделить их на
# уровне токена невозможно: тот, кто может создать репозиторий, технически
# может поменять доступ, вебхуки и секреты любого своего репозитория.
#
# Значит запрет Р-4 держится только кодом. Он должен быть один шов, через
# который уходят все запросы, и проверка пары «метод + путь» в нём. Отказ
# происходит ДО сети — запрещённый запрос не покидает процесс.
#
# ПОЧЕМУ БЕЛЫЙ СПИСОК, А НЕ ЧЁРНЫЙ. Чёрный список по префиксам всегда
# отстаёт от API: GitHub добавляет подпуть — и он автоматически разрешён,
# потому что о нём никто не вспомнил. Так и получилось в первой версии:
# `POST /repos/{o}/{r}/transfer` (перенос репозитория ДРУГОМУ владельцу),
# `PUT /topics`, `POST /pages`, `DELETE /tags` проходили насквозь, а
# `PATCH /repos/{o}/{r}/` проходил из-за `$` в регэкспе при том, что GitHub
# нормализует трейлинг-слеш и такой запрос принимает.
#
# Поэтому здесь наоборот: перечислено только то, что модулю действительно
# нужно, а ВСЁ остальное отклоняется по умолчанию. Новый подпуть API
# запрещён сам собой — без того чтобы кто-то вспомнил внести его в список.

# Нормализация пути: убираем query, схлопываем повторы слешей и трейлинг-слеш.
# Без этого `PATCH /repos/o/r/` не совпадал с шаблоном для `PATCH /repos/o/r`,
# хотя для GitHub это один и тот же вызов.

# Разрешённые вызовы: (метод, шаблон пути). Метод перечисляется явно у каждого
# шаблона — «*» здесь был бы дырой: он разрешил бы DELETE там, где задуман GET.
ALLOWED_CALLS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (verb, re.compile(pattern))
    for verb, pattern in (
        # ---------- проверка токена и репозиториев ----------
        ("GET", r"^/user$"),
        # Автообнаружение (Р-9) и создание репозитория (Р-10, единственный
        # административный вызов, который владелец разрешил).
        ("GET", r"^/user/repos$"),
        ("POST", r"^/user/repos$"),
        # Проверка доступа к конкретному репозиторию (verify).
        ("GET", r"^/repos/[^/]+/[^/]+$"),

        # ---------- чтение: issues и комментарии ----------
        ("GET", r"^/repos/[^/]+/[^/]+/issues$"),
        ("GET", r"^/repos/[^/]+/[^/]+/issues/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/issues/[^/]+/comments$"),
        ("GET", r"^/repos/[^/]+/[^/]+/issues/comments/[^/]+$"),
        # Комментирование issues и PR — разрешено Р-3.
        ("POST", r"^/repos/[^/]+/[^/]+/issues/[^/]+/comments$"),

        # ---------- чтение и запись: pull requests ----------
        ("GET", r"^/repos/[^/]+/[^/]+/pulls$"),
        ("GET", r"^/repos/[^/]+/[^/]+/pulls/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/pulls/[^/]+/files$"),
        ("GET", r"^/repos/[^/]+/[^/]+/pulls/[^/]+/merge$"),
        # Создание PR и обновление своих PR — разрешено Р-3.
        ("POST", r"^/repos/[^/]+/[^/]+/pulls$"),
        ("PATCH", r"^/repos/[^/]+/[^/]+/pulls/[^/]+$"),
        # Мердж — разрешён Р-3, но только после зелёного CI (Р-5).
        ("PUT", r"^/repos/[^/]+/[^/]+/pulls/[^/]+/merge$"),

        # ---------- чтение: коммиты, ветки, релизы, метки ----------
        ("GET", r"^/repos/[^/]+/[^/]+/commits$"),
        ("GET", r"^/repos/[^/]+/[^/]+/commits/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/branches$"),
        ("GET", r"^/repos/[^/]+/[^/]+/branches/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/tags$"),
        ("GET", r"^/repos/[^/]+/[^/]+/labels$"),
        ("GET", r"^/repos/[^/]+/[^/]+/releases$"),
        ("GET", r"^/repos/[^/]+/[^/]+/releases/[^/]+$"),
        # Создание релиза нужно: ИИ публикует версию. Это не настройка
        # репозитория, поэтому POST разрешён. DELETE/PATCH релиза — нет:
        # удаление релиза ломает ссылки на версии, и владелец его не разрешал.
        ("POST", r"^/repos/[^/]+/[^/]+/releases$"),

        # ---------- результат CI (Р-5): мердж только после зелёных проверок ----------
        ("GET", r"^/repos/[^/]+/[^/]+/commits/[^/]+/check-runs$"),
        ("GET", r"^/repos/[^/]+/[^/]+/commits/[^/]+/status$"),
        ("GET", r"^/repos/[^/]+/[^/]+/check-runs/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/check-suites/[^/]+$"),

        # ---------- чтение и запись: содержимое репозитория ----------
        ("GET", r"^/repos/[^/]+/[^/]+/contents(/.*)?$"),
        # Запись файла (коммит от имени ИИ) — разрешено Р-2/Р-3.
        ("PUT", r"^/repos/[^/]+/[^/]+/contents/.*$"),

        # ---------- чтение и запись: низкоуровневый git ----------
        ("GET", r"^/repos/[^/]+/[^/]+/git/refs.*$"),
        ("GET", r"^/repos/[^/]+/[^/]+/git/commits/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/git/trees/[^/]+$"),
        ("GET", r"^/repos/[^/]+/[^/]+/git/blobs/[^/]+$"),
        # Создание ветки и коммита — разрешено Р-3.
        ("POST", r"^/repos/[^/]+/[^/]+/git/refs$"),
        ("POST", r"^/repos/[^/]+/[^/]+/git/commits$"),
        ("POST", r"^/repos/[^/]+/[^/]+/git/trees$"),
        ("POST", r"^/repos/[^/]+/[^/]+/git/blobs$"),
        # Обновление ветки (force-push) и её удаление: Р-4 прямо оговаривает,
        # что удаление веток и force-push владелец НЕ запретил — это остаётся
        # на усмотрение ИИ. Имя ссылки содержит слеши (heads/ai/feature),
        # поэтому `.+`, а не `[^/]+`.
        ("PATCH", r"^/repos/[^/]+/[^/]+/git/refs/.+$"),
        ("DELETE", r"^/repos/[^/]+/[^/]+/git/refs/.+$"),
    )
)

# Явные причины для самых опасных вызовов. Проверяются ДО белого списка,
# чтобы отказ называл настоящую причину, а не общее «нет в белом списке».
IRREVERSIBLE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    # Перенос репозитория другому владельцу: необратимая смена владения.
    # Это хуже «изменения настроек» (Р-4): репозиторий целиком выходит
    # из-под вашего контроля, а прежний владелец теряет доступ.
    ("POST", re.compile(r"^/repos/[^/]+/[^/]+/transfer$"),
     "перенос репозитория другому владельцу — необратимая смена владения"),
    # Импорт создаёт содержимое помимо нашего контроля и запускает
    # асинхронный процесс, который нельзя отменить из чата.
    ("PUT", re.compile(r"^/repos/[^/]+/[^/]+/import$"), "импорт в репозиторий"),
    ("DELETE", re.compile(r"^/repos/[^/]+/[^/]+/import$"), "отмена и удаление импорта"),
    # Форк создаёт репозиторий под другим владельцем — вне модели Р-9.
    ("POST", re.compile(r"^/repos/[^/]+/[^/]+/forks$"), "создание форка"),
    # Слияние upstream в форк меняет ветки в обход обычного мерджа PR.
    ("POST", re.compile(r"^/repos/[^/]+/[^/]+/merge-upstream$"),
     "слияние upstream в форк в обход мерджа PR"),
    # Топики — метаданные репозитория, то есть настройки.
    ("PUT", re.compile(r"^/repos/[^/]+/[^/]+/topics$"), "изменение тем репозитория"),
    # Pages публикует сайт наружу — видимая снаружи смена состояния.
    ("POST", re.compile(r"^/repos/[^/]+/[^/]+/pages$"), "включение GitHub Pages"),
    ("PUT", re.compile(r"^/repos/[^/]+/[^/]+/pages$"), "изменение GitHub Pages"),
    ("DELETE", re.compile(r"^/repos/[^/]+/[^/]+/pages$"), "выключение GitHub Pages"),
    # Теги — часть релизов: на них ссылаются в release notes и в issue.
    # Удаление ветки Р-4 не запрещает, но тег удаляется вместе с публичной
    # ссылкой на версию, поэтому здесь запрет.
    ("DELETE", re.compile(r"^/repos/[^/]+/[^/]+/tags/.+$"), "удаление тега версии"),
    # Удаление самого репозитория.
    ("DELETE", re.compile(r"^/repos/[^/]+/[^/]+$"), "удаление репозитория"),
    # Изменение настроек репозитория.
    ("PATCH", re.compile(r"^/repos/[^/]+/[^/]+$"), "изменение настроек репозитория"),
    # Секреты, переменные, вебхуки, коллабораторы, Actions — настройки.
    ("*", re.compile(r"^/repos/[^/]+/[^/]+/(actions|hooks|collaborators|invitations)"),
     "настройки доступа и автоматизации репозитория"),
    ("*", re.compile(r"^/repos/[^/]+/[^/]+/branches/[^/]+/protection"), "защита ветки"),
    ("*", re.compile(r"^/user/(keys|gpg_keys|emails)"), "настройки пользователя"),
    ("*", re.compile(r"^/orgs/"), "настройки организации"),
    ("*", re.compile(r"^/(installations|app/)"), "настройки GitHub App"),
)


def _normalize_path(path: str) -> str:
    """Приводит путь к каноническому виду перед проверкой.

    Query и фрагмент отбрасываются, повторы слешей и трейлинг-слеш убираются:
    GitHub принимает `/repos/o/r/` как `/repos/o/r`, поэтому проверять надо
    нормализованный вид, иначе обход через лишний слеш проходит насквозь.

    Сегменты `.` и `..` отклоняются: GitHub нормализует их сам, и такой путь
    мог бы увести проверку на другой ресурс.
    """
    raw = (path or "").split("?", 1)[0].split("#", 1)[0]
    segments: list[str] = []
    for segment in raw.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise ForbiddenGitHubCall(
                "путь с сегментом '..' отклонён: GitHub нормализует его сам, "
                "и проверка путей разошлась бы с тем, что выполнит сервер"
            )
        segments.append(segment)
    return "/" + "/".join(segments) if segments else "/"


def check_allowed(method: str, path: str) -> None:
    """Проверяет пару «метод + путь» и падает, если вызов не разрешён.

    Вызывается из единственного шва GitHubClient._request, поэтому новый
    метод клиента не может обойти её по забывчивости.

    Логика — белый список: разрешено только перечисленное в ALLOWED_CALLS,
    всё остальное отклоняется. Поэтому новый подпуть GitHub API запрещён
    по умолчанию, а не «пока о нём не вспомнили».

    Raises:
        ForbiddenGitHubCall: если вызов запрещён решением Р-4/Р-10.
    """
    verb = (method or "").upper()
    target = _normalize_path(path or "")

    # Сначала — самые опасные вызовы: у них своя, точная причина отказа.
    for pattern_method, pattern, reason in IRREVERSIBLE_PATTERNS:
        if pattern_method != "*" and pattern_method != verb:
            continue
        if pattern.search(target):
            raise ForbiddenGitHubCall(
                f"{verb} {target} запрещён: {reason}. "
                "Р-4 запрещает менять настройки репозитория и удалять его; "
                "перенос владения хуже — репозиторий выходит из-под контроля"
            )

    # Затем — белый список. Не найдено ни одного совпадения — отказ.
    for allowed_method, pattern in ALLOWED_CALLS:
        if allowed_method == verb and pattern.search(target):
            return

    raise ForbiddenGitHubCall(
        f"{verb} {target} запрещён: вызова нет в белом списке. "
        "Модулю разрешено читать issues/PR/коммиты/релизы/статус CI, "
        "писать ветки, коммиты, PR, комментарии и мердж, создавать релиз "
        "и репозиторий. Всё остальное отклоняется до сети (Р-4, Р-10); "
        "если вызов действительно нужен — его вносят в ALLOWED_CALLS явно"
    )


@dataclass
class CiVerdict:
    """Сводный вердикт проверок CI по одному коммиту.

    Читаются ОБА источника GitHub: check-runs (Actions и современные
    интеграции) и commit statuses (старый механизм, им пользуются
    репозитории без Actions). Опрос только одного даёт ложное «проверок
    нет» — это прямо описано в .docs/harness/architecture.md, раздел 2.8.

    state — строго одно из:
      * "none"    — проверок нет вообще. Это НЕ зелёный: отсутствие
                    проверок не равно «проверки прошли» (Р-5);
      * "pending" — что-то ещё выполняется;
      * "red"     — хотя бы одна проверка провалена;
      * "green"   — проверки есть, все завершены и успешны.
    """

    state: str
    total: int = 0
    failed: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def is_green(self) -> bool:
        return self.state == "green"


# conclusion у check-run, означающий успех. neutral и skipped считаются
# успехом: GitHub рассматривает их как «проверка не возражает».
CI_SUCCESS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})

# conclusion у check-run, означающий провал.
CI_FAILURE_CONCLUSIONS = frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}
)

# state у комбинированного commit status.
CI_STATUS_SUCCESS = frozenset({"success"})
CI_STATUS_FAILURE = frozenset({"failure", "error"})
CI_STATUS_PENDING = frozenset({"pending"})


@dataclass
class Issue:
    """Нормализованное событие GitHub — то, с чем дальше работает модуль.

    Один и тот же тип описывает issue, pull request, release и commit:
    форматтер и промпт не должны знать про различия в полях API.
    """

    kind: str                 # issue | pull_request | release | commit
    repo: str
    number: int | None
    title: str
    url: str
    author: str
    body: str = ""
    state: str = "open"
    labels: list[str] = field(default_factory=list)
    comments: int = 0
    is_draft: bool = False
    updated_at: str = ""
    created_at: str = ""
    last_comment: str = ""
    last_comment_author: str = ""

    @property
    def key(self) -> str:
        """Устойчивый идентификатор для хранения «уже отправлено»."""
        anchor = self.number if self.number is not None else self.url
        return f"{self.kind}:{self.repo}:{anchor}"

    @property
    def fingerprint(self) -> str:
        """Меняется при любом обновлении объекта — по нему ловим повтор."""
        return f"{self.key}@{self.updated_at}"

    @property
    def heading(self) -> str:
        if self.kind == "release":
            return f"release {self.title}"
        if self.kind == "commit":
            return "push"
        prefix = "PR" if self.kind == "pull_request" else "issue"
        return f"{prefix} #{self.number}"

    @property
    def short_title(self) -> str:
        title = " ".join(self.title.split())
        return title if len(title) <= 120 else title[:117].rstrip() + "…"


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHubClient:
    """Тонкая обёртка над нужными эндпоинтами GitHub.

    Репозиторий больше не хранится в клиенте: модуль обслуживает несколько
    репозиториев, и каждый метод получает нужный явно. Один клиент — один
    токен и один адрес API, репозиториев — сколько угодно.
    """

    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        self.token = token
        self.api_url = api_url.rstrip("/")

    # ---------- транспорт ----------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 payload: object | None = None):
        """Единственный шов, через который уходят все запросы к GitHub.

        Перед отправкой проверяется пара «метод + путь». Сделано именно здесь,
        а не в вызывающих методах: новый метод не сможет обойти проверку,
        забыв её вызвать.
        """
        check_allowed(method, path)
        return request_json(
            method,
            f"{self.api_url}{path}",
            headers=self._headers(),
            params=params,
            payload=payload,
        )

    def _get(self, path: str, params: dict | None = None):
        return self._request("GET", path, params=params)

    # ---------- проверки ----------

    def verify(self, repos: tuple[str, ...] = ()) -> str:
        """Проверяет токен и доступ к репозиториям. Возвращает логин владельца.

        Отдельный вызов нужен, чтобы падать на старте с понятным текстом, а не
        на первой же отправке в Telegram после пустого опроса.

        Проверяются ВСЕ репозитории из списка: лучше узнать про недоступный
        репозиторий на старте, чем тихо получать по нему одни 404.
        """
        try:
            user = self._get("/user")
        except HttpError as error:
            if error.status in (401, 403):
                raise GitHubError(
                    f"GitHub не принял GITHUB_TOKEN (HTTP {error.status}): "
                    "проверь срок действия и права репозитория"
                ) from error
            raise

        for repo in repos:
            try:
                data = self._get(f"/repos/{repo}")
            except HttpError as error:
                if error.status == 404:
                    raise GitHubError(
                        f"репозиторий {repo} не найден или недоступен этому токену"
                    ) from error
                raise
            full_name = str(data.get("full_name") or repo)
            if full_name.lower() != repo.lower():
                raise GitHubError(
                    f"репозиторий {repo} отвечает другим именем ({full_name}) — "
                    "проверь написание в GITHUB_REPOS"
                )

        return str(user.get("login") or "")

    # ---------- репозитории (Р-9) ----------

    # Доступ токена бывает трёх видов, и по умолчанию нужны ВСЕ три: иначе
    # модуль «видит» только свои репозитории и молча пропускает те, где он
    # участник или член организации. Именно из-за этого значения по умолчанию
    # модуль раньше не мог работать со всеми репозиториями, к которым есть доступ.
    ALL_AFFILIATIONS = "owner,collaborator,organization_member"

    def list_repos(
        self,
        affiliation: str = ALL_AFFILIATIONS,
        max_repos: int = 300,
        page_size: int = 100,
    ) -> list[str]:
        """Возвращает ВСЕ доступные токену репозитории в виде owner/name.

        Автообнаружение (Р-9): не нужно вручную перечислять всё, к чему есть
        доступ. GitHub отдаёт /user/repos страницами, поэтому список читается
        постранично: без этого после первых 100 репозиториев остальные
        оставались невидимыми, и «работает со всеми» было неправдой.

        Args:
            affiliation: owner, collaborator, organization_member или их
                комбинация через запятую. По умолчанию — все три.
            max_repos: предохранитель: сколько репозиториев максимум собрать.
            page_size: размер страницы, GitHub допускает до 100.
        """
        found: list[str] = []
        page = 1
        size = max(1, min(page_size, 100))

        while len(found) < max_repos:
            rows = self._get(
                "/user/repos",
                {
                    "affiliation": affiliation,
                    "per_page": size,
                    "page": page,
                    "sort": "updated",
                },
            )
            if not isinstance(rows, list) or not rows:
                break

            for row in rows:
                if not isinstance(row, dict):
                    continue
                # archived — репозиторий только для чтения: события в нём
                # больше не появляются, опрашивать его бессмысленно.
                if row.get("archived"):
                    continue
                name = row.get("full_name")
                if isinstance(name, str) and name and name not in found:
                    found.append(name)
                    if len(found) >= max_repos:
                        break

            # Короткая страница означает, что список кончился.
            if len(rows) < size:
                break
            page += 1

        return found

    def create_repo(self, name: str, private: bool = True, description: str = "") -> str:
        """Создаёт репозиторий и возвращает его owner/name.

        ЕДИНСТВЕННЫЙ разрешённый административный вызов (Р-10). Права
        Administration: write хватило бы и на смену настроек любого своего
        репозитория, поэтому остальные административные вызовы отклоняются
        в check_allowed ещё до сети.
        """
        if not name or not name.strip():
            raise GitHubError("create_repo: имя репозитория не может быть пустым")

        payload: dict[str, object] = {
            "name": name.strip(),
            "private": bool(private),
            # auto_init создаёт README: без него репозиторий пуст и в него
            # нельзя сразу открыть PR — нечего сравнивать с базовой ветвью.
            "auto_init": True,
        }
        if description:
            payload["description"] = description

        data = self._request("POST", "/user/repos", payload=payload)
        if not isinstance(data, dict):
            raise GitHubError(
                f"create_repo: неожиданный ответ GitHub ({type(data).__name__})"
            )
        full_name = data.get("full_name")
        if not isinstance(full_name, str) or not full_name:
            raise GitHubError(f"create_repo: GitHub не вернул full_name для {name!r}")
        return full_name

    # ---------- выборка ----------

    def fetch_events(self, repo: str, events: tuple[str, ...], limit: int = 30) -> list[Issue]:
        """Собирает события всех включённых типов за один опрос.

        Порядок в списке — от новых к старым: если за тик накопилось много
        событий, отправлять их лучше в обратном порядке, чтобы чат читался
        сверху вниз по времени.
        """
        items: list[Issue] = []

        if {"issues", "issue_comment", "pull_request"} & set(events):
            items.extend(self._fetch_issues(repo, limit))

        if "release" in events:
            items.extend(self._fetch_releases(repo, min(limit, 10)))

        if "push" in events:
            items.extend(self._fetch_commits(repo, min(limit, 10)))

        # Свежие сверху; событие без даты уйдёт в конец.
        items.sort(key=lambda item: item.updated_at or _iso_now(), reverse=True)
        return items

    def _fetch_issues(self, repo: str, limit: int) -> list[Issue]:
        rows = self._get(
            f"/repos/{repo}/issues",
            {
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": limit,
            },
        )
        if not isinstance(rows, list):
            return []
        return [self._issue_from_api(repo, row) for row in rows if isinstance(row, dict)]

    def _issue_from_api(self, repo: str, row: dict) -> Issue:
        """Приводит ответ /issues к Issue; поля необязательные — с умолчаниями."""
        pull = row.get("pull_request") or {}
        kind = "pull_request" if pull else "issue"

        labels = []
        for label in row.get("labels") or []:
            name = label.get("name") if isinstance(label, dict) else label
            if name:
                labels.append(str(name))

        author = ((row.get("user") or {}).get("login")) or "unknown"

        return Issue(
            kind=kind,
            repo=repo,
            number=row.get("number"),
            title=str(row.get("title") or "(без заголовка)"),
            url=str(row.get("html_url") or ""),
            author=str(author),
            body=_short(str(row.get("body") or ""), MAX_BODY_CHARS),
            state=str(row.get("state") or "open"),
            labels=labels[:8],
            comments=int(row.get("comments") or 0),
            is_draft=bool(row.get("draft")) or str(pull.get("draft") or "").lower() == "true",
            updated_at=str(row.get("updated_at") or row.get("created_at") or ""),
            created_at=str(row.get("created_at") or ""),
        )

    def fetch_last_comment(self, repo: str, issue: Issue) -> tuple[str, str]:
        """Последний комментарий issue/PR как (автор, текст).

        Вызывается только когда комментарии уже есть: лишний запрос на каждый
        issue без обсуждения не нужен. Длинные ветки не листаем — берём
        последнюю страницу по 100 записей.
        """
        rows = self._get(
            f"/repos/{repo}/issues/{issue.number}/comments",
            {"per_page": 100},
        )
        if not isinstance(rows, list) or not rows:
            return "", ""
        last = rows[-1]
        author = str(((last.get("user") or {}).get("login")) or "unknown")
        return author, _short(str(last.get("body") or ""), 1500)

    def _fetch_releases(self, repo: str, limit: int) -> list[Issue]:
        rows = self._get(f"/repos/{repo}/releases", {"per_page": limit})
        if not isinstance(rows, list):
            return []

        result: list[Issue] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            result.append(
                Issue(
                    kind="release",
                    repo=repo,
                    number=None,
                    title=str(row.get("name") or row.get("tag_name") or "release"),
                    url=str(row.get("html_url") or ""),
                    author=str(((row.get("author") or {}).get("login")) or "unknown"),
                    body=_short(str(row.get("body") or ""), MAX_BODY_CHARS),
                    labels=[str(row.get("tag_name") or "")],
                    updated_at=str(row.get("published_at") or row.get("created_at") or ""),
                    created_at=str(row.get("created_at") or ""),
                )
            )
        return result

    def _fetch_commits(self, repo: str, limit: int) -> list[Issue]:
        """Событие push сводим к одному сообщению на коммит.

        Так лента не разрастается при force-push на 50 коммитов, но каждый
        коммит остаётся отдельной строкой в истории.
        """
        rows = self._get(f"/repos/{repo}/commits", {"per_page": min(limit, MAX_COMMITS_SHOWN)})
        if not isinstance(rows, list):
            return []

        result: list[Issue] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            commit = row.get("commit") or {}
            message = str(commit.get("message") or "").strip()
            head = message.splitlines()[0] if message else "(без сообщения)"
            author_meta = commit.get("author") or {}
            result.append(
                Issue(
                    kind="commit",
                    repo=repo,
                    number=None,
                    title=_short(head, 140),
                    url=str(row.get("html_url") or ""),
                    author=str(author_meta.get("name") or "unknown"),
                    body=_short(message, 800),
                    labels=[],
                    updated_at=str(author_meta.get("date") or ""),
                    created_at=str(author_meta.get("date") or ""),
                )
            )
        return result

    # ---------- запись: ветки, коммиты, PR, комментарии, мердж ----------
    #
    # Все методы ниже идут через self._request, то есть через шов, где стоит
    # check_allowed. Это не стилистика: обход _request означал бы и обход
    # запрета Р-4/Р-10. Проверка №16 в smoke_local.py сверяет число вызовов
    # check_allowed с числом запросов, дошедших до заглушки, — она упадёт,
    # если какой-то метод пойдёт мимо шва.

    def _ref_sha(self, repo: str, branch: str) -> str:
        """sha вершины ветки. Отдельный помощник, чтобы ошибка была внятной.

        Используется GET /git/refs/heads/{branch} — МНОЖЕСТВЕННОЕ число,
        GitHub отдаёт массив (так этот путь и разрешён в белом списке).
        """
        refs = self._get(f"/repos/{repo}/git/refs/heads/{branch}")
        if isinstance(refs, list):
            if not refs:
                raise GitHubError(
                    f"в репозитории {repo} нет ветки {branch!r} — "
                    "создай её через create_branch или укажи существующую"
                )
            first = refs[0] if isinstance(refs[0], dict) else {}
        elif isinstance(refs, dict):
            # На случай, если прокси вернёт объект вместо массива.
            first = refs
        else:
            first = {}

        sha = ((first.get("object") or {}).get("sha")) or first.get("sha")
        if not isinstance(sha, str) or not sha:
            raise GitHubError(
                f"не удалось получить sha ветки {branch!r} в репозитории {repo}"
            )
        return sha

    def create_branch(self, repo: str, branch: str, from_branch: str = "main") -> str:
        """Создаёт ветку от from_branch и возвращает sha её вершины."""
        base_sha = self._ref_sha(repo, from_branch)
        data = self._request(
            "POST",
            f"/repos/{repo}/git/refs",
            payload={"ref": f"refs/heads/{branch}", "sha": base_sha},
        )
        if isinstance(data, dict):
            sha = ((data.get("object") or {}).get("sha")) or data.get("sha")
            if isinstance(sha, str) and sha:
                return sha
        # GitHub может ответить 201 с объектом ref; если sha не разобрали,
        # возвращаем базовый — ветка только что создана от него.
        return base_sha

    def commit_files(self, repo: str, branch: str, files: dict[str, str], message: str) -> str:
        """Коммитит НАБОР файлов ОДНИМ коммитом и возвращает его sha.

        Важно, почему один коммит: N отдельных коммитов — это N прогонов CI
        и N промежуточных состояний репозитория, где код не собирается. Ветка
        получает одно атомарное изменение.

        branch ОБЯЗАТЕЛЕН и не имеет значения по умолчанию: тихой записи в main
        быть не должно, ветку выбирает вызывающий код (Р-5).

        files — путь в репозитории -> полный текст файла.
        """
        if not files:
            raise GitHubError("commit_files: нечего коммитить — список файлов пуст")

        # 1. Вершина ветки и дерево её коммита.
        head_sha = self._ref_sha(repo, branch)
        commit = self._get(f"/repos/{repo}/git/commits/{head_sha}")
        base_tree = (commit.get("tree") or {}).get("sha") if isinstance(commit, dict) else None
        if not isinstance(base_tree, str) or not base_tree:
            raise GitHubError(
                f"не удалось получить дерево коммита {head_sha} в {repo}/{branch}"
            )

        # 2. Блобы: содержимое файла в base64, как требует Git Data API.
        entries: list[dict[str, object]] = []
        for path, content in files.items():
            blob = self._request(
                "POST",
                f"/repos/{repo}/git/blobs",
                payload={
                    "content": base64.b64encode((content or "").encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                },
            )
            blob_sha = blob.get("sha") if isinstance(blob, dict) else None
            if not isinstance(blob_sha, str) or not blob_sha:
                raise GitHubError(f"не удалось создать блоб для файла {path!r}")
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

        # 3. Новое дерево поверх существующего: остальные файлы сохраняются.
        tree = self._request(
            "POST",
            f"/repos/{repo}/git/trees",
            payload={"base_tree": base_tree, "tree": entries},
        )
        tree_sha = tree.get("sha") if isinstance(tree, dict) else None
        if not isinstance(tree_sha, str) or not tree_sha:
            raise GitHubError("не удалось создать дерево для коммита")

        # 4. Один коммит с одним родителем.
        new_commit = self._request(
            "POST",
            f"/repos/{repo}/git/commits",
            payload={"message": message, "tree": tree_sha, "parents": [head_sha]},
        )
        new_sha = new_commit.get("sha") if isinstance(new_commit, dict) else None
        if not isinstance(new_sha, str) or not new_sha:
            raise GitHubError("GitHub не вернул sha созданного коммита")

        # 5. Двигаем ветку на новый коммит.
        self._request(
            "PATCH",
            f"/repos/{repo}/git/refs/heads/{branch}",
            payload={"sha": new_sha, "force": False},
        )
        return new_sha

    def open_pull(self, repo: str, title: str, head: str, base: str, body: str = "") -> int:
        """Открывает pull request и возвращает его номер."""
        data = self._request(
            "POST",
            f"/repos/{repo}/pulls",
            payload={"title": title, "head": head, "base": base, "body": body},
        )
        number = data.get("number") if isinstance(data, dict) else None
        if not isinstance(number, int):
            raise GitHubError(f"GitHub не вернул номер PR для {title!r}")
        return number

    def comment_issue(self, repo: str, number: int, body: str) -> int:
        """Оставляет комментарий в issue или PR, возвращает id комментария."""
        data = self._request(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            payload={"body": body},
        )
        comment_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(comment_id, int):
            raise GitHubError(f"GitHub не вернул id комментария в {repo}#{number}")
        return comment_id

    # ---------- CI ----------

    def ci_verdict(self, repo: str, ref: str) -> CiVerdict:
        """Сводит check-runs и commit statuses в один вердикт по коммиту ref.

        Читаются оба источника: Actions пишут в check-runs, старые интеграции —
        в statuses. Опрос только одного даёт ложное «проверок нет».

        Правило сведения: зелёный только когда зелены оба непустых источника.
        Один зелёный источник при другом пустом — зелёный: это норма, когда
        репозиторий пользуется только Actions или только statuses.
        """
        runs_data = self._get(f"/repos/{repo}/commits/{ref}/check-runs")
        status_data = self._get(f"/repos/{repo}/commits/{ref}/status")

        run_list: list[dict] = []
        if isinstance(runs_data, dict) and isinstance(runs_data.get("check_runs"), list):
            run_list = [row for row in runs_data["check_runs"] if isinstance(row, dict)]
        elif isinstance(runs_data, list):
            run_list = [row for row in runs_data if isinstance(row, dict)]

        run_total = (
            runs_data.get("total_count")
            if isinstance(runs_data, dict) and isinstance(runs_data.get("total_count"), int)
            else len(run_list)
        )

        status_state = ""
        status_total = 0
        if isinstance(status_data, dict):
            raw_state = str(status_data.get("state") or "").lower()
            raw_total = status_data.get("total_count")
            status_total = raw_total if isinstance(raw_total, int) else 0

            # КЛЮЧЕВОЙ МОМЕНТ, из-за которого гейт раньше не работал.
            # GitHub отдаёт state="pending" вместе с total_count=0, когда
            # статусов НЕТ ВООБЩЕ. Документация говорит прямо: «pending if
            # there are no statuses or a context is pending». То есть одно
            # слово означает две разные вещи, и различает их только
            # total_count.
            #
            # Пока state читался без этой проверки, «статусов нет» выглядело
            # как «статус выполняется»: репозиторий на одних GitHub Actions
            # (у него ни одного commit status) получал pending навсегда, и
            # мердж был невозможен в принципе.
            if status_total > 0:
                status_state = raw_state
            else:
                # Статусов нет — поле state не значит ничего, игнорируем его
                # целиком: и для pending, и для failure, и для success.
                status_state = ""

        total = int(run_total) + int(status_total)
        if total == 0 and not run_list:
            return CiVerdict(state="none", total=0, reason="проверок нет")

        # --- ожидание: что-то ещё не завершилось ---
        for row in run_list:
            if str(row.get("status") or "").lower() not in ("completed", ""):
                name = str(row.get("name") or "проверка")
                return CiVerdict(
                    state="pending",
                    total=total,
                    reason=f"проверка {name!r} ещё выполняется",
                )
        if status_state in CI_STATUS_PENDING:
            return CiVerdict(
                state="pending", total=total, reason="статус коммита ещё выполняется"
            )

        # --- провал: любая неуспешная проверка ---
        failed: list[str] = []
        for row in run_list:
            conclusion = str(row.get("conclusion") or "").lower()
            if conclusion in CI_FAILURE_CONCLUSIONS:
                failed.append(str(row.get("name") or "проверка"))
            elif conclusion and conclusion not in CI_SUCCESS_CONCLUSIONS:
                # Неизвестный conclusion трактуем как провал: безопаснее
                # отказать в мердже, чем слить непроверенное.
                failed.append(str(row.get("name") or conclusion))
        if status_state in CI_STATUS_FAILURE:
            failed.append(f"статус коммита: {status_state}")

        if failed:
            return CiVerdict(
                state="red",
                total=total,
                failed=failed,
                reason="провалены проверки: " + ", ".join(failed),
            )

        # --- проверки есть, все завершены и успешны ---
        if total == 0:
            # Сюда попадаем, если источники отдали пустые массивы и пустой
            # state: это то же «проверок нет», а не зелёный.
            return CiVerdict(state="none", total=0, reason="проверок нет")

        return CiVerdict(state="green", total=total, reason="все проверки успешны")

    # ---------- мердж с гейтом ----------

    def merge_pull(self, repo: str, number: int, method: str = "merge") -> str:
        """Мерджит PR ТОЛЬКО при зелёном CI и возвращает sha результата.

        Вердикт читается ЗДЕСЬ, а не принимается аргументом. Если бы вердикт
        передавали снаружи, вызывающий код мог бы прислать «green» для
        непроверенного коммита — то есть гейт был бы декоративным.

        Защита от гонки: в теле PUT передаётся sha проверенного коммита.
        Между чтением вердикта и мерджем head мог обновиться — GitHub откажет,
        если sha не совпадает, и в main не попадёт код, который никто не
        проверял.
        """
        pull = self._get(f"/repos/{repo}/pulls/{number}")
        if not isinstance(pull, dict):
            raise GitHubError(f"GitHub не вернул данные PR #{number} в {repo}")

        head_sha = ((pull.get("head") or {}).get("sha"))
        if not isinstance(head_sha, str) or not head_sha:
            raise GitHubError(f"не удалось определить head.sha у PR #{number} в {repo}")

        verdict = self.ci_verdict(repo, head_sha)
        if not verdict.is_green:
            # Отказ ДО сети: PUT не отправляется вовсе.
            if verdict.state == "none":
                detail = "проверок нет — это не то же самое, что проверки прошли"
            elif verdict.state == "pending":
                detail = f"проверки ещё идут ({verdict.reason})"
            else:
                detail = verdict.reason or "проверки провалены"
            raise GitHubError(
                f"мердж PR #{number} в {repo} отменён: {detail}. "
                "Р-5: мердж только после зелёного CI"
            )

        data = self._request(
            "PUT",
            f"/repos/{repo}/pulls/{number}/merge",
            payload={"merge_method": method, "sha": head_sha},
        )
        if isinstance(data, dict):
            merged = data.get("sha")
            if isinstance(merged, str) and merged:
                return merged
            if data.get("merged") is False:
                raise GitHubError(
                    f"GitHub отказал в мердже PR #{number}: {data.get('message') or 'без описания'}"
                )
        return head_sha
