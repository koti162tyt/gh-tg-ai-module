"""Минимальный HTTP-клиент на стандартной библиотеке.

Модуль обходится без сторонних пакетов: раннер ставит requirements.txt в
отдельный каталог через pip --target, и каждая лишняя зависимость — это ещё
одна причина, по которой модуль не запустится на чистой машине.

Все запросы идут через request_json: единая обработка таймаутов, повторов на
429/5xx и внятных текстов ошибок вместо голого traceback.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT = 30.0

# Эти коды означают «сервис просит подождать», а не «запрос неверный».
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 3

# 429 — «провайдер перегружен / лимит запросов»: это временно, и ждать
# стоит дольше. Поэтому на 429 попыток больше — 15, как и шагов
# инструментов. Без Retry-After пауза растёт до 5 секунд, с заголовком
# сервера — до 30 секунд; 15 попыток укладываются примерно в минуту.
RETRY_429_ATTEMPTS = 15
RETRY_429_DEFAULT_CAP = 5.0
RETRY_429_HEADER_CAP = 30.0

# Сон вынесен в переменную: тесты подменяют его на пустую функцию, чтобы
# 15 пауз не растягивали прогон, а production спит как обычно.
_sleep = time.sleep

# Повторять имеет смысл только идемпотентные запросы. POST в Telegram
# (sendMessage) повторить безопасно нельзя: он может отправить сообщение
# дважды. Такие запросы делаются один раз, а повтором занимается следующий
# тик worker.
#
# Но есть POST, которые повторять БЕЗОПАСНО и нужно: chat/completions у
# провайдера, который ответил «capacity exhausted». Провайдер не начал
# работу, значит повтор ничего не спишет второй раз. Такой вызов помечается
# явно флагом retry_safe — по умолчанию POST по-прежнему не повторяется,
# чтобы случайно не отправить сообщение дважды.
IDEMPOTENT_METHODS = ("GET", "HEAD", "OPTIONS")

# Токен бота живёт прямо в пути URL: api.telegram.org/bot<token>/sendMessage.
# Тот же URL попадает в текст HttpError, а оттуда — в лог панели. Поэтому
# перед показом адрес обезличивается: токен в логе бесполезен для чужого,
# но остаётся видно, к какому хосту и методу шёл запрос.
_BOT_TOKEN_IN_PATH = re.compile(r"(/bot)[^/?#]+", re.IGNORECASE)
_SECRET_QUERY = re.compile(
    r"((?:^|[?&])(?:token|access_token|api_key|apikey|key|secret)=)[^&]*",
    re.IGNORECASE,
)


def redact_url(url: str) -> str:
    """Убирает секреты из адреса, чтобы он был безопасен для лога."""
    cleaned = _BOT_TOKEN_IN_PATH.sub(r"\1***", url or "")
    return _SECRET_QUERY.sub(r"\g<1>***", cleaned)


class HttpError(RuntimeError):
    """Сервис ответил ошибкой или сеть недоступна.

    status == 0 означает, что ответа не было вовсе (таймаут, обрыв, DNS)
    либо ответ пришёл, но разобрать его не удалось.

    retry_after — сколько секунд просил подождать сервер (заголовок
    Retry-After), либо None. Без него вызывающий код не может отличить
    «подожди 30 секунд» от «подожди сколько получится».
    """

    def __init__(
        self,
        url: str,
        status: int,
        body: str,
        retry_after: float | None = None,
    ) -> None:
        self.url = redact_url(url)
        self.status = status
        self.body = body
        self.retry_after = retry_after
        short = " ".join(body.strip().split())[:300]
        if status:
            message = f"HTTP {status} от {self.url}: {short}"
        else:
            message = f"нет ответа от {self.url}: {short}"
        super().__init__(message)


def _retry_delay(error: urllib.error.HTTPError, attempt: int) -> float:
    """Пауза перед повтором: сервер может сам сказать, сколько ждать."""
    header = error.headers.get("Retry-After") if error.headers else None
    if header:
        try:
            return min(RETRY_429_HEADER_CAP, max(1.0, float(header)))
        except ValueError:
            pass
    return min(RETRY_429_DEFAULT_CAP, 1.5 * (attempt + 1))


def _retry_after_header(error: urllib.error.HTTPError) -> float | None:
    """Достаёт Retry-After из ответа, даже если повторять запрос нельзя.

    Значение уходит в HttpError: при 429 именно оно говорит, сколько ждать
    до следующей попытки, а без него остаётся только гадать.
    """
    header = error.headers.get("Retry-After") if error.headers else None
    if not header:
        return None
    try:
        return max(0.0, float(header))
    except ValueError:
        return None


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, object] | None = None,
    payload: object | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    raw: bool = False,
    retry_safe: bool = False,
):
    """Выполняет запрос и возвращает разобранный JSON (или текст при raw=True).

    Повторяются идемпотентные методы (GET/HEAD/OPTIONS) на 429/5xx.
    POST выполняется ровно один раз: повтор sendMessage отправил бы
    сообщение дважды, а повтор chat/completions списал бы токены дважды.
    Не помеченное событие worker отправит следующим тиком — это и есть
    безопасный повтор.

    Args:
        method: GET, POST, PATCH или DELETE.
        url: полный адрес; параметры из params добавляются к строке запроса.
        headers: заголовки; Content-Type и User-Agent подставляются сами.
        params: параметры запроса; None-значения отбрасываются.
        payload: тело запроса, сериализуется в JSON.
        timeout: таймаут сокета в секундах.
        raw: вернуть текст ответа вместо разбора JSON (нужно для проверок).

    Raises:
        HttpError: на любой HTTP-ошибке, обрыве сети или не-JSON ответе.
    """
    if params:
        query = urllib.parse.urlencode(
            {key: value for key, value in params.items() if value is not None}
        )
        if query:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}{query}"

    body = None
    request_headers = dict(headers or {})
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")

    request_headers.setdefault("Accept", "application/json")
    request_headers.setdefault("User-Agent", "gh-tg-ai-module/1.0")

    last_error: HttpError | None = None
    repeatable = (
        method.upper() in IDEMPOTENT_METHODS
        or (retry_safe and method.upper() == "POST")
    )
    base_limit = MAX_ATTEMPTS if repeatable else 1
    attempt_limit = base_limit
    attempt = 0
    while attempt < attempt_limit:
        request = urllib.request.Request(
            url, data=body, headers=request_headers, method=method.upper()
        )
        attempt += 1
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8", errors="replace")
                if raw:
                    return text
                # Пустое тело — это не ошибка: DELETE и часть методов GitHub
                # отвечают 204 без содержимого.
                if not text.strip():
                    return {}
                try:
                    return json.loads(text)
                except json.JSONDecodeError as error:
                    # 200 с не-JSON — типичный ответ прокси, captive portal
                    # или страницы ошибки вместо API. Без этой ветки наружу
                    # улетал бы JSONDecodeError мимо всех except HttpError,
                    # и модуль падал бы с голым traceback.
                    raise HttpError(
                        url,
                        response.status or 200,
                        f"ответ не является JSON: {text[:200]}",
                    ) from error
        except urllib.error.HTTPError as error:
            # Тело читается ровно один раз: повторный read() вернул бы пустую
            # строку, и настоящая причина ошибки потерялась бы.
            text = error.read().decode("utf-8", errors="replace")
            last_error = HttpError(
                url, error.code, text, _retry_after_header(error)
            )
            # 429 — «перегружен/лимит»: ждём дольше и пробуем до 15 раз.
            # 5xx — обычный сбой: остаётся 3 попытки.
            if error.code == 429 and repeatable:
                attempt_limit = RETRY_429_ATTEMPTS
            if (
                error.code in RETRY_STATUSES
                and attempt < attempt_limit
            ):
                _sleep(_retry_delay(error, attempt - 1))
                continue
            raise last_error from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = HttpError(url, 0, str(error))
            if attempt < attempt_limit:
                _sleep(1.5 * attempt)
                continue
            raise last_error from error

    raise last_error or HttpError(url, 0, "запрос не выполнен")
