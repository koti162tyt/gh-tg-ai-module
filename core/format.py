"""Сборка HTML-сообщения для Telegram.

Правила, из которых состоит формат:
  * каждая строка самодостаточна — открытые теги закрываются в той же строке,
    иначе split_message порежет сообщение по живому тегу и Telegram ответит
    ошибкой разметки;
  * весь внешний текст экранируется: в заголовках issue регулярно встречаются
    <, > и &, и без экранирования сообщение не отправится вовсе;
  * ссылка идёт отдельной строкой в конце, чтобы превью не отключалось ради
    каждой второй строки.
"""

from __future__ import annotations

import html

from .github import Issue

# Сколько символов тела issue показывать, когда модель не дала сводку.
FALLBACK_BODY_CHARS = 400

KIND_ICONS = {
    "issue": "🐞",
    "pull_request": "🔀",
    "release": "🚀",
    "commit": "📦",
}

KIND_LABELS = {
    "issue": "issue",
    "pull_request": "pull request",
    "release": "release",
    "commit": "commit",
}


def escape(text: str) -> str:
    """Экранирует текст под HTML-разметку Telegram.

    quote=False: кавычки не трогаем, они встречаются в обычном тексте и в
    атрибутах не используются.
    """
    return html.escape(text or "", quote=False)


def escape_attr(text: str) -> str:
    """Экранирует значение атрибута — для href.

    Здесь quote=True обязателен: адрес с кавычкой внутри (`...?q="x"`)
    закрывал атрибут раньше времени, и Telegram отвечал ошибкой разметки,
    то есть событие вообще не доставлялось. Строка «&» в URL при этом тоже
    не должна оставаться сырой — её ломает тот же HTML-парсер.
    """
    return html.escape(text or "", quote=True)


def _short(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def build_message(issue: Issue, summary: str = "", advice: str = "") -> str:
    """Собирает сообщение из события и ответа модели.

    Если модель не ответила или ответ пустой, сообщение всё равно уходит:
    уведомление о событии полезнее, чем тишина из-за недоступного провайдера.
    """
    icon = KIND_ICONS.get(issue.kind, "•")
    kind = KIND_LABELS.get(issue.kind, issue.kind)
    anchor = f" #{issue.number}" if issue.number is not None else ""

    lines: list[str] = [
        f"{icon} <b>{escape(kind)}{escape(anchor)}</b> · <code>{escape(issue.repo)}</code>"
    ]

    if summary:
        # Сводка модели заменяет дословный заголовок: она уже его пересказала.
        lines.append(f"<b>{escape(_short(summary, 300))}</b>")
    else:
        lines.append(f"<b>{escape(_short(issue.title, 300))}</b>")

    if advice:
        lines.append(escape(advice))

    if not summary and not advice and issue.body:
        # Фолбэк: показываем начало тела, чтобы уведомление не было пустым.
        lines.append(escape(_short(issue.body, FALLBACK_BODY_CHARS)))

    lines.append("")  # пустая строка между смыслом и метаданными

    meta: list[str] = []
    if issue.author and issue.author != "unknown":
        meta.append(f"👤 {escape(issue.author)}")
    if issue.comments:
        meta.append(f"💬 {issue.comments}")
    if issue.kind in ("issue", "pull_request"):
        meta.append(escape(issue.state))
    if issue.is_draft:
        meta.append("черновик")

    if meta:
        lines.append(" · ".join(meta))

    labels = [label for label in issue.labels if label]
    if labels:
        lines.append(f"🏷 {escape(', '.join(labels[:8]))}")

    if issue.last_comment and issue.last_comment_author:
        quote = _short(issue.last_comment, 200)
        lines.append(f"💬 <b>{escape(issue.last_comment_author)}:</b> {escape(quote)}")

    if issue.url:
        lines.append(f'🔗 <a href="{escape_attr(issue.url)}">открыть в GitHub</a>')

    return "\n".join(line for line in lines if line is not None).strip()


def build_error_notice(issue: Issue, error: str) -> str:
    """Сообщение, когда уведомление собрано, но провайдер модели упал.

    Нужен для режима AI_FAIL_OPEN: событие всё равно уходит в чат, но с
    пометкой, что сводки нет, — чтобы поломка провайдера не выглядела как
    «GitHub замолчал».
    """
    message = build_message(issue)
    return f"{message}\n\n<i>сводка нейросети недоступна: {escape(_short(error, 200))}</i>"
