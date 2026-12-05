"""Минимальный HTTP-клиент на стандартной библиотеке.

Модуль обходится без сторонних пакетов: раннер ставит requirements.txt в
отдельный каталог через pip --target, и каждая лишняя зависимость — это ещё
одна причина, по которой модуль не запустится на чистой машине.

Все запросы идут через request_json: единая обработка таймаутов, повторов на
429/5xx и внятных текстов ошибок вместо голого traceback.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_TIMEOUT = 30.0

# Эти коды означают «сервис просит подождать», а не «запрос неверный».
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_ATTEMPTS = 3


class HttpError(RuntimeError):
    """Сервис ответил ошибкой или сеть недоступна.

    status == 0 означает, что ответа не было вовсе (таймаут, обрыв, DNS).
    """

    def __init__(self, url: str, status: int, body: str) -> None:
        self.url = url
        self.status = status
        self.body = body
        short = " ".join(body.strip().split())[:300]
        if status:
            message = f"HTTP {status} от {url}: {short}"
        else:
            message = f"нет ответа от {url}: {short}"
        super().__init__(message)


def _retry_delay(error: urllib.error.HTTPError, attempt: int) -> float:
    """Пауза перед повтором: сервер может сам сказать, сколько ждать."""
    header = error.headers.get("Retry-After") if error.headers else None
    if header:
        try:
            return min(30.0, max(1.0, float(header)))
        except ValueError:
            pass
    return 1.5 * (attempt + 1)


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, object] | None = None,
    payload: object | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    raw: bool = False,
):
    """Выполняет запрос и возвращает разобранный JSON (или текст при raw=True).

    Args:
        method: GET, POST, PATCH или DELETE.
        url: полный адрес; параметры из params добавляются к строке запроса.
        headers: заголовки; Content-Type и User-Agent подставляются сами.
        params: параметры запроса; None-значения отбрасываются.
        payload: тело запроса, сериализуется в JSON.
        timeout: таймаут сокета в секундах.
        raw: вернуть текст ответа вместо разбора JSON (нужно для проверок).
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
    for attempt in range(MAX_ATTEMPTS):
        request = urllib.request.Request(
            url, data=body, headers=request_headers, method=method.upper()
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8", errors="replace")
                return text if raw else json.loads(text or "{}")
        except urllib.error.HTTPError as error:
            text = error.read().decode("utf-8", errors="replace")
            last_error = HttpError(url, error.code, text)
            if error.code in RETRY_STATUSES and attempt + 1 < MAX_ATTEMPTS:
                time.sleep(_retry_delay(error, attempt))
                continue
            raise last_error from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = HttpError(url, 0, str(error))
            if attempt + 1 < MAX_ATTEMPTS:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise last_error from error

    raise last_error or HttpError(url, 0, "запрос не выполнен")
