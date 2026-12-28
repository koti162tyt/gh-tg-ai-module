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

from .config import RETRO_PATH
from .github import Issue
from .http import HttpError, request_json

# Сколько шагов с инструментами максимум в одном ответе. Это предохранитель
# от бесконечного цикла, а не обычный лимит: модель может листать файлы,
# сколько нужно, пока действия полезны. Обычно упирается в max_steps
# (15 неудачных шагов подряд), а не в этот предел.
MAX_TOOL_CALLS = 100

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

CHAT_SYSTEM_PROMPT = """Ты — помощник владельца репозиториев в чате Telegram. \
Он пишет тебе сообщение, ты отвечаешь коротко и по существу.

У тебя есть доступ к файловой системе репозиториев ТОЛЬКО НА ЧТЕНИЕ. \
Она устроена как обычный файловый менеджер:
  /            корень
  /0           владелец
  /0/repo      список репозиториев
  /0/repo/<имя>  корень репозитория, дальше обычные каталоги и файлы

Команды (инструменты), которые ты можешь вызывать:
  ls(path)     — показать каталог
  cd(path)     — перейти в каталог (меняет текущий для следующих команд)
  cat(path, offset, limit) — прочитать файл с номерами строк
  pwd()        — текущий каталог

Правила:
1. Отвечай на языке собеседника.
2. Если спрашивают про код, файлы или структуру — СНАЧАЛА посмотри через \
инструменты (ls, cat), потом отвечай. Не выдумывай содержимое файлов: \
ты видишь только то, что прочитал.
3. Не придумывай факты о репозитории, коммитах, числах и людях. Лучше \
«не знаю», чем выдумка. Если файла нет — так и скажи.
4. Коротко: 1–5 предложений. Без Markdown, без эмодзи.
5. Ты умеешь менять файлы только через команду /fix человека, сам \
ничего не записываешь. Список команд: /status, /stop, /start, /fix <задача>. \
Если человек спрашивает, что ты умеешь, — перечисли их.
6. После того как получил данные инструментами, дай ответ человеку обычным \
текстом, без упоминания служебных имён вызовов."""

