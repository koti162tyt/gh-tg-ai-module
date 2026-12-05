"""Клиент Telegram Bot API: проверка бота и отправка HTML-сообщений.

Ограничения Telegram, которые здесь учтены:
  * длина одного сообщения — 4096 символов, длиннее нельзя (400 Bad Request);
  * разметка — только HTML/MarkdownV2, обычный текст безопаснее, но ссылки
    и жирный шрифт читаются лучше, поэтому HTML с экранированием;
  * превью ссылок отключено: уведомление не должно разворачиваться в карточку
    на пол-экрана.

Модуль не слушает входящие сообщения и не делает long polling: он только
отправляет. Поэтому адрес API нужен один — POST /bot<token>/sendMessage.
"""

from __future__ import annotations

from .http import HttpError, request_json

# Жёсткий лимит Telegram на текст одного сообщения.
MAX_MESSAGE_CHARS = 4096


class TelegramError(RuntimeError):
    """Bot API вернул ok=false или сеть недоступна."""


class TelegramClient:
    """Отправка уведомлений в один чат."""

    def __init__(self, token: str, chat_id: str, api_url: str = "https://api.telegram.org") -> None:
        self.token = token
        self.chat_id = chat_id
        self.api_url = api_url.rstrip("/")

    # ---------- транспорт ----------

    def _call(self, method: str, payload: dict | None = None):
        url = f"{self.api_url}/bot{self.token}/{method}"
        try:
            return request_json("POST", url, payload=payload or {})
        except HttpError as error:
            raise TelegramError(self._explain(method, error)) from error

    @staticmethod
    def _explain(method: str, error: HttpError) -> str:
        """Переводит частые ответы Bot API в подсказку, что именно не так."""
        if error.status in (401, 404):
            return (
                f"Telegram не принял токен бота при {method} (HTTP {error.status}): "
                "проверь TELEGRAM_BOT_TOKEN"
            )
        if error.status == 400 and "chat not found" in error.body.lower():
            return (
                "чат не найден: проверь TELEGRAM_CHAT_ID — для канала бери id вида "
                "-100…, а бот должен быть в нём администратором"
            )
        if error.status == 403:
            return (
                "боту не хватает прав: в канале/группе он должен уметь писать сообщения"
            )
        if error.status == 429:
            return "Telegram просит подождать: слишком много сообщений, сбавь частоту опроса"
        return str(error)

    # ---------- проверки ----------

    def verify(self) -> str:
        """Возвращает @username бота; падает, если токен неверный."""
        data = self._call("getMe", {})
        if not data.get("ok"):
            raise TelegramError(
                f"getMe вернул ok=false: {data.get('description') or 'без описания'}"
            )
        result = data.get("result") or {}
        return str(result.get("username") or result.get("first_name") or "бот")

    # ---------- отправка ----------

    def send_html(self, text: str) -> int:
        """Отправляет сообщение, при необходимости режет его на части.

        Возвращает количество отправленных сообщений: по нему worker решает,
        что событие доставлено и можно помечать его как обработанное.
        """
        parts = split_message(text)
        for index, part in enumerate(parts, start=1):
            payload = {
                "chat_id": self.chat_id,
                "text": part,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": False,
            }
            data = self._call("sendMessage", payload)
            if not data.get("ok"):
                raise TelegramError(
                    f"sendMessage вернул ok=false на части {index}/{len(parts)}: "
                    f"{data.get('description') or 'без описания'}"
                )
        return len(parts)


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Делит сообщение на части по строкам, не разрывая HTML-теги.

    Форматтер собирает сообщение из цельных строк, каждая из которых держит
    свои теги закрытыми, поэтому резать по строкам безопасно. Через
    split_message проходят и слишком длинные строки без тегов.
    """
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if current:
            parts.append("\n".join(current))
            current, size = [], 0

    for line in text.split("\n"):
        addition = len(line) + (1 if current else 0)
        if size + addition <= limit:
            current.append(line)
            size += addition
            continue

        # Строка не влезает в текущую часть — закрываем её и начинаем новую.
        flush()

        if len(line) <= limit:
            current.append(line)
            size = len(line)
            continue

        # Одна строка длиннее лимита: такая может появиться только в тексте
        # без разметки (тело issue). Режем по словам.
        for chunk in _split_long_line(line, limit):
            if len(chunk) < limit and size + len(chunk) + 1 <= limit:
                current.append(chunk)
                size += len(chunk) + (1 if size else 0)
            else:
                flush()
                current.append(chunk)
                size = len(chunk)

    flush()
    return parts or [""]


def _split_long_line(line: str, limit: int) -> list[str]:
    chunks: list[str] = []
    words = line.split(" ")
    buffer = ""
    for word in words:
        candidate = f"{buffer} {word}".strip() if buffer else word
        if len(candidate) <= limit:
            buffer = candidate
            continue
        if buffer:
            chunks.append(buffer)
        # Одно слово длиннее лимита (URL) — режем принудительно.
        while len(word) > limit:
            chunks.append(word[:limit])
            word = word[limit:]
        buffer = word
    if buffer:
        chunks.append(buffer)
    return chunks
