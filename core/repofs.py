"""Виртуальная файловая система поверх GitHub: ls, cd, cat, pwd.

ИИ ходит по репозиториям как по обычной файловой системе:

    /                      корень — владельцы (сейчас один: 0)
    /0                     владелец
    /0/repo                список репозиториев
    /0/repo/<name>         корень репозитория
    /0/repo/<name>/core    каталог внутри репозитория
    /0/repo/<name>/README.md  файл

Путь /0 — это основной владелец (его логин знает GitHub-клиент). Имена
репозиториев — только те, что модуль опрашивает (из настроек или найденные
автообнаружением): чужой репозиторий в ФС не появится.

Всё это чтение: ни одна операция не меняет репозиторий, поэтому
подтверждения не требуются (как и говорит таблица автономии в
architecture.md). Записи в ФС нет намеренно — для них есть отдельные
методы core/github.py, и они проходят через шлюз проверок.
"""

from __future__ import annotations

import base64
import binascii

# Сколько символов отдаём модели за одно чтение. Модель и так получает ответ
# ограниченным max_tokens; длинное содержимое только съедает контекст.
MAX_READ_CHARS = 8000
# Сколько записей показываем в листинге: на больших репозиториях список
# целиком бессмысленен и занимает весь промпт.
MAX_LIST_ENTRIES = 200
# Сколько строк файла показываем в одном cat, по умолчанию.
MAX_CAT_LINES = 200

# Файлы больше этого размера contents не отдаёт в base64 (пустое content),
# их читаем через git blobs. 1 МБ — предел contents API.
CONTENTS_SIZE_LIMIT = 1_000_000

# Примерно столько символов правок модель может накопить за разговор до
# публикации. Файл на 50 КБ целиком в контексте бессмысленен: модель его не
# удержит, а токены съест весь ответ.
MAX_DRAFT_CHARS = 60_000
# Сколько файлов можно менять за одну задачу. Больше — это уже не правка,
# а переписывание проекта; такое лучше делать осознанно и по частям.
MAX_DRAFT_FILES = 20


class FsError(RuntimeError):
    """Ошибка в виртуальной файловой системе: понятный текст для модели."""


