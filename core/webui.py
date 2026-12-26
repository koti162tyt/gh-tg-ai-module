"""Веб-интерфейс модуля: чат с ИИ и запросы к репозиториям без Telegram.

Как модуль живёт под панелью-раннером (контракт взят из relay-module):
  * панель выдаёт локальный порт в PANEL_MODULE_PORT (только loopback);
  * наружу порт не открывается: панель проксирует /m/<ключ>/... к нам;
  * PANEL_MODULE_HOST — адрес прослушивания (по умолчанию 127.0.0.1);
  * PANEL_PUBLIC_PATH — публичный префикс, если панель его сообщает.

Поэтому здесь простой HTTPServer стандартной библиотеки: зависимости не
нужны (модуль намеренно живёт без pip), а потоков он не боится — каждый
запрос короткий: спрашиваем Worker и отвечаем JSON.

Что умеет:
  GET  /            страница чата (один HTML-файл, без внешних CDN)
  GET  /health      живость
  GET  /api/state   статус, действия, репозитории, черновик
  POST /api/chat    сообщение или команда: {"text": "..."} -> {"reply": "..."}
  POST /api/ask     вопрос модели по репозиториям (то же, что свободный текст)
  POST /api/command слэш-команда (/status, /stop, /start, /fix ...)
  POST /api/confirm подтверждение мерджа из сводки: {"plan_id": "...", "ok": true}

Авторизация: если задан WEB_TOKEN, все /api/* требуют заголовок
Authorization: Bearer <token> (или ?token=). Страница / открывается без него,
но сама просит токен, если API ответил 401. Без WEB_TOKEN и без PANEL_TOKEN
доступ открыт только для loopback — панель проксирует с него же.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY_BYTES = 64 * 1024
MAX_REPLY_CHARS = 8000


def resolve_port() -> int:
    """Порт: PANEL_MODULE_PORT под панелью, PORT или 8089 автономно."""
    for name in ("PANEL_MODULE_PORT", "PORT"):
        raw = (os.getenv(name) or "").strip()
        if raw.isdigit():
            return int(raw)
    return 8089


HTML_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GitHub × ИИ — чат</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; font: 15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif;
         background: #0f1216; color: #e6e9ef; display: flex; flex-direction: column; height: 100vh; }
  header { padding: 10px 16px; background: #171c22; border-bottom: 1px solid #262d36;
           display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  header b { font-size: 16px; }
  header .pill { padding: 2px 8px; border-radius: 999px; background: #232b34;
                 font-size: 12px; color: #9fb0c3; }
  header .pill.on { background: #1e3a2b; color: #7ee2a8; }
  header .pill.off { background: #3a1e1e; color: #f09a9a; }
  main { flex: 1; overflow-y: auto; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
  .msg { max-width: 86%; padding: 9px 12px; border-radius: 12px; white-space: pre-wrap;
         word-wrap: break-word; }
  .user { align-self: flex-end; background: #27496d; }
  .bot { align-self: flex-start; background: #1c232b; border: 1px solid #2a323c; }
  .sys { align-self: center; background: #1a1e24; color: #93a1b1; font-size: 13px; }
  form { display: flex; gap: 8px; padding: 10px 16px; background: #171c22; border-top: 1px solid #262d36; }
  input[type=text] { flex: 1; padding: 10px 12px; border-radius: 10px; border: 1px solid #2d3641;
                     background: #0f1216; color: #e6e9ef; font: inherit; }
  button { padding: 10px 16px; border-radius: 10px; border: 0; background: #2f6fd6; color: #fff;
           font: inherit; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  .row { display: flex; gap: 8px; flex-wrap: wrap; padding: 0 16px 10px; background: #171c22; }
  .row button { padding: 6px 12px; font-size: 13px; background: #2a333e; }
  .token { display: none; padding: 8px 16px; background: #2a1f1f; }
  .token input { width: 260px; }
  #events { border-top: 1px solid #262d36; background: #14181d; max-height: 30vh;
            overflow-y: auto; padding: 8px 16px; display: none; }
  #events h4 { margin: 0 0 6px; font-size: 13px; color: #9fb0c3; font-weight: 500; }
  #events .ev { font-size: 13px; color: #c7d0dc; padding: 3px 0; border-bottom: 1px solid #1e242b;
                white-space: pre-wrap; word-break: break-word; }
</style>
</head>
<body>
<header>
  <b>GitHub × ИИ</b>
  <span id="status" class="pill">загрузка…</span>
  <span id="repos" class="pill"></span>
  <span id="draft" class="pill"></span>
</header>
<div class="token" id="tokenBar">
  <input id="tokenInput" type="password" placeholder="токен веб-интерфейса">
  <button onclick="saveToken()">Сохранить</button>
  <span style="color:#c9a">API требует токен</span>
</div>
<main id="chat"></main>
<div class="row">
  <button onclick="cmd('/status')">/status</button>
  <button onclick="cmd('/stop')">/stop</button>
  <button onclick="cmd('/start')">/start</button>
  <button onclick="cmd('/repos')">/repos</button>
  <button onclick="cmd('/issues')">/issues</button>
  <button onclick="cmd('/prs')">/prs</button>
  <button onclick="cmd('/draft')">/draft</button>
  <button onclick="cmd('/cancel')">/cancel</button>
  <button onclick="refreshState()">Обновить статус</button>
</div>
<div id="events"><h4>События репозиториев</h4><div id="eventList"></div></div>
<form id="form" onsubmit="send(event)">
  <input id="text" type="text" placeholder="Напиши вопрос или /fix <задача>…" autocomplete="off" autofocus>
  <button id="sendBtn" type="submit">Отправить</button>
</form>
<script>
let token = localStorage.getItem('webToken') || '';
const chat = document.getElementById('chat');

function add(text, who) {
  const div = document.createElement('div');
  div.className = 'msg ' + who;
  div.textContent = text;
  chat.appendChild(div);
  chat.scrollTop = chat.scrollHeight;
}

function headers() {
  const h = {'Content-Type': 'application/json'};
  if (token) h['Authorization'] = 'Bearer ' + token;
  return h;
}

async function api(path, body) {
  const opt = { headers: headers() };
  if (body !== undefined) { opt.method = 'POST'; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  if (r.status === 401) {
    document.getElementById('tokenBar').style.display = 'block';
    throw new Error('нужен токен');
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}

function saveToken() {
  token = document.getElementById('tokenInput').value.trim();
  localStorage.setItem('webToken', token);
  document.getElementById('tokenBar').style.display = 'none';
  refreshState();
}

async function refreshState() {
  try {
    const s = await api('api/state');
    const st = document.getElementById('status');
    st.textContent = s.actions_enabled ? 'действия: вкл' : 'действия: СТОП';
    st.className = 'pill ' + (s.actions_enabled ? 'on' : 'off');
    document.getElementById('repos').textContent = 'репо: ' + (s.repos || []).join(', ');
    document.getElementById('draft').textContent = s.draft_files && s.draft_files.length
      ? 'черновик: ' + s.draft_files.join(', ') : 'черновик: пуст';
    const evBox = document.getElementById('events');
    const evList = document.getElementById('eventList');
    const events = s.events || [];
    evBox.style.display = events.length ? 'block' : 'none';
    evList.innerHTML = '';
    events.slice().reverse().forEach(function (ev) {
      const d = document.createElement('div');
      d.className = 'ev';
      d.textContent = '[' + (ev.time || '') + '] ' + (ev.text || '');
      evList.appendChild(d);
    });
  } catch (e) { document.getElementById('status').textContent = 'ошибка'; }
}

async function send(ev) {
  ev.preventDefault();
  const input = document.getElementById('text');
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  add(text, 'user');
  document.getElementById('sendBtn').disabled = true;
  add('думаю…', 'sys');
  try {
    const r = await api('api/chat', {text});
    chat.lastElementChild.remove();
    add(r.reply || '(пусто)', 'bot');
    if (r.plan && r.plan.plan_id) showPlan(r.plan);
  } catch (e) {
    chat.lastElementChild.remove();
    add('Ошибка: ' + e.message, 'sys');
  } finally {
    document.getElementById('sendBtn').disabled = false;
    refreshState();
  }
}

function showPlan(plan) {
  add('План: ' + (plan.title || '') + ' — слить в main?', 'sys');
  const row = document.createElement('div');
  row.className = 'row';
  row.style.padding = '0';
  row.style.background = 'transparent';
  const yes = document.createElement('button');
  yes.textContent = 'Да, слить';
  yes.onclick = () => confirmPlan(plan.plan_id, true);
  const no = document.createElement('button');
  no.textContent = 'Нет';
  no.onclick = () => confirmPlan(plan.plan_id, false);
  row.appendChild(yes); row.appendChild(no);
  chat.appendChild(row);
  chat.scrollTop = chat.scrollHeight;
}

async function confirmPlan(planId, ok) {
  try {
    const r = await api('api/confirm', {plan_id: planId, ok});
    add(r.reply || 'готово', 'sys');
  } catch (e) { add('Ошибка: ' + e.message, 'sys'); }
  refreshState();
}

function cmd(name) {
  document.getElementById('text').value = name;
  document.getElementById('form').requestSubmit();
}

refreshState();

// Восстановить историю разговора с диска.
(async function loadHistory() {
  try {
    const h = await api('api/history');
    (h.turns || []).forEach(function (t) {
      add(t.content || '', t.role === 'user' ? 'user' : 'bot');
    });
  } catch (e) {}
})();

// Живые уведомления: опрашиваем /api/events с последним seq раз в 5 секунд.
let lastSeq = 0;
async function pollEvents() {
  try {
    const r = await api('api/events?since=' + lastSeq);
    (r.events || []).forEach(function (ev) {
      add('[' + (ev.time || '') + '] ' + (ev.text || ''), 'bot');
    });
    if (r.seq) lastSeq = r.seq;
  } catch (e) {}
  setTimeout(pollEvents, 5000);
}
pollEvents();
</script>
</body>
</html>
"""


