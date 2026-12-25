"""
Клиент хранилища collibri-storage для соседних модулей Collibri.

Не требует зависимостей (только стандартная библиотека) и работает через
шину панели (`link.py`). Модулю-потребителю достаточно скопировать этот
файл к себе рядом с `link.py`.

    from link import Link
    from storage_client import StorageClient

    storage = StorageClient(Link(), prefix="ozernik")

    # выгрузить файл: путь получится ozernik/backups/backup.zip
    storage.upload("backups/backup.zip", data, message="backup ozernik")

    # забрать обратно (байты, sha256 уже проверен)
    data = storage.download("backups/backup.zip")

    # список файлов под префиксом модуля
    for item in storage.files("backups/"):
        print(item["path"], item["size"])

    # удалить
    storage.delete("backups/backup.zip")

Префикс (`prefix`) — необязательный: если задан, все пути методов идут
относительно него. Без префикса работает с полным путём в репозитории.

Ошибки — исключение `StorageClientError` с понятным текстом: недоступность
шины, отказ хранилища (нет доступа, нет файла, слишком большой файл).
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any

# Сколько ждать хранилище по умолчанию: выгрузка архива может быть долгой.
DEFAULT_TIMEOUT = 120.0


class StorageClientError(RuntimeError):
    """Хранилище вернуло ошибку или недоступно."""


class StorageClient:
    """Клиент модуля-хранилища (`collibri-storage`)."""

    module_key = "collibri-storage"

    def __init__(
        self,
        link,
        module_key: str | None = None,
        prefix: str = "",
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.link = link
        if module_key:
            self.module_key = module_key
        self.prefix = (prefix or "").strip("/")
        self.timeout = timeout

    # ---------- служебное ----------

    def path(self, path: str) -> str:
        """Полный путь в репозитории с учётом префикса модуля.

        Если путь уже начинается с префикса (например, пришёл из files()),
        второй раз его не добавляем.
        """
        clean = (path or "").lstrip("/")
        if self.prefix:
            if clean == self.prefix or clean.startswith(self.prefix + "/"):
                return clean
            return f"{self.prefix}/{clean}" if clean else self.prefix
        return clean

    def _call(self, path: str, method: str = "GET", body: Any = None,
              timeout: float | None = None) -> dict:
        try:
            response = self.link.call(
                self.module_key,
                path,
                method=method,
                body=body,
                timeout=timeout or self.timeout,
            )
        except Exception as e:  # noqa: BLE001
            raise StorageClientError(f"шина недоступна: {type(e).__name__}: {e}") from e

        try:
            payload = response.json()
        except Exception as e:  # noqa: BLE001
            raise StorageClientError(
                f"хранилище вернуло не JSON (код {response.status}): "
                f"{response.text()[:200]}"
            ) from e

        if not response.ok():
            error = payload.get("error") if isinstance(payload, dict) else None
            raise StorageClientError(str(error or f"код {response.status}"))

        if not isinstance(payload, dict):
            raise StorageClientError("хранилище вернуло неожиданный ответ")

        return payload

    # ---------- операции ----------

    def health(self) -> dict:
        """Состояние хранилища: backend, repo, token_set."""
        return self._call("/health")

    def stats(self) -> dict:
        """Счётчики хранилища."""
        return self._call("/stats")

    def upload(
        self,
        path: str,
        content: bytes,
        *,
        message: str | None = None,
        sha256: str | None = None,
    ) -> dict:
        """Кладёт файл. Возвращает {path, size, sha, sha256}."""
        full = self.path(path)
        if not isinstance(content, (bytes, bytearray)):
            raise StorageClientError("content должен быть bytes")

        data = bytes(content)
        digest = sha256 or hashlib.sha256(data).hexdigest()

        return self._call("/upload", "POST", {
            "path": full,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "sha256": digest,
            "message": message or f"put {full}",
        })

    def download(self, path: str) -> bytes:
        """Скачивает файл и проверяет sha256. Возвращает байты."""
        info = self.download_info(path)
        data = base64.b64decode(info.get("content_b64") or "")

        expected = info.get("sha256")
        if expected and hashlib.sha256(data).hexdigest() != expected:
            raise StorageClientError("sha256 не совпал: файл повреждён при передаче")

        return data

    def download_info(self, path: str) -> dict:
        """Скачивает файл и возвращает ответ целиком: content_b64, size, sha256, sha."""
        full = self.path(path)
        return self._call("/download?path=" + _quote(full))

    def metadata(self, path: str) -> dict:
        """Метаданные файла: size, sha, sha256."""
        full = self.path(path)
        return self._call("/metadata?path=" + _quote(full))

    def files(self, prefix: str = "") -> list[dict]:
        """Список файлов под префиксом модуля (или под явно заданным префиксом)."""
        full = self.path(prefix) if prefix else self.prefix
        query = "/list"
        if full:
            query += "?prefix=" + _quote(full.rstrip("/") + "/")
        payload = self._call(query)
        return payload.get("files") or []

    def delete(self, path: str) -> bool:
        """Удаляет файл."""
        full = self.path(path)
        payload = self._call("/delete?path=" + _quote(full), method="DELETE")
        return bool(payload.get("deleted"))


def _quote(value: str) -> str:
    """Кодирует значение для query-строки (кириллица и слэши)."""
    from urllib.parse import quote

    return quote(value, safe="")