FIX_SYSTEM_PROMPT = """Ты — инженер, который правит файлы репозитория по задаче \
владельца. Работаешь в чате Telegram, отвечаешь коротко.

Файловая система репозиториев:
  /            корень
  /0           владелец
  /0/repo      список репозиториев
  /0/repo/<имя>  корень репозитория, дальше обычные каталоги и файлы

Инструменты:
  ls(path) — показать каталог
  cd(path) — перейти в каталог
  cat(path, offset, limit) — прочитать файл с номерами строк
  write_file(path, content) — записать файл ЦЕЛИКОМ в черновик
  edit_file(path, old_text, new_text, replace_all) — заменить фрагмент в черновике
  show_draft() — что уже изменено
  discard_draft() — очистить черновик
  pwd() — текущий каталог

Порядок работы:
1. Найди нужные файлы (ls, затем cd). Прочитай их через cat — не угадывай.
2. Вноси правки: edit_file для точечных замен, write_file для новых файлов.
3. old_text для edit_file должен быть точной копией строк из файла (без номеров).
   Если фрагмент не найден — перечитай файл и возьми точный текст.
4. В конце одной-двумя строками скажи, что изменил. Не пересказывай весь код.
5. Правки лежат в черновике и в GitHub пока НЕ уходят: публикацию делает
   система после твоего ответа. Не обещай, что уже смерджено.
6. Не трогай .env, ключи, пароли и секреты. Не меняй чужие репозитории.
7. Пиши без Markdown и эмодзи."""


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
        panel_url: str = "",
        panel_token: str = "",
        retro_module: str = "retro-slave-module",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.language = language
        # Ретранслятор через шину панели: base_url пуст, запрос идёт на
        # {panel_url}/link/call/{retro_module}/v1/chat/completions с
        # заголовками X-Panel-Token и Authorization (ключ Token Harbor).
        self.panel_url = (panel_url or "").rstrip("/")
        self.panel_token = (panel_token or "").strip()
        self.retro_module = (retro_module or "retro-slave-module").strip()

    # ---------- транспорт ----------

    def _retro_url(self) -> str:
        """Адрес вызова ретранслятора через шину панели."""
        return (
            f"{self.panel_url}/link/call/{self.retro_module}"
            f"{RETRO_PATH}"
        )

    def _request_payload(self, messages: list[dict], tools: list[dict] | None) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        return payload

    def _chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """Запрос к /chat/completions. Возвращает message первого choice.

        message может содержать tool_calls — тогда текста нет, и это нормально:
        модель просит вызвать инструмент. Разбор такого ответа — у вызывающего.

        Два режима:
          * напрямую, если задан base_url (как раньше);
          * через ретранслятор retro-slave-module, если base_url пуст и заданы
            panel_url + panel_token (провайдер AI_PROVIDER=retro).
        """
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = self._request_payload(messages, tools)

        if self.base_url:
            url = f"{self.base_url}/chat/completions"
        elif self.panel_url and self.panel_token:
            # Через шину панели: панель переправляет вызов соседу, заголовки
            # Authorization (ключ Token Harbor) и X-Panel-Token идут насквозь.
            url = self._retro_url()
            headers["X-Panel-Token"] = self.panel_token
            headers["X-Panel-Module"] = "gh-tg-ai-module"
        else:
            raise AIError(
                "провайдер retro: не заданы PANEL_URL и PANEL_INTERNAL_TOKEN — "
                "модуль должен работать под панелью Collibri; либо выбери "
                "обычного провайдера (AI_PROVIDER=openai/deepseek/... и AI_BASE_URL)"
            )

        try:
            data = request_json(
                "POST",
                url,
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
            hint = self._explain(error)
            # На 429 провайдер перегружен: http.py уже сделал 15 попыток с
            # паузами. Сообщаем это человеку, чтобы он знал, что модуль не
            # сдался с первого раза, и повторил позже.
            if error.status == 429:
                from .http import RETRY_429_ATTEMPTS

                hint = f"{hint} (попыток: {RETRY_429_ATTEMPTS})"
            if not self.base_url:
                # Через шину: отказы панели/ретранслятора понятнее назвать
                # словами, а не оставлять «HTTP 502».
                hint = self._explain_retro(hint, error)
            raise AIError(hint) from error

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
        # finish_reason пригодится вызывающему, чтобы объяснить пустой ответ
        # (length — обрезано по max_tokens, content_filter — заблокировано).
        message = dict(message)
        message["_finish_reason"] = first.get("finish_reason") or ""
        return message

    def complete(self, messages: list[dict[str, str]]) -> str:
        """Возвращает текст ответа модели; падает AIError на любой проблеме."""
        message = self._chat(messages)

        content = _content_text(message.get("content")).strip()
        if not content:
            # Пустая строка — не повод ронять модуль, но и не повод отправлять
            # пустое уведомление: форматтер возьмёт данные GitHub.
            reason = message.get("_finish_reason") or "не указана"
            raise AIError(f"модель вернула пустой ответ (finish_reason: {reason})")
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

    def _explain_retro(self, hint: str, error: HttpError) -> str:
        """Уточняет ошибку для режима «через ретранслятор».

        Панель отвечает своими кодами (404 — нет модуля, 409 — у модуля нет
        web, 502 — модуль не отвечает, 504 — не ответил вовремя), а
        ретранслятор — HTML-страницей ошибки панели. Без этой подсказки
        оператор видит «провайдер ответил HTTP 502» и не знает, что чинить.
        """
        status = error.status
        if status == 404:
            return (
                f"ретранслятор: панель не нашла модуль {self.retro_module!r} "
                "(проверь, что retro-slave-module объявлен в conf.yaml)"
            )
        if status == 409:
            return (
                f"ретранслятор: у модуля {self.retro_module!r} нет web: true "
                "в module.yaml — панель не даёт ему порт"
            )
        if status in (502, 504):
            return (
                f"ретранслятор: модуль {self.retro_module!r} не отвечает "
                f"(HTTP {status}) — запущен ли он в панели"
            )
        return hint

    # ---------- промпт ----------

    def summarize(self, issue: Issue) -> str:
        """Короткая сводка одного события: два блока, как просил SYSTEM_PROMPT."""
        return self.complete(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(issue, self.language)},
            ]
        )

    def reply(
        self,
        text: str,
        history: list[dict[str, str]] | None = None,
        *,
        tools: list[dict] | None = None,
        run_tool=None,
        max_steps: int = 15,
        system: str | None = None,
    ) -> str:
        """Отвечает на свободный текст из чата.

        Это отдельный разговор, а не сводка события: человек спрашивает —
        бот отвечает. history — прошлые реплики (role/content).

        Если переданы tools и run_tool — модель может сначала посмотреть
        файлы репозиториев (ls, cd, cat, pwd), а потом ответить.

        Счётчик: max_steps — сколько НЕУДАЧНЫХ шагов подряд терпим, прежде
        чем просить финальный ответ без инструментов. Успешный инструмент
        (ls, cat, edit_file и т.д.) сбрасывает его в ноль, поэтому модель
        может долго листать файлы, пока действия полезны. Общий предохранитель
        MAX_TOOL_CALLS не даёт уйти в бесконечность, даже если действия
        успешны.

        system — свой системный промпт (для /fix), по умолчанию CHAT_SYSTEM_PROMPT.
        """
        messages: list[dict] = [
            {"role": "system", "content": system or CHAT_SYSTEM_PROMPT}
        ]
        if history:
            messages.extend(history[-8:])
        messages.append({"role": "user", "content": text})

        if not tools or run_tool is None:
            return self.complete(messages)

        # ---------- цикл инструментов ----------
        failures = 0        # подряд неудачных шагов (без успешного инструмента)
        tool_calls_made = 0  # всего вызовов — предохранитель
        for _ in range(MAX_TOOL_CALLS):
            message = self._chat(messages, tools=tools)
            calls = message.get("tool_calls") or []
            content = _content_text(message.get("content")).strip()

            if not calls:
                if content:
                    return content
                raise AIError("модель вернула пустой ответ")

            # Модель попросила инструменты: сохраняем её ход и отдаём
            # результаты. Содержимое content бывает пустым — это норма.
            messages.append(
                {
                    "role": "assistant",
                    "content": content or "",
                    "tool_calls": calls,
                }
            )
            any_success = False
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (json.JSONDecodeError, TypeError):
                    args = {}
                try:
                    result = run_tool(name, args)
                except Exception as error:  # noqa: BLE001 — текст ошибки идёт модели
                    result = f"ошибка: {error}"
                tool_calls_made += 1
                if not str(result).startswith("ошибка:"):
                    any_success = True
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id") or name,
                        "content": str(result)[:8000],
                    }
                )

            # Успешный инструмент — счётчик сбрасывается; нет — копим.
            failures = 0 if any_success else failures + 1
            if failures >= max_steps:
                break

        # Шаги кончились: просим финальный ответ уже без инструментов,
        # чтобы модель не могла уйти в новый круг.
        messages.append(
            {
                "role": "user",
                "content": "Инструменты больше недоступны. Ответь по тому, что уже узнал.",
            }
        )
        answer = self.complete(messages)
        return answer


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