class RepoFS:
    """Файловая система поверх GitHub, только чтение."""

    def __init__(self, github, repos) -> None:
        self.github = github
        # repos может быть списком или callable (автообнаружение меняет
        # список после создания ФС). Всегда берём актуальное.
        self._repos = repos
        self._branches: dict[str, str] = {}

    # ---------- служебное ----------

    @property
    def repos(self) -> list[str]:
        value = self._repos() if callable(self._repos) else self._repos
        return list(value or [])

    def _branch(self, repo: str) -> str:
        """Default-ветка репозитория, кэшируется на время жизни ФС."""
        if repo not in self._branches:
            try:
                data = self.github._get(f"/repos/{repo}")
                branch = str(data.get("default_branch") or "main")
            except Exception:
                branch = "main"
            self._branches[repo] = branch
        return self._branches[repo]

    @staticmethod
    def _split(path: str, cwd: str) -> list[str]:
        """Нормализует путь (относительный от cwd) без выхода за корень."""
        raw = (path or "").strip()
        if not raw:
            raw = cwd
        if not raw.startswith("/"):
            raw = cwd.rstrip("/") + "/" + raw

        parts: list[str] = []
        for piece in raw.split("/"):
            piece = piece.strip()
            if piece in ("", "."):
                continue
            if piece == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(piece)
        return parts

    @staticmethod
    def _join(parts: list[str]) -> str:
        return "/" + "/".join(parts) if parts else "/"

    def _repo_of(self, parts: list[str]) -> tuple[str, list[str]]:
        """Разбирает /0/repo/<name>/... Возвращает (repo, остаток пути)."""
        if not parts:
            raise FsError("это /, а не репозиторий. Список: ls /0/repo")
        if parts[0] != "0":
            raise FsError(
                f"неизвестный владелец {parts[0]!r}. Существует только /0 — "
                "основной владелец. Список: ls /"
            )
        if len(parts) < 2 or parts[1] != "repo":
            raise FsError("ожидается /0/repo — список репозиториев")
        if len(parts) < 3:
            raise FsError("не указан репозиторий. Список: ls /0/repo")
        repo_name = parts[2]
        matches = [r for r in self.repos if r == repo_name or r.split("/")[-1] == repo_name]
        if not matches:
            available = ", ".join(self.repos) or "(список пуст)"
            raise FsError(
                f"репозиторий {repo_name!r} не найден в списке. Доступны: {available}"
            )
        return matches[0], parts[3:]

    # ---------- листинг ----------

    def ls(self, path: str = "", cwd: str = "/0/repo") -> str:
        """Показывает содержимое каталога или репозитория."""
        parts = self._split(path, cwd)

        if not parts:
            return "0/  — основной владелец (koti162tyt)"
        if parts == ["0"]:
            return "repo/  — репозитории"
        if parts == ["0", "repo"]:
            repos = self.repos
            if not repos:
                return "(репозиториев нет)"
            lines = ["./", "../"] + [f"{r.split('/')[-1]}/  ({r})" for r in repos]
            return "\n".join(lines)

        repo, sub = self._repo_of(parts)
        branch = self._branch(repo)
        target = "/".join(sub)
        try:
            data = self.github._get(
                f"/repos/{repo}/contents/{target}" if target else f"/repos/{repo}/contents",
                {"ref": branch},
            )
        except Exception as error:
            raise FsError(f"не удалось прочитать {self._join(parts)}: {error}") from error

        if isinstance(data, dict):
            # Это файл, а не каталог.
            size = data.get("size") or 0
            return f"{data.get('name', target)} — файл, {size} байт"
        if not isinstance(data, list):
            return "(пусто)"

        entries = []
        for item in data[:MAX_LIST_ENTRIES]:
            name = item.get("name", "?")
            if item.get("type") == "dir":
                entries.append(f"{name}/")
            else:
                entries.append(f"{name}  ({item.get('size', 0)} байт)")
        if len(data) > MAX_LIST_ENTRIES:
            entries.append(f"… и ещё {len(data) - MAX_LIST_ENTRIES} (листинг обрезан)")

        header = f"{self._join(parts)} (ветка {branch}):"
        return header + "\n" + ("\n".join(entries) if entries else "(пусто)")

    # ---------- чтение файла ----------

    def cat(self, path: str, cwd: str = "/0/repo", offset: int = 1, limit: int = MAX_CAT_LINES) -> str:
        """Читает файл и возвращает строки с номерами."""
        parts = self._split(path, cwd)
        repo, sub = self._repo_of(parts)
        if not sub:
            raise FsError("это корень репозитория, а не файл. Список: ls")
        branch = self._branch(repo)
        target = "/".join(sub)

        try:
            data = self.github._get(
                f"/repos/{repo}/contents/{target}", {"ref": branch}
            )
        except Exception as error:
            raise FsError(f"не удалось прочитать {self._join(parts)}: {error}") from error

        if isinstance(data, list):
            raise FsError(f"{self._join(parts)} — это каталог. Читать можно только файлы.")

        size = int(data.get("size") or 0)
        content_b64 = data.get("content") or ""
        if size > CONTENTS_SIZE_LIMIT or not content_b64:
            # contents не отдаёт большие файлы. Идём через git blobs по sha.
            sha = data.get("sha")
            if not sha:
                raise FsError(f"файл {target} слишком большой и без sha — не прочитать")
            try:
                blob = self.github._get(f"/repos/{repo}/git/blobs/{sha}")
                content_b64 = blob.get("content") or ""
            except Exception as error:
                raise FsError(f"не удалось прочитать блоб {target}: {error}") from error

        try:
            raw = base64.b64decode(content_b64.replace("\n", ""), validate=False)
        except (binascii.Error, ValueError) as error:
            raise FsError(f"содержимое {target} не декодируется: {error}") from error

        if b"\x00" in raw:
            return f"{self._join(parts)} — бинарный файл ({size} байт), текстом не читается"

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")

        lines = text.splitlines()
        start = max(1, int(offset or 1))
        end = min(len(lines), start - 1 + max(1, int(limit or MAX_CAT_LINES)))
        chosen = lines[start - 1:end]
        if not chosen:
            return f"{self._join(parts)}: строк нет (в файле {len(lines)})"

        width = len(str(end))
        body = "\n".join(f"{n:>{width + 1}}: {line}" for n, line in enumerate(chosen, start))
        head = f"{self._join(parts)} (ветка {branch}, строки {start}–{end} из {len(lines)}):\n"
        result = head + body
        if len(result) > MAX_READ_CHARS:
            result = result[:MAX_READ_CHARS] + "\n… (обрезано; укажи offset/limit, чтобы прочитать дальше)"
        return result

    # ---------- переходы ----------

    def cd(self, path: str, cwd: str = "/0/repo") -> str:
        """Смена каталога. Возвращает новый cwd."""
        parts = self._split(path, cwd)
        if not parts or parts == ["0"] or parts == ["0", "repo"]:
            return self._join(parts)

        repo, sub = self._repo_of(parts)
        if not sub:
            # Проверяем, что репозиторий доступен.
            return self._join(parts)

        branch = self._branch(repo)
        target = "/".join(sub)
        try:
            data = self.github._get(
                f"/repos/{repo}/contents/{target}", {"ref": branch}
            )
        except Exception as error:
            raise FsError(f"каталога {self._join(parts)} нет: {error}") from error
        if not isinstance(data, list):
            raise FsError(f"{self._join(parts)} — файл, а не каталог")
        return self._join(parts)

    def pwd(self, cwd: str = "/0/repo") -> str:
        return cwd