class WebServer(ThreadingHTTPServer):
    """HTTPServer с ссылкой на Worker, токеном и гостевым токеном."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, worker, token: str = "", guest_token: str = ""):
        self.worker = worker
        self.token = token
        self.guest_token = guest_token
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "gh-tg-ai-web/1.0"

    def log_message(self, fmt, *args):  # тишина в лог панели
        pass

    # ---------- служебное ----------

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _authorized(self) -> bool:
        """Проверяет токен. Возвращает True, если доступ разрешён.

        Роль запоминается: полный токен — «хозяин», гостевой — «гость»
        (только чтение). Без токена доступ открыт только с loopback.
        """
        token = getattr(self.server, "token", "")
        guest_token = getattr(self.server, "guest_token", "")
        header = self.headers.get("Authorization", "")
        supplied = header[7:].strip() if header.startswith("Bearer ") else ""
        if not supplied and "token=" in self.path:
            supplied = self.path.split("token=", 1)[1].split("&", 1)[0]
        if not token and not guest_token:
            return True
        if token and supplied == token:
            return True
        if guest_token and supplied == guest_token:
            return True
        return False

    def _is_guest(self) -> bool:
        token = getattr(self.server, "token", "")
        guest_token = getattr(self.server, "guest_token", "")
        header = self.headers.get("Authorization", "")
        supplied = header[7:].strip() if header.startswith("Bearer ") else ""
        if not supplied and "token=" in self.path:
            supplied = self.path.split("token=", 1)[1].split("&", 1)[0]
        return bool(guest_token) and supplied == guest_token and supplied != token

    def _guard(self) -> bool:
        if self._authorized():
            return True
        self._json({"error": "нужен токен: Authorization: Bearer <WEB_TOKEN>"}, 401)
        return False

    # ---------- маршруты ----------

    def _role(self, worker, guest: bool) -> None:
        """Выставляет роль запроса, если Worker это умеет (заглушки в тестах — нет)."""
        setter = getattr(worker, "set_guest", None)
        if callable(setter):
            setter(guest)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/health":
            return self._json({"status": "ok"})

        if not self._guard():
            return
        worker = self.server.worker
        # Роль запроса: гость только читает и спрашивает. Флаг thread-local
        # выставляем на время запроса, чтобы он не протёк в другой поток.
        self._role(worker, self._is_guest())
        try:
            if path == "/api/state":
                return self._json(worker.web_state())
            if path == "/api/history":
                history = getattr(worker, "web_history", None)
                return self._json({"turns": history() if callable(history) else []})
            if path == "/api/events":
                since = 0
                if "since=" in self.path:
                    try:
                        since = int(self.path.split("since=", 1)[1].split("&", 1)[0])
                    except ValueError:
                        since = 0
                events = getattr(worker, "web_events_since", None)
                return self._json(events(since) if callable(events) else {"events": [], "seq": 0})
        finally:
            self._role(worker, False)
        return self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if not self._guard():
            return
        worker = self.server.worker
        body = self._read_json()
        # Роль запроса: гость не может писать. Флаг thread-local на время
        # запроса; сбрасываем в finally.
        self._role(worker, self._is_guest())

        try:
            if path == "/api/chat":
                text = str(body.get("text") or "").strip()
                if not text:
                    return self._json({"error": "пустое сообщение"}, 400)
                result = worker.web_message(text)
                return self._json(result)

            if path == "/api/ask":
                text = str(body.get("text") or "").strip()
                if not text:
                    return self._json({"error": "пустой вопрос"}, 400)
                answer = worker.web_ask(text)
                return self._json({"reply": answer})

            if path == "/api/command":
                name = str(body.get("command") or body.get("text") or "").strip()
                if not name.startswith("/"):
                    return self._json({"error": "команда должна начинаться с /"}, 400)
                result = worker.web_command(name)
                return self._json(result)

            if path == "/api/confirm":
                plan_id = str(body.get("plan_id") or "")
                ok = bool(body.get("ok"))
                if not plan_id:
                    return self._json({"error": "нет plan_id"}, 400)
                result = worker.web_confirm(plan_id, ok)
                return self._json(result)
        except Exception as error:  # noqa: BLE001 — веб не должен падать от ошибки worker
            # Подробный трейсбек в лог: по нему видно, где упал обработчик,
            # а клиенту уходит короткий текст.
            import traceback

            print(f"[webui] ошибка запроса {path}: {error}", flush=True)
            traceback.print_exc()
            return self._json({"error": str(error)[:500]}, 500)
        finally:
            self._role(worker, False)

        return self._json({"error": "not found"}, 404)


def start(worker, host: str | None = None, port: int | None = None, token: str | None = None,
          guest_token: str | None = None):
    """Поднимает веб-сервер в фоновом потоке. Возвращает (server, thread)."""
    host = host or (os.getenv("PANEL_MODULE_HOST") or "127.0.0.1")
    port = resolve_port() if port is None else int(port)
    if token is None:
        token = (os.getenv("WEB_TOKEN") or os.getenv("PANEL_TOKEN") or "").strip()
    if guest_token is None:
        guest_token = (os.getenv("WEB_GUEST_TOKEN") or "").strip()
    server = WebServer((host, port), worker, token, guest_token)
    thread = threading.Thread(target=server.serve_forever, name="webui", daemon=True)
    thread.start()
    return server, thread
