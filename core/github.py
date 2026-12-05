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
    """Тонкая обёртка над нужными эндпоинтами GitHub."""

    def __init__(self, token: str, repo: str, api_url: str = "https://api.github.com") -> None:
        self.token = token
        self.repo = repo
        self.api_url = api_url.rstrip("/")

    # ---------- транспорт ----------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _get(self, path: str, params: dict | None = None):
        return request_json(
            "GET", f"{self.api_url}{path}", headers=self._headers(), params=params
        )

    # ---------- проверки ----------

    def verify(self) -> str:
        """Проверяет токен и доступ к репозиторию. Возвращает логин владельца.

        Отдельный вызов нужен, чтобы падать на старте с понятным текстом, а не
        на первой же отправке в Telegram после пустого опроса.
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

        repo = self._get(f"/repos/{self.repo}")
        if repo.get("full_name", self.repo).lower() != self.repo.lower():
            raise GitHubError(
                f"репозиторий {self.repo} не найден или недоступен этому токену"
            )
        self.repo = repo["full_name"]
        return str(user.get("login") or "")

    # ---------- выборка ----------

    def fetch_events(self, events: tuple[str, ...], limit: int = 30) -> list[Issue]:
        """Собирает события всех включённых типов за один опрос.

        Порядок в списке — от новых к старым: если за тик накопилось много
        событий, отправлять их лучше в обратном порядке, чтобы чат читался
        сверху вниз по времени.
        """
        items: list[Issue] = []

        if {"issues", "issue_comment", "pull_request"} & set(events):
            items.extend(self._fetch_issues(limit))

        if "release" in events:
            items.extend(self._fetch_releases(min(limit, 10)))

        if "push" in events:
            items.extend(self._fetch_commits(min(limit, 10)))

        # Свежие сверху; событие без даты уйдёт в конец.
        items.sort(key=lambda item: item.updated_at or _iso_now(), reverse=True)
        return items

    def _fetch_issues(self, limit: int) -> list[Issue]:
        rows = self._get(
            f"/repos/{self.repo}/issues",
            {
                "state": "all",
                "sort": "updated",
                "direction": "desc",
                "per_page": limit,
            },
        )
        if not isinstance(rows, list):
            return []
        return [self._issue_from_api(row) for row in rows if isinstance(row, dict)]

    def _issue_from_api(self, row: dict) -> Issue:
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
            repo=self.repo,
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

    def fetch_last_comment(self, issue: Issue) -> tuple[str, str]:
        """Последний комментарий issue/PR как (автор, текст).

        Вызывается только когда комментарии уже есть: лишний запрос на каждый
        issue без обсуждения не нужен. Длинные ветки не листаем — берём
        последнюю страницу по 100 записей.
        """
        rows = self._get(
            f"/repos/{self.repo}/issues/{issue.number}/comments",
            {"per_page": 100},
        )
        if not isinstance(rows, list) or not rows:
            return "", ""
        last = rows[-1]
        author = str(((last.get("user") or {}).get("login")) or "unknown")
        return author, _short(str(last.get("body") or ""), 1500)

    def _fetch_releases(self, limit: int) -> list[Issue]:
        rows = self._get(f"/repos/{self.repo}/releases", {"per_page": limit})
        if not isinstance(rows, list):
            return []

        result: list[Issue] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            result.append(
                Issue(
                    kind="release",
                    repo=self.repo,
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

    def _fetch_commits(self, limit: int) -> list[Issue]:
        """Событие push сводим к одному сообщению на коммит.

        Так лента не разрастается при force-push на 50 коммитов, но каждый
        коммит остаётся отдельной строкой в истории.
        """
        rows = self._get(f"/repos/{self.repo}/commits", {"per_page": min(limit, MAX_COMMITS_SHOWN)})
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
                    repo=self.repo,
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