# ============================================================
# Черновики правок: ИИ пишет в память, пока не опубликуем в ветку
# ============================================================
#
# Модель не коммитит напрямую. Все write_file / edit_file складываются в
# черновик (текст файла целиком). Публикация — отдельный шаг: ветка ai/*,
# один коммит, PR, сводка, подтверждение. Так человек видит, что изменится,
# до того как что-то уедет в GitHub (Р-13).
#
# Черновик — не «новая версия файла в ФС»: read-команды (cat/ls) по-прежнему
# читают репозиторий. Это намеренно: модель должна отличать, что она уже
# записала, от того, что лежит в ветке по умолчанию. Прочитать свой
# черновик можно через show_draft.

class Draft:
    """Накопленные правки одного разговора: путь в репозитории -> текст."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.repo: str = ""

    @property
    def empty(self) -> bool:
        return not self.files

    def set(self, repo: str, path: str, content: str) -> None:
        if self.repo and repo != self.repo:
            raise FsError(
                "черновик уже содержит правки для " + self.repo +
                ": за один заход правим один репозиторий"
            )
        if not path:
            raise FsError("не указан путь файла")
        if path.startswith("/") or ".." in path.split("/"):
            raise FsError(f"недопустимый путь {path!r}: нужен путь внутри репозитория")
        if len(self.files) >= MAX_DRAFT_FILES and path not in self.files:
            raise FsError(
                f"в черновике уже {MAX_DRAFT_FILES} файлов — больше за раз нельзя"
            )
        total = sum(len(v) for v in self.files.values()) - len(self.files.get(path, "")) + len(content)
        if total > MAX_DRAFT_CHARS:
            raise FsError(
                f"черновик больше {MAX_DRAFT_CHARS} символов — правка слишком большая, "
                "разбей задачу"
            )
        self.repo = repo
        self.files[path] = content

    def clear(self) -> None:
        self.files.clear()
        self.repo = ""


def _draft_path(fs: "RepoFS", path: str, cwd: str, draft: "Draft") -> tuple[str, str]:
    """Возвращает (repo, путь внутри репозитория) для черновика."""
    parts = fs._split(path, cwd)
    repo, sub = fs._repo_of(parts)
    if not sub:
        raise FsError("это корень репозитория, а не файл: укажи путь к файлу")
    return repo, "/".join(sub)


def write_file(fs: "RepoFS", draft: "Draft", path: str, content: str, cwd: str = "/0/repo") -> str:
    """Записывает файл целиком в черновик (не в GitHub)."""
    repo, rel = _draft_path(fs, path, cwd, draft)
    if content is None:
        content = ""
    draft.set(repo, rel, str(content))
    return f"черновик: {rel} записан ({len(str(content))} символов). Пока не в GitHub — опубликуй или отмени."


def edit_file(
    fs: "RepoFS",
    draft: "Draft",
    path: str,
    old_text: str,
    new_text: str,
    cwd: str = "/0/repo",
    replace_all: bool = False,
) -> str:
    """Заменяет фрагмент в черновике файла (или в текущей версии из репозитория).

    Правило: old_text должен встречаться ровно один раз, если replace_all
    не задан. Иначе непонятно, что именно править, и модель не должна
    угадывать.
    """
    repo, rel = _draft_path(fs, path, cwd, draft)
    if not old_text:
        raise FsError("old_text пуст — для нового файла используй write_file")

    if rel in draft.files:
        source = draft.files[rel]
    else:
        # Берём текущий текст из ветки по умолчанию, без заголовка cat и
        # номеров строк: иначе замену модель посчитает неверно.
        source = fs.read_raw(repo, rel)

    count = source.count(old_text)
    if count == 0:
        raise FsError("old_text не найден в файле — прочитай файл (cat) и возьми точный фрагмент")
    if count > 1 and not replace_all:
        raise FsError(
            f"old_text встречается {count} раз — уточни фрагмент или укажи replace_all=true"
        )
    updated = source.replace(old_text, new_text, -1 if replace_all else 1)
    draft.set(repo, rel, updated)
    return f"черновик: {rel} изменён (заменено {count if replace_all else 1} вхождений). Пока не в GitHub."


def show_draft(draft: "Draft") -> str:
    """Показывает, что лежит в черновике, для модели."""
    if draft.empty:
        return "черновик пуст — правок ещё нет"
    lines = [f"черновик репозитория {draft.repo}:"] + [
        f"  {path}  ({len(content)} символов)" for path, content in sorted(draft.files.items())
    ]
    return "\n".join(lines)


def discard_draft(draft: "Draft") -> str:
    """Очищает черновик: неопубликованные правки пропадают."""
    draft.clear()
    return "черновик очищен — правок больше нет"


def read_raw(fs: "RepoFS", repo: str, path: str, branch: str | None = None) -> str:
    """Читает файл как чистый текст, без заголовка и номеров строк."""
    target = branch or fs._branch(repo)
    try:
        data = fs.github._get(f"/repos/{repo}/contents/{path}", {"ref": target})
    except Exception as error:
        raise FsError(f"не удалось прочитать {path}: {error}") from error
    if isinstance(data, list):
        raise FsError(f"{path} — каталог, а не файл")
    content_b64 = data.get("content") or ""
    try:
        raw = base64.b64decode(content_b64.replace("\n", ""), validate=False)
    except (binascii.Error, ValueError) as error:
        raise FsError(f"содержимое {path} не декодируется: {error}") from error
    return raw.decode("utf-8", errors="replace")


RepoFS.read_raw = lambda self, repo, path, branch=None: read_raw(self, repo, path, branch)


# ============================================================
# Инструменты для модели (формат OpenAI function calling)
# ============================================================

FS_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ls",
            "description": (
                "Показать содержимое каталога в файловой системе репозиториев. "
                "Корень: /, владелец: /0, репозитории: /0/repo, "
                "репозиторий: /0/repo/<имя>. Путь можно не указывать — "
                "тогда покажется текущий каталог."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Путь к каталогу. Пусто — текущий каталог.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cd",
            "description": "Перейти в каталог. Меняет текущий каталог для следующих команд.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к каталогу"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cat",
            "description": (
                "Прочитать файл. Возвращает строки с номерами. "
                "Для больших файлов укажи offset (с какой строки) и limit (сколько строк)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"},
                    "offset": {"type": "integer", "description": "Первая строка (по умолчанию 1)"},
                    "limit": {"type": "integer", "description": "Сколько строк (по умолчанию 200)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pwd",
            "description": "Показать текущий каталог.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Записать файл ЦЕЛИКОМ в черновик правок (не в GitHub сразу). "
                "Используй для новых файлов и для полной перезаписи. "
                "После правок публикация в ветку и PR делается отдельно."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"},
                    "content": {"type": "string", "description": "Полный текст файла"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Заменить фрагмент в файле черновика. old_text должен встречаться "
                "ровно один раз (или укажи replace_all). Прочитай файл через cat, "
                "чтобы взять точный текст фрагмента."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Путь к файлу"},
                    "old_text": {"type": "string", "description": "Что заменить (точный текст)"},
                    "new_text": {"type": "string", "description": "На что заменить"},
                    "replace_all": {"type": "boolean", "description": "Заменить все вхождения"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_draft",
            "description": "Показать, какие файлы уже изменены в черновике правок.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "discard_draft",
            "description": "Очистить черновик правок: все неопубликованные изменения будут потеряны.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
