"""
Клиент шины для модулей.

Лежит в папке модуля и не требует зависимостей: только стандартная
библиотека. Модулю достаточно скопировать этот файл к себе.

Смысл: модуль не знает, где живут соседи и на каких у них портах. Он
спрашивает панель, а панель переправляет вызов. Все обращения идут по
внутреннему токену, который ядро само кладёт в окружение модуля.

Использование:

    from link import Link

    link = Link()

    # 1. Кто есть рядом
    for peer in link.peers():
        print(peer["key"], peer["state"])

    # 2. Вызвать соседа
    answer = link.call("other-module", "/stats", method="GET")
    print(answer.json())

    # 3. Сообщить о событии
    link.publish("order.created", {"id": 42})

    # 4. Принять события
    result = link.events(since=0, topics=["order.created"])
    for event in result["events"]:
        print(event["payload"])
    cursor = result["cursor"]        # запомнить для следующего раза

    # 5. Общее состояние
    link.state_put("shared", "version", 3)
    print(link.state_get("shared", "version"))

Если панель недоступна (модуль запущен автономно), методы возвращают
ошибку в виде LinkUnavailable, а не падают насмерть.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

# Сколько ждать ответа панели по умолчанию.
DEFAULT_TIMEOUT = 20.0


class LinkUnavailable(RuntimeError):
    """Шина недоступна: нет адреса, токена или панель не отвечает."""


class LinkError(RuntimeError):
    """Панель ответила ошибкой."""


class Response:
    """Ответ на вызов соседнего модуля."""

    __slots__ = ("status", "body", "headers")

    def __init__(self, status: int, body: bytes, headers: dict) -> None:
        self.status = status
        self.body = body
        self.headers = headers

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def __repr__(self) -> str:
        return f"<Response {self.status} {len(self.body)}B>"


class Link:
    """Клиент шины панели."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        module_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.base_url = (base_url or os.getenv("PANEL_URL") or "").rstrip("/")
        self.token = token or (os.getenv("PANEL_INTERNAL_TOKEN") or "")
        self.module_key = module_key or (os.getenv("PANEL_MODULE_KEY") or "")
        self.timeout = timeout

    # ---------- служебное ----------

    @property
    def available(self) -> bool:
        """Есть ли адрес и токен: без них шина недоступна."""
        return bool(self.base_url and self.token)

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float | None = None,
    ) -> Response:
        if not self.available:
            raise LinkUnavailable(
                "шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN. "
                "Похоже, модуль запущен не под панелью."
            )

        url = f"{self.base_url}{path}"
        data = None
        headers = {
            "X-Panel-Token": self.token,
            "Accept": "application/json",
        }
        if self.module_key:
            # Панель увидит в логе, кто именно вызвал соседа.
            headers["X-Panel-Module"] = self.module_key

        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=data, headers=headers, method=method)

        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as r:
                return Response(r.status, r.read(), dict(r.headers))
        except urllib.error.HTTPError as e:
            # Ошибку панели отдаём как ответ: вызывающему полезен код и текст.
            return Response(e.code, e.read(), dict(e.headers or {}))
        except urllib.error.URLError as e:
            raise LinkUnavailable(f"панель недоступна: {e.reason}") from e
        except OSError as e:
            raise LinkUnavailable(f"панель недоступна: {e}") from e

    def _json(self, method: str, path: str, body: Any = None) -> Any:
        response = self._request(method, path, body)
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise LinkError(
                f"панель вернула не JSON (код {response.status}): {response.text()[:200]}"
            ) from None

        if not response.ok():
            error = payload.get("error") if isinstance(payload, dict) else None
            raise LinkError(str(error or f"код {response.status}"))

        return payload

    # ---------- 1. обнаружение ----------

    def peers(self) -> list[dict]:
        """Список модулей: ключ, имя, состояние, есть ли веб."""
        payload = self._json("GET", "/link/peers")
        return payload.get("peers") or []

    def find(self, key: str) -> dict | None:
        """Один сосед по ключу или None."""
        for peer in self.peers():
            if peer.get("key") == key:
                return peer
        return None

    # ---------- 2. вызовы ----------

    def call(
        self,
        key: str,
        path: str = "/",
        method: str = "GET",
        body: Any = None,
        timeout: float | None = None,
    ) -> Response:
        """Вызывает HTTP-путь соседнего модуля через панель.

        Панель переправляет запрос на локальный порт модуля key.
        Возвращает Response: проверяй .ok() и читай .json() / .text().
        """
        clean = "/" + (path or "").lstrip("/")
        return self._request(method, f"/link/call/{key}{clean}", body, timeout)

    # ---------- 3. события ----------

    def publish(self, topic: str, payload: Any = None) -> dict:
        """Публикует событие. Возвращает опубликованное."""
        result = self._json(
            "POST",
            "/link/events",
            {"topic": topic, "payload": payload},
        )
        return result.get("published") or {}

    def events(
        self,
        since: int = 0,
        topics: list[str] | None = None,
        limit: int = 100,
    ) -> dict:
        """События новее курсора.

        Возвращает {"events": [...], "cursor": N, "newest": N,
        "dropped": bool}. Курсор нужно сохранить и передать в следующий
        раз: по нему шина понимает, что уже отдано.
        """
        query = [f"since={int(since)}", f"limit={int(limit)}"]
        if topics:
            query.append("topics=" + ",".join(topics))
        return self._json("GET", "/link/events?" + "&".join(query))

    # ---------- 4. общее состояние ----------

    def state_get(self, namespace: str, key: str | None = None) -> Any:
        """Читает значение или весь неймспейс."""
        path = f"/link/state/{namespace}"
        if key is not None:
            path += f"/{key}"
        payload = self._json("GET", path)
        return payload.get("value")

    def state_put(self, namespace: str, key: str, value: Any) -> dict:
        """Пишет значение в общее состояние."""
        return self._json("PUT", f"/link/state/{namespace}/{key}", {"value": value})

    def state_delete(self, namespace: str, key: str | None = None) -> bool:
        """Удаляет ключ или неймспейс."""
        path = f"/link/state/{namespace}"
        if key is not None:
            path += f"/{key}"
        response = self._request("DELETE", path)
        return response.ok()

    def summary(self) -> dict:
        """Сводка шины: события и неймспейсы состояния."""
        return self._json("GET", "/link/summary")
