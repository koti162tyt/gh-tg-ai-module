"""Настройки модуля: чтение окружения, проверка значений, маскировка секретов.

Панель передаёт переменные, объявленные в module.yaml. Файл .env модуль не
читает намеренно: токены живут в настройках панели, а не в репозитории.

Все настройки собираются один раз при старте в объект Settings. Дальше по коду
никакого os.getenv нет — иначе опечатку в имени переменной видно только в
момент, когда что-то сломалось.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# Готовые профили провайдеров: имя → (базовый URL, модель по умолчанию).
# Любое из двух значений переопределяется через AI_BASE_URL и AI_MODEL —
# так подключается провайдер, которого здесь нет, если у него OpenAI-совместимый
# /chat/completions.
PROVIDER_PRESETS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "openrouter": ("https://openrouter.ai/api/v1", "openai/gpt-4o-mini"),
    "ollama": ("http://127.0.0.1:11434/v1", "llama3.1"),
}

# События GitHub, которые модуль умеет превращать в уведомление.
SUPPORTED_EVENTS = ("issues", "issue_comment", "pull_request", "release", "push")

# По умолчанию без push: в активном репозитории он забивает ленту.
DEFAULT_EVENTS = "issues, issue_comment, pull_request, release"

LOG_LEVELS = ("debug", "info", "warn")

_TRUE = {"1", "true", "yes", "on", "да"}
_FALSE = {"0", "false", "no", "off", "нет"}


class ConfigError(RuntimeError):
    """Настройка отсутствует или задана неверно.

    Сообщение должно называть переменную и подсказывать, что делать, — панель
    показывает его как причину, по которой модуль не запустился.
    """


# ------------------------------------------------------------------
# Чтение отдельных значений
# ------------------------------------------------------------------

def _text(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _required(name: str, hint: str) -> str:
    value = _text(name)
    if not value:
        raise ConfigError(f"не задана переменная {name} — {hint}")
    return value


def _int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _text(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ConfigError(f"{name} должна быть целым числом, получено {raw!r}") from error
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} не может быть меньше {minimum}, получено {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} не может быть больше {maximum}, получено {value}")
    return value


def _float(name: str, default: float, minimum: float | None = None, maximum: float | None = None) -> float:
    raw = _text(name)
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError as error:
        raise ConfigError(f"{name} должна быть числом, получено {raw!r}") from error
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} не может быть меньше {minimum}, получено {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} не может быть больше {maximum}, получено {value}")
    return value


def _flag(name: str, default: bool) -> bool:
    """Пустая или отсутствующая переменная — это «не задано», а не false.

    Разница важна: AI_FAIL_OPEN по умолчанию true, и незаданная переменная
    не должна молча выключать отправку событий при упавшем провайдере.
    """
    raw = _text(name).lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} должна быть true или false, получено {raw!r}")


def _repo(raw: str) -> str:
    """Приводит ссылку на репозиторий к виду owner/repo.

    Панель — место, где люди вставляют ссылку целиком. Принимаем и её, и
    git-адрес, чтобы не заставлять вручную вырезать хвосты.
    """
    value = raw.strip()
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
    if value.endswith(".git"):
        value = value[:-4]
    value = value.strip("/")

    parts = value.split("/")
    if len(parts) != 2 or not all(part.strip() for part in parts):
        raise ConfigError(
            f"GITHUB_REPO должна быть в виде owner/repo (например, octocat/hello-world), "
            f"получено {raw!r}"
        )
    return "/".join(part.strip() for part in parts)


def _events(raw: str) -> tuple[str, ...]:
    """Разбирает список событий: запятые или точки с запятой, регистр не важен."""
    names: list[str] = []
    for chunk in raw.replace(";", ",").split(","):
        name = chunk.strip().lower().replace("-", "_")
        if not name:
            continue
        if name not in SUPPORTED_EVENTS:
            raise ConfigError(
                f"GITHUB_EVENTS: неизвестное событие {name!r}; "
                f"допустимы: {', '.join(SUPPORTED_EVENTS)}"
            )
        if name not in names:
            names.append(name)
    return tuple(names) or tuple(part.strip() for part in DEFAULT_EVENTS.split(","))


# ------------------------------------------------------------------
# Маскировка
# ------------------------------------------------------------------

def mask_secret(value: str | None) -> str:
    """Секрет в логе должен оставаться узнаваемым, но бесполезным для чужого."""
    if not value:
        return "—"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}…{value[-4:]} ({len(value)} симв.)"


# ------------------------------------------------------------------
# Итоговый объект настроек
# ------------------------------------------------------------------

@dataclass
class Settings:
    """Все настройки одного запуска."""

    root: Path
    state_path: Path

    # Telegram
    telegram_token: str
    telegram_chat_id: str
    telegram_api_url: str

    # GitHub
    github_token: str
    github_repo: str
    github_api_url: str
    github_events: tuple[str, ...]
    github_send_history: bool
    github_fetch_limit: int

    # Провайдер нейросети
    ai_provider: str
    ai_key: str
    ai_base_url: str
    ai_model: str
    ai_temperature: float
    ai_max_tokens: int
    ai_timeout: float
    ai_language: str
    ai_fail_open: bool

    # Поведение модуля
    poll_seconds: float
    log_level: str

    @classmethod
    def from_env(cls, root: Path) -> "Settings":
        """Собирает настройки и падает с понятной ошибкой на первом же пропуске."""
        provider = (_text("AI_PROVIDER") or "openai").lower()
        preset_url, preset_model = PROVIDER_PRESETS.get(provider, ("", ""))

        base_url = _text("AI_BASE_URL") or preset_url
        if not base_url:
            raise ConfigError(
                f"неизвестный провайдер AI_PROVIDER={provider!r} — задай AI_BASE_URL "
                f"с адресом OpenAI-совместимого API или выбери один из: "
                f"{', '.join(PROVIDER_PRESETS)}"
            )

        # Обязательные переменные проверяем первыми и в порядке, в котором о
        # них спрашивают при настройке: так при пустом окружении панель скажет
        # про токен Telegram, а не про ключ модели.
        telegram_token = _required(
            "TELEGRAM_BOT_TOKEN", "токен бота от @BotFather, он же нужен для getMe"
        )
        telegram_chat_id = _required(
            "TELEGRAM_CHAT_ID", "id канала или группы, куда слать уведомления (например, -1001234567890)"
        )
        github_token = _required("GITHUB_TOKEN", "personal access token с доступом к репозиторию")
        github_repo = _repo(_required("GITHUB_REPO", "репозиторий в виде owner/repo"))

        # Для локальной модели ключ не нужен: сервер принимает запросы без него.
        ai_key = _text("AI_API_KEY")
        if not ai_key and provider != "ollama":
            raise ConfigError(
                "не задана переменная AI_API_KEY — ключ провайдера нейросети "
                "(для локальной модели Ollama ключ не нужен)"
            )

        log_level = (_text("LOG_LEVEL") or "info").lower()
        if log_level == "warning":
            log_level = "warn"
        if log_level not in LOG_LEVELS:
            raise ConfigError(
                f"LOG_LEVEL должна быть одной из: {', '.join(LOG_LEVELS)}, получено {log_level!r}"
            )

        return cls(
            root=root,
            state_path=root / "data" / "state.json",
            telegram_token=telegram_token,
            telegram_chat_id=telegram_chat_id,
            telegram_api_url=(_text("TELEGRAM_API_URL") or "https://api.telegram.org").rstrip("/"),
            github_token=github_token,
            github_repo=github_repo,
            github_api_url=(_text("GITHUB_API_URL") or "https://api.github.com").rstrip("/"),
            github_events=_events(_text("GITHUB_EVENTS") or DEFAULT_EVENTS),
            github_send_history=_flag("GITHUB_SEND_HISTORY", False),
            github_fetch_limit=_int("GITHUB_FETCH_LIMIT", 30, minimum=1, maximum=100),
            ai_provider=provider,
            ai_key=ai_key,
            ai_base_url=base_url.rstrip("/"),
            ai_model=_text("AI_MODEL") or preset_model,
            ai_temperature=_float("AI_TEMPERATURE", 0.3, minimum=0.0, maximum=2.0),
            ai_max_tokens=_int("AI_MAX_TOKENS", 400, minimum=32, maximum=4000),
            ai_timeout=_float("AI_TIMEOUT", 45.0, minimum=5.0, maximum=300.0),
            ai_language=_text("AI_LANGUAGE") or "ru",
            ai_fail_open=_flag("AI_FAIL_OPEN", True),
            poll_seconds=_float("POLL_SECONDS", 60.0, minimum=10.0, maximum=3600.0),
            log_level=log_level,
        )

    # ---------- служебное ----------

    def ensure_dirs(self) -> None:
        """Каталог данных создаём заранее: иначе первое сохранение упадёт."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def masked(self) -> list[tuple[str, str]]:
        """Пары «настройка → значение» для стартового лога, без секретов."""
        return [
            ("репозиторий", self.github_repo),
            ("события", ", ".join(self.github_events)),
            ("чат", self.telegram_chat_id),
            ("провайдер", self.ai_provider),
            ("модель", self.ai_model or "по умолчанию"),
            ("адрес API", self.ai_base_url),
            ("интервал опроса", f"{self.poll_seconds:g} с"),
            ("GITHUB_TOKEN", mask_secret(self.github_token)),
            ("TELEGRAM_BOT_TOKEN", mask_secret(self.telegram_token)),
            ("AI_API_KEY", mask_secret(self.ai_key)),
        ]
