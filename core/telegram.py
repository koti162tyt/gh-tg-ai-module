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

import traceback

import re

from .http import DEFAULT_TIMEOUT, HttpError, request_json

# Жёсткий лимит Telegram на текст одного сообщения.
#
# Считается он не в символах Python, а в единицах UTF-16: Telegram режет текст
# по своей внутренней модели, где эмодзи и редкие символы занимают две
# единицы. 4096 символов «🔥» — это 8192 единицы UTF-16, и такое сообщение
# Telegram отклоняет с 400 Bad Request, хотя len() показывает 4096.
MAX_MESSAGE_CHARS = 4096

# Теги, которые Telegram понимает в parse_mode=HTML. Нужны, чтобы при делении
# сообщения закрывать открытые теги в конце части и открывать заново в начале
# следующей: разметка не должна «переезжать» через границу.
_OPEN_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)((?:[^<>\"']|\"[^\"]*\"|'[^']*')*)>")
_CLOSE_TAG = re.compile(r"</([a-zA-Z][a-zA-Z0-9-]*)>")
_TAG_NAME = re.compile(r"<[^>]*>|</[^>]*>")

# Предохранитель для place(): каждый виток обязан продвигать раскладку, но
# если будущая правка это сломает, лучше явная ошибка, чем зависший модуль.
# Щедро: реально нужно не больше нескольких витков на кусок.
_MAX_PLACE_STEPS = 200


class TelegramError(RuntimeError):
    """Bot API вернул ok=false или сеть недоступна."""


def utf16_len(text: str) -> int:
    """Длина строки в единицах UTF-16 — так её считает Telegram."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _slice_utf16(text: str, limit: int) -> tuple[str, str]:
    """Делит строку по границе лимита в единицах UTF-16.

    Возвращает (голову, хвост). Суррогатная пара не разрывается: символ,
    который в UTF-16 занимает две единицы, целиком уходит в одну из частей.
    """
    used = 0
    index = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > limit:
            break
        used += width
        index += 1
    return text[:index], text[index:]


def _tag_balance(text: str) -> list[tuple[str, str]]:
    """Возвращает список незакрытых тегов в виде (полное открытие, имя)."""
    stack: list[tuple[str, str]] = []
    for match in _TAG_NAME.finditer(text):
        raw = match.group(0)
        if raw.startswith("</"):
            name = raw[2:-1].strip().lower()
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][1] == name:
                    del stack[index:]
                    break
        elif raw.endswith("/>"):
            continue
        else:
            opening = _OPEN_TAG.match(raw)
            if opening:
                stack.append((raw, opening.group(1).lower()))
    return stack


def _close_tags(text: str) -> str:
    """Дописывает закрывающие теги для всех незакрытых."""
    balance = _tag_balance(text)
    if not balance:
        return text
    return text + "".join(f"</{name}>" for _, name in reversed(balance))


class TelegramClient:
    """Отправка уведомлений получателям из белого списка."""

    def __init__(
        self,
        token: str,
        recipients: tuple[int, ...] | list[int] | int | str = (),
        api_url: str = "https://api.telegram.org",
    ) -> None:
        self.token = token
        # Кому слать: числовые user id. Пустой список — никому, и это
        # осознанное умолчание: незнакомый чат не должен получать код
        # владельца. Одиночное значение принимаем ради совместимости.
        if isinstance(recipients, (int, str)):
            recipients = (recipients,) if str(recipients).strip() else ()
        self.recipients: tuple[int, ...] = tuple(
            int(value) for value in recipients if str(value).strip()
        )
        self.api_url = api_url.rstrip("/")

    # ---------- транспорт ----------

    def _call(
        self,
        method: str,
        payload: dict | None = None,
        *,
        timeout: float | None = None,
    ):
        """Запрос к Bot API.

        timeout нужен для long polling: сокет обязан ждать дольше, чем сам
        Telegram держит соединение, иначе опрос будет обрываться по таймауту
        на каждом пустом ответе.
        """
        url = f"{self.api_url}/bot{self.token}/{method}"
        try:
            return request_json(
                "POST", url, payload=payload or {}, timeout=timeout or DEFAULT_TIMEOUT
            )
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
                "чат не найден: человек должен сам первым написать боту "
                "(/start), иначе Telegram не даёт слать ему личные сообщения"
            )
        if error.status == 403:
            return (
                "боту не хватает прав: в канале/группе он должен уметь писать сообщения"
            )
        if error.status == 429:
            # Retry-After приходит не всегда, поэтому подсказка строится так,
            # чтобы быть полезной и без него.
            if error.retry_after is not None:
                wait = f"{error.retry_after:g} с"
                return (
                    f"Telegram просит подождать {wait}: слишком много сообщений. "
                    "Модуль повторит отправку следующим тиком; если повторяется — "
                    "увеличь POLL_SECONDS"
                )
            return (
                "Telegram просит подождать: слишком много сообщений, сбавь частоту "
                "опроса (POLL_SECONDS)"
            )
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

    def send_html(
        self, text: str, to: int | None = None, *, parse_mode: str | None = "HTML"
    ) -> int:
        """Отправляет сообщение каждому получателю в личку.

        Возвращает число успешных доставок: по нему worker решает, что
        событие доставлено. Если получателей несколько, одно и то же
        уведомление уходит всем — это уведомление команде, а не личное.

        Ошибка одного получателя не мешает остальным: у кого-то может не
        быть открытого диалога с ботом (Telegram требует, чтобы человек
        первым написал боту), и это не повод не слать остальным.

        parse_mode=None — обычный текст: поле вообще не передаётся.
        Это нужно для ответов модели и команд: там могут встретиться
        «<» или «&», и с разметкой Telegram ответил бы 400 Bad Request
        «can't parse entities». Уведомления же собраны нашим форматтером
        и экранированы, для них остаётся HTML.
        """
        targets = (int(to),) if to is not None else self.recipients
        if not targets:
            return 0

        parts = split_message(text)
        delivered = 0
        last_error: Exception | None = None

        for chat in targets:
            for index, part in enumerate(parts, start=1):
                payload = {
                    "chat_id": chat,
                    "text": part,
                    "disable_web_page_preview": True,
                }
                if parse_mode:
                    payload["parse_mode"] = parse_mode
                try:
                    data = self._call("sendMessage", payload)
                except TelegramError as error:
                    # «Форматирование не принимается»: Telegram вернул 400
                    # (can't parse entities или недопустимый parse_mode).
                    # Текст важнее оформления — повторяем ту же часть обычным
                    # текстом, без разметки. Иначе сообщение не уйдёт вовсе.
                    if parse_mode and "HTTP 400" in str(error):
                        plain = dict(payload)
                        plain.pop("parse_mode", None)
                        try:
                            data = self._call("sendMessage", plain)
                        except TelegramError as retry_error:
                            last_error = retry_error
                            print(
                                f"[telegram] {chat} не получил часть {index}/{len(parts)} "
                                f"даже без разметки: {retry_error}",
                                flush=True,
                            )
                            traceback.print_exc()
                            break
                    else:
                        last_error = error
                        print(
                            f"[telegram] {chat} не получил часть {index}/{len(parts)}: {error}",
                            flush=True,
                        )
                        traceback.print_exc()
                        break
                if not data.get("ok"):
                    last_error = TelegramError(
                        f"sendMessage вернул ok=false: "
                        f"{data.get('description') or 'без описания'}"
                    )
                    print(f"[telegram] {chat}: {last_error}", flush=True)
                    break
                delivered += 1

        if delivered == 0 and last_error is not None:
            raise TelegramError(str(last_error))
        return delivered

    def get_updates(
        self,
        offset: int = 0,
        *,
        timeout: int = 25,
        limit: int = 100,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        """Long polling: забирает новые обновления из чата.

        Пустой список — не ошибка, а нормальный ответ «за timeout секунд
        ничего не пришло». Разбор обновлений — дело worker, клиент не должен
        знать, что такое команда.

        timeout здесь — сколько Telegram держит соединение. Сокетный таймаут
        обязан быть больше, иначе соединение оборвётся раньше ответа.
        """
        payload: dict = {
            "offset": offset,
            "timeout": timeout,
            "limit": limit,
        }
        if allowed_updates:
            payload["allowed_updates"] = allowed_updates

        # Запас на сокет: long polling ждёт timeout секунд, соединению нужно
        # немного больше, чтобы получить ответ, а не оборваться по таймауту.
        socket_timeout = float(timeout) + 10.0

        data = self._call("getUpdates", payload, timeout=socket_timeout)
        if not data.get("ok"):
            raise TelegramError(
                f"getUpdates вернул ok=false: {data.get('description') or 'без описания'}"
            )
        result = data.get("result") or []
        return result if isinstance(result, list) else []

    def delete_webhook(self) -> bool:
        """Снимает привязанный вебхук.

        Без этого getUpdates вернёт 409 Conflict: Telegram не отдаёт
        обновления через polling, пока к боту привязан вебхук. Вызывается
        один раз на старте и повторно при получении 409.

        drop_pending_updates НЕ передаём намеренно: он стирает накопленную
        очередь сообщений, а модуль мог быть выключен, пока человек писал.
        """
        data = self._call("deleteWebhook", {"drop_pending_updates": False})
        return bool(data.get("ok"))

    def send_with_markup(
        self,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
        to: int | None = None,
    ) -> int:
        """Отправляет сообщение с кнопками и возвращает message_id.

        buttons — список рядов, в каждом ряду пары (подпись, callback_data).
        Формат нужен для подтверждения по Р-13: человек видит сводку и
        нажимает «Да» или «Нет», не набирая команду руками.

        message_id возвращается, потому что по нему потом снимаются кнопки,
        когда план истечёт: нажатие на мёртвую кнопку хуже её отсутствия.
        """
        targets = (int(to),) if to is not None else self.recipients
        chat = targets[0] if targets else 0
        if not chat:
            raise TelegramError("некому слать: список получателей пуст")

        payload: dict = {
            "chat_id": chat,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": caption, "callback_data": data} for caption, data in row]
                    for row in buttons
                ]
            }

        data = self._call("sendMessage", payload)
        if not data.get("ok"):
            raise TelegramError(
                f"sendMessage вернул ok=false: {data.get('description') or 'без описания'}"
            )
        result = data.get("result") or {}
        return int(result.get("message_id") or 0)

    def answer_callback(self, callback_id: str, text: str = "") -> bool:
        """Подтверждает нажатие кнопки.

        Без этого вызова на кнопке в клиенте крутятся «часики», а человек
        думает, что бот завис. text показывается всплывающей подсказкой.
        """
        payload: dict = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        data = self._call("answerCallbackQuery", payload)
        return bool(data.get("ok"))


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Делит сообщение на части, не разрывая HTML-теги и не теряя разметку.

    Лимит считается в единицах UTF-16 (как его считает Telegram), а не в
    символах Python: иначе сообщение из эмодзи проходит проверку len() и
    всё равно отклоняется сервером.

    Делим по строкам; строка, которая не влезает, режется по словам. Если
    граница приходится на открытый тег, он закрывается в конце части и
    открывается заново в начале следующей — иначе Telegram ответит 400 на
    «can't parse entities». Сущности (&amp;) не рвутся, потому что режем по
    границам слов, а слово длиннее лимита (URL) уходит отдельной частью.
    """
    if utf16_len(text) <= limit:
        return [text]

    parts: list[str] = []
    current: list[str] = []
    carry: list[tuple[str, str]] = []  # теги, открытые в прошлой части
    # Признак «в этой части есть настоящий текст, а не только перенесённый
    # тег». Без него часть, состоящая из одного <b>, закрывалась, тег снова
    # переносился в следующую, и place() крутился бесконечно.
    filled = False

    def body_of(items: list[str]) -> str:
        return "\n".join(items)

    def width_of(items: list[str]) -> int:
        """Ширина готовой части: тело плюс закрывающие теги, которые допишут.

        Без закрывающих тегов бюджет был неверным: часть укладывалась ровно
        в лимит, а дописанные </b> и </i> выводили её за 4096, и Telegram
        отклонял сообщение.
        """
        return utf16_len(_close_tags(body_of(items)))

    def add_unit(unit: str) -> None:
        current.append(unit)

    def flush() -> None:
        nonlocal current, carry, filled
        if not current:
            return
        body = body_of(current)
        # Теги, оставшиеся открытыми, переходят в следующую часть.
        carry = _tag_balance(body)
        parts.append(_close_tags(body))
        current, filled = [], False

    def open_carry() -> None:
        """Повторяет в начале новой части открывающие теги предыдущей."""
        nonlocal carry
        if current or not carry:
            return
        prefix = "".join(opening for opening, _ in carry)
        # carry очищается здесь же: тег переносится в часть ровно один раз.
        # Иначе его повторно добавил бы следующий open_carry() после flush(),
        # и часть с одним тегом пересоздавалась бы бесконечно.
        carry = []
        # Если перенос не оставляет места на текст, разметкой жертвуем:
        # иначе прогресса не будет вовсе.
        if width_of([prefix]) >= limit:
            return
        add_unit(prefix)

    def fits(unit: str) -> bool:
        return width_of(current + [unit]) <= limit

    def fit_prefix(unit: str) -> tuple[str, str]:
        """Наибольшая голова куска, которая оставляет часть в пределах лимита.

        Двоичный поиск по длине: ширина части монотонно растёт с числом
        символов, поэтому лишнего перебора нет.
        """
        low, high, best = 0, utf16_len(unit), 0
        while low <= high:
            middle = (low + high) // 2
            head, _ = _slice_utf16(unit, middle)
            if head and width_of(current + [head]) <= limit:
                best = len(head)
                low = middle + 1
            else:
                high = middle - 1
        head, rest = _slice_utf16(unit, best) if best else ("", unit)
        return head, rest

    def place(unit: str) -> None:
        """Кладёт кусок в часть, при необходимости перенося и разрезая его.

        Прогресс гарантирован: на каждом витке либо кусок целиком попадает в
        часть, либо закрывается часть с настоящим текстом, либо кусок
        укорачивается. Счётчик шагов — страховка от будущих правок: лучше
        явная ошибка, чем зависший модуль.
        """
        nonlocal current, filled, carry
        steps = 0
        while True:
            steps += 1
            if steps > _MAX_PLACE_STEPS:
                raise RuntimeError(
                    "split_message: не удалось разложить фрагмент за "
                    f"{_MAX_PLACE_STEPS} шагов (лимит {limit}, длина куска "
                    f"{utf16_len(unit)}) — это ошибка в делении сообщения"
                )

            open_carry()
            if fits(unit):
                add_unit(unit)
                filled = True
                return

            # Кусок не влезает. Если в части есть настоящий текст — закрываем
            # её и пробуем снова в новой части.
            if filled:
                flush()
                continue

            # В части только перенесённый тег (или она пуста), а кусок всё
            # равно не влезает: режем его. Это виток, который реально
            # укорачивает кусок, поэтому цикл конечен.
            head, rest = fit_prefix(unit)
            if not head:
                # Даже один символ не помещается — отказываемся от разметки
                # и начинаем часть с чистого листа.
                if current:
                    current, carry = [], []
                    continue
                # Совсем вырожденный случай (лимит меньше одного символа):
                # кладём кусок как есть, иначе прогресса не будет.
                add_unit(unit)
                filled = True
                return
            add_unit(head)
            filled = True
            if not rest:
                return
            flush()
            unit = rest

    for line in text.split("\n"):
        if utf16_len(line) <= limit:
            place(line)
            continue
        # Строка длиннее лимита: режем её на куски по словам и тегам.
        for chunk in _split_long_line(line, limit):
            place(chunk)

    flush()
    return parts or [""]


def _line_atoms(line: str) -> list[tuple[str, str]]:
    """Делит строку на атомарные куски: (разделитель, кусок).

    HTML-тег — неделимый атом. Иначе строка `<a href="...">` разъезжалась по
    двум частям между `<a` и `href`, получалась порванная разметка, и
    Telegram отклонял такое сообщение целиком (400 «can't parse entities»).
    Разделитель — пробел перед куском или пустая строка: он хранится
    отдельно, чтобы текст части не потерял и не приобрёл пробелы.
    """
    atoms: list[tuple[str, str]] = []
    position = 0

    def add_text(chunk: str, glue: str) -> None:
        words = chunk.split(" ")
        for index, word in enumerate(words):
            if not word:
                continue
            prefix = glue if index == 0 else " "
            atoms.append((prefix, word))

    for match in _TAG_NAME.finditer(line):
        if match.start() > position:
            head = line[position:match.start()]
            add_text(head, "" if not atoms else (" " if head.startswith(" ") else ""))
        atoms.append(("", match.group(0)))
        position = match.end()

    if position < len(line):
        tail = line[position:]
        add_text(tail, "" if not atoms else (" " if tail.startswith(" ") else ""))
    return atoms


def _split_long_line(line: str, limit: int) -> list[str]:
    """Режет одну слишком длинную строку на части, считая в UTF-16.

    Теги остаются целыми, слова не разрываются. Слово длиннее лимита (URL)
    режется принудительно, но по границе символа, а не суррогатной пары.
    """
    chunks: list[str] = []
    buffer = ""
    for glue, piece in _line_atoms(line):
        if not buffer:
            candidate = piece
        else:
            candidate = f"{buffer}{glue or ' '}{piece}"
        if utf16_len(candidate) <= limit:
            buffer = candidate
            continue

        if buffer:
            chunks.append(buffer)
        # Кусить длиннее лимита (URL без пробелов) — режем принудительно.
        while utf16_len(piece) > limit:
            head, piece = _slice_utf16(piece, limit)
            if not head:  # страховка от бесконечного цикла
                break
            chunks.append(head)
        buffer = piece
    if buffer:
        chunks.append(buffer)
    return chunks
