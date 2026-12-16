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

CHAT_SYSTEM_PROMPT = """Ты — помощник владельца репозитория в чате Telegram. \
Он пишет тебе сообщение, ты отвечаешь коротко и по существу.

Правила:
1. Отвечай на языке собеседника.
2. Ты НЕ видишь содержимое его репозиториев и не выполняешь действия сам. \
Если спрашивают про конкретный код, файл или состояние задачи — честно скажи, \
что не видишь этого, и предложи команду, которая покажет (например, /status \
или /fix <задача>).
3. Не придумывай факты о репозитории, коммитах, числах и людях. Лучше \
«не знаю», чем выдумка.
4. Коротко: 1–3 предложения. Без Markdown, без эмодзи.
5. Не обещай действий, которых ты не можешь сделать. Ты умеешь: /status, \
/stop, /start, /fix <задача> — перечисли их, если человек спрашивает, что \
умеет бот."""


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
                # Повтор здесь безопасен: провайдер, ответивший «capacity
                # exhausted», работу не начинал, и второй запрос ничего не
                # спишет дважды. Без этого перегруженный upstream бесплатной
                # модели ронял сводку с первого раза.
                retry_safe=True,
            )
        except HttpError as error:
            raise AIError(self._explain(error)) from error

        # Ответ обязан быть объектом: OpenAI-совместимые прокси и заглушки
        # иногда отдают список. Без этой проверки из complete() вылетал бы
        # AttributeError мимо `except AIError` в worker, и одно кривое
        # событие убивало весь тик.
        if not isinstance(data, dict):
            raise AIError(
                f"ответ провайдера не объект, а {type(data).__name__}: "
                f"{json.dumps(data, ensure_ascii=False)[:200]}"
            )

        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices:
            raise AIError(
                f"ответ без choices: {json.dumps(data, ensure_ascii=False)[:300]}"
            )

        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        if not isinstance(message, dict):
            message = {}

        content = _content_text(message.get("content")).strip()
        if not content:
            # Пустая строка — не повод ронять модуль, но и не повод отправлять
            # пустое уведомление: форматтер возьмёт данные GitHub.
            reason = first.get("finish_reason") or "не указана"
            raise AIError(
                f"модель вернула пустой ответ (finish_reason: {reason})"
            )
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
            # У 429 две разные причины, и путать их дорого: «кончилась квота»
            # требует денег или другого ключа, «перегружен провайдер» —
            # нескольких секунд ожидания. Различаем по телу ответа.
            body = (error.body or "").lower()
            overloaded = any(
                marker in body
                for marker in (
                    "capacity is exhausted",
                    "provider_overloaded",
                    "overloaded",
                    "capacity",
                )
            )
            wait = (
                f", ждать {error.retry_after:g} с"
                if error.retry_after is not None
                else ""
            )
            if overloaded:
                return (
                    "провайдер модели перегружен (HTTP 429, capacity exhausted) — "
                    f"это не твоя квота, а загрузка upstream{wait}. "
                    "Повтор следующим тиком"
                )
            return (
                f"провайдер упёрся в лимит запросов или квоту (HTTP 429){wait}"
            )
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

    def reply(self, text: str, history: list[dict[str, str]] | None = None) -> str:
        """Отвечает на свободный текст из чата.

        Это отдельный разговор, а не сводка события: человек спрашивает —
        бот отвечает. history — прошлые реплики (role/content), если есть.
        Промпт прямо запрещает выдумывать факты о репозитории: модель не
        знает содержимого кода, и сочинять ей нельзя.
        """
        messages: list[dict[str, str]] = [
            {"role": "system", "content": CHAT_SYSTEM_PROMPT}
        ]
        if history:
            messages.extend(history[-8:])
        messages.append({"role": "user", "content": text})
        return self.complete(messages)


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


def _content_text(content: object) -> str:
    """Приводит поле content к тексту.

    По спецификации OpenAI это строка, но провайдеры и прокси отдают ещё и
    список частей: [{"type": "text", "text": "..."}]. Без разбора такого
    ответа str() дал бы питоновский repr списка, и в Telegram уехало бы
    «[{'type': 'text', ...}]» вместо сводки.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, str):
                pieces.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    pieces.append(text)
                elif isinstance(text, dict):
                    # Anthropic-подобная форма: {"text": {"value": "..."}}
                    value = text.get("value")
                    if isinstance(value, str):
                        pieces.append(value)
        return " ".join(piece for piece in pieces if piece).strip()
    if content is None:
        return ""
    return str(content)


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
