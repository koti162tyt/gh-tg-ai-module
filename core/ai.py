"""Клиент провайдера нейросети и построение запроса.

Протокол — OpenAI-совместимый POST {AI_BASE_URL}/chat/completions: его
поддерживают OpenAI, DeepSeek, OpenRouter, Ollama и большинство остальных.
Поэтому отдельный SDK не нужен: одна функция, один формат ответа.

Промпт собран так, чтобы модель не выдумывала:
  * роль и задача сформулированы в system-сообщении;
  * в user-сообщении — только реальные поля события GitHub;
  * жёстко заданы длина, язык и запрет на домыслы;
  * ответ просим двумя короткими блоками, чтобы форматтер мог их разложить.
"""

from __future__ import annotations

import json

from .github import Issue
from .http import HttpError, request_json

# Что именно должен сделать бот при получении события.
KIND_HINTS = {
    "issue": "заявка или идея в issue",
    "pull_request": "предложенное изменение кода в pull request",
    "release": "публикация новой версии",
    "commit": "коммит в репозиторий",
}

SYSTEM_PROMPT = """Ты — ассистент команды разработки. Тебе дают одно событие из \
GitHub, и ты пишешь короткое уведомление для чата в Telegram.

Правила:
1. Пиши на языке, указанном в поле «Язык ответа».
2. Первая строка — суть события до 90 символов, обычным текстом без эмодзи.
3. Вторая часть — 1–2 предложения: что это значит и что с этим делать.
4. Опирайся только на переданные поля. Не придумывай имена, сроки, причины \
и решения, которых в событии нет.
5. Если текст на английском, суть можно перевести, но названия файлов, \
идентификаторы и наименования API оставляй как есть.
6. Не повторяй заголовок события дословно, если он уже в уведомлении.
7. Никакого Markdown: ответ будет вставлен в HTML-сообщение Telegram.

Верни ровно две строки:
КРАТКО: <суть события>
СОВЕТ: <что стоит сделать>"""


class AIError(RuntimeError):
    """Провайдер нейросети ответил ошибкой или вернул неожиданный формат."""


class AIClient:
    """Один вызов chat/completions на одно событие GitHub."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 400,
        timeout: float = 45.0,
        language: str = "ru",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.language = language

    # ---------- транспорт ----------

    def complete(self, messages: list[dict[str, str]]) -> str:
        """Возвращает текст ответа модели; падает AIError на любой проблеме."""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }

        try:
            data = request_json(
                "POST",
                f"{self.base_url}/chat/completions",
                headers=headers,
                payload=payload,
                timeout=self.timeout,
            )
        except HttpError as error:
            raise AIError(self._explain(error)) from error

        choices = data.get("choices") or []
        if not choices:
            raise AIError(
                f"ответ без choices: {json.dumps(data, ensure_ascii=False)[:300]}"
            )
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "").strip()
        if not content:
            raise AIError("модель вернула пустой ответ")
        return content

    @staticmethod
    def _explain(error: HttpError) -> str:
        if error.status in (401, 403):
            return f"провайдер не принял AI_API_KEY (HTTP {error.status})"
        if error.status == 404:
            return (
                "провайдер ответил 404: проверь AI_BASE_URL (должен указывать на "
                "каталог с /chat/completions) и AI_MODEL"
            )
        if error.status == 429:
            return "провайдер упёрся в лимит запросов или квоту (HTTP 429)"
        if error.status == 0:
            return f"провайдер недоступен: {error.body[:200]}"
        return f"провайдер ответил HTTP {error.status}: {error.body[:300]}"

    # ---------- промпт ----------

    def summarize(self, issue: Issue) -> str:
        """Короткая сводка одного события: два блока, как просил SYSTEM_PROMPT."""
        return self.complete(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(issue, self.language)},
            ]
        )


def build_user_prompt(issue: Issue, language: str = "ru") -> str:
    """Собирает user-сообщение из реальных полей события.

    Пустые поля не отправляем: модель охотнее дорисовывает то, чего не видит,
    чем признаёт отсутствие данных.
    """
    lines = [
        f"Репозиторий: {issue.repo}",
        f"Тип события: {KIND_HINTS.get(issue.kind, issue.kind)}",
    ]

    if issue.number is not None:
        lines.append(f"Номер: #{issue.number}")
    lines.append(f"Заголовок: {issue.short_title}")

    if issue.author and issue.author != "unknown":
        lines.append(f"Автор: {issue.author}")
    if issue.kind in ("issue", "pull_request"):
        lines.append(f"Состояние: {issue.state}")
    if issue.is_draft:
        lines.append("Признак: черновик, не готов к слиянию")
    if issue.labels:
        lines.append(f"Метки: {', '.join(label for label in issue.labels if label)}")
    if issue.comments:
        lines.append(f"Комментариев: {issue.comments}")
    if issue.body:
        lines.append(f"Текст:\n{issue.body}")
    if issue.last_comment:
        lines.append(f"Последний комментарий ({issue.last_comment_author}):\n{issue.last_comment}")

    lines.append(f"Ссылка: {issue.url}")
    lines.append(f"Язык ответа: {language}")
    return "\n".join(lines)


def parse_summary(text: str) -> tuple[str, str]:
    """Разбирает ответ модели на (суть, совет).

    Модель не всегда отвечает ровно двумя строками: если разметка сбилась,
    первая строка уходит в суть, а всё остальное — в совет. Пустой ответ
    трактуется как отсутствие сводки, и тогда форматтер берёт данные GitHub.
    """
    summary, advice = "", ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        # Модель любит обернуть метку в markdown-звёздочки: **КРАТКО:**. Снимаем
        # их до сравнения, иначе метка не распознается и строка уйдёт целиком
        # в суть вместе со словом «КРАТКО».
        normalized = stripped.replace("**", "").replace("__", "").strip()
        upper = normalized.upper()

        if upper.startswith(("КРАТКО:", "SHORT:", "SUMMARY:", "TL;DR:")):
            summary = normalized.split(":", 1)[1].strip()
        elif upper.startswith(("СОВЕТ:", "ADVICE:", "NEXT:", "ДЕЙСТВИЕ:")):
            advice = normalized.split(":", 1)[1].strip()
        elif not summary:
            summary = normalized
        elif not advice:
            advice = normalized
        else:
            advice = f"{advice} {normalized}"

    # Модель иногда оборачивает строки в кавычки.
    return _clean(summary), _clean(advice)


def _clean(text: str) -> str:
    value = text.strip().strip('"«»').strip()
    while value.startswith("**") and value.endswith("**") and len(value) > 4:
        value = value[2:-2].strip()
    return value
