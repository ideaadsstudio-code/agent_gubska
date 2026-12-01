"""Тестовый чат /playground: переписка с настоящим ботом без Instagram.

Тот же агент, промпт, база знаний и фильтр тем, но своя база в памяти, а Instagram и Telegram
заменены заглушками: ответы и карточки менеджера показываются прямо на странице.
Расход Claude учитывается в общей сводке и бюджете.
"""

from __future__ import annotations

import dataclasses
import html
import hmac
import itertools
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import ui
from .agent import Agent
from .classifier import TopicClassifier
from .config import Settings
from .db import Database
from .service import Service

OUR_ID = "playground-studio"


class _IG:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        self._ids = itertools.count(1)

    async def send_text(self, recipient_id: str, text: str) -> str:
        self.sent.append((recipient_id, text))
        return f"pg_out_{next(self._ids)}"

    async def get_username(self, user_id: str) -> str | None:
        return f"test_{user_id[-6:]}"

    async def had_messages_before(self, user_id: str, before_ts: float) -> bool | None:
        return False

    async def subscribe_app(self, fields: str = "") -> None:
        return None

    async def refresh_token(self):
        raise RuntimeError("not available in playground")


class _TG:
    def __init__(self):
        self.sent: list[str] = []
        self._ids = itertools.count(1)

    async def send(self, text: str, reply_markup: dict | None = None, force_reply: bool = False) -> int:
        self.sent.append(text)
        return next(self._ids)

    async def send_to(self, chat_id, text: str) -> None:
        self.sent.append(text)

    async def edit_markup(self, message_id: int, reply_markup: dict | None) -> None:
        return None

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        return None

    async def set_webhook(self, url: str, secret: str) -> None:
        return None


class MessageIn(BaseModel):
    token: str
    session: str
    text: str


class ResetIn(BaseModel):
    token: str
    session: str


def build_router(settings: Settings, agent: Agent, classifier: TopicClassifier | None, main_db: Database) -> APIRouter:
    pg_settings = dataclasses.replace(
        settings,
        approval_mode=False,
        debounce_seconds=0,
        skip_existing_contacts=False,
        db_path=":memory:",
        bot_launch_at=time.time(),
    )
    db = Database(":memory:")
    ig, tg = _IG(), _TG()
    service = Service(pg_settings, db, agent, ig, tg, images=None, classifier=classifier)  # type: ignore[arg-type]
    mids = itertools.count(1)
    router = APIRouter()

    def client_id(session: str) -> str:
        return "pg_" + "".join(ch for ch in session if ch.isalnum())[:32]

    def allowed(request: Request, token: str) -> bool:
        return ui.authed(request, settings) or bool(
            settings.playground_token and token and hmac.compare_digest(token, settings.playground_token))

    @router.get("/playground", response_class=HTMLResponse)
    async def page(request: Request):
        if not settings.playground_token:
            raise HTTPException(status_code=404)
        tok = request.query_params.get("token", "")
        # Ссылка с паролем тестового чата (для тестировщиков) открывается без входа в панель.
        tester = bool(tok) and not ui.token_ok(settings, tok) and hmac.compare_digest(tok, settings.playground_token)
        if not tester and (r := ui.guard(request, settings)) is not None:
            return r
        header = ui.public_header(settings.bot_name) if tester else ui.admin_header(request, "playground")
        return (PAGE.replace("__CSS__", ui.CSS).replace("__HEADER__", header)
                .replace("__BRAND__", html.escape(settings.bot_name)))

    @router.post("/playground/api/message")
    async def message(body: MessageIn, request: Request) -> dict[str, Any]:
        if not allowed(request, body.token):
            raise HTTPException(status_code=403, detail="wrong token")
        text = body.text.strip()[:2000]
        if not text:
            raise HTTPException(status_code=400, detail="empty")
        cid = client_id(body.session)
        sent_before, tg_before, spend_before = len(ig.sent), len(tg.sent), db.spend_since(0)
        now_ms = int(time.time() * 1000)
        await service.handle_instagram({"object": "instagram", "entry": [{"id": OUR_ID, "time": now_ms, "messaging": [{
            "sender": {"id": cid}, "recipient": {"id": OUR_ID}, "timestamp": now_ms,
            "message": {"mid": f"pg_{next(mids)}", "text": text},
        }]}]})
        await service.drain()
        spent = db.spend_since(0) - spend_before
        if spent > 0:
            main_db.record_usage(None, f"{settings.claude_model} (playground)", 0, 0, 0, 0, spent)
        conv = db.find_conversation(cid)
        return {
            "replies": [t for r, t in ig.sent[sent_before:] if r == cid],
            "manager": tg.sent[tg_before:],
            "scope": conv.scope if conv else "unknown",
            "status": conv.status if conv else "bot",
            "cost_usd": round(spent, 4),
        }

    @router.post("/playground/api/reset")
    async def reset(body: ResetIn, request: Request) -> dict[str, bool]:
        if not allowed(request, body.token):
            raise HTTPException(status_code=403, detail="wrong token")
        conv = db.find_conversation(client_id(body.session))
        if conv:
            db.execute("DELETE FROM conversations WHERE id = ?", (conv.id,))
        return {"ok": True}

    return router


PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Тестовый чат · __BRAND__</title>
<style>__CSS__
html,body{height:100%}
body{display:flex;flex-direction:column}
.chat{flex:1;display:flex;flex-direction:column;width:100%;max-width:820px;margin:0 auto;min-height:0;padding:0 16px}
.chat-head{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:18px 0 12px;flex-wrap:wrap}
.chat-head h1{font-size:20px;margin:0}
#log{flex:1;overflow-y:auto;padding:12px 0;display:flex;flex-direction:column;gap:8px;min-height:200px}
.m{max-width:85%;padding:10px 14px;border-radius:18px;white-space:pre-wrap;word-wrap:break-word}
.me{align-self:flex-end;background:var(--accent);color:var(--accent-text);border-bottom-right-radius:5px}
.bot{align-self:flex-start;background:var(--surface);border:1px solid var(--border);border-bottom-left-radius:5px}
.m.note{align-self:stretch;background:var(--warn-soft);color:var(--warn);font-size:14px;border-radius:12px;max-width:none}
.sys{align-self:center;color:var(--muted);font-size:13px;text-align:center}
form#f{display:flex;gap:8px;padding:12px 0 18px;position:sticky;bottom:0;background:var(--bg)}
form#f textarea{flex:1;resize:none;min-height:46px;max-height:140px;font:inherit;border-radius:14px;padding:11px 14px}
</style></head><body>
__HEADER__
<div class="chat">
<div class="chat-head"><div><h1>Тестовый чат</h1><p class="sub small">Вы пишете как клиент. В Instagram ничего не уходит.</p></div>
<button id="reset" type="button" class="ghost">Новый диалог</button></div>
<div id="log" aria-live="polite"></div>
<form id="f"><textarea id="t" rows="1" placeholder="Сообщение…" required></textarea><button id="send">Отправить</button></form>
</div>
<script>
const token = new URLSearchParams(location.search).get("token") || "";
const store = (k, v) => { try { v === undefined ? null : localStorage.setItem(k, v); return localStorage.getItem(k); } catch (e) { return null; } };
let session = store("pg_session") || "";
if (!session) { session = Math.random().toString(36).slice(2); store("pg_session", session); }
const log = document.getElementById("log");
function add(cls, text) { const d = document.createElement("div"); d.className = "m " + cls; d.textContent = text; log.appendChild(d); log.scrollTop = log.scrollHeight; return d; }
function plain(html) { const d = document.createElement("div"); d.innerHTML = html; return d.textContent; }
const scopeNote = {ignored: "Фильтр решил, что диалог не про тату: бот молчит, в Instagram его вёл бы мастер.",
  personal: "Диалог отнесён к личным: бот молчит.", unknown: "Пока неясно, про тату ли диалог: бот ждёт следующего сообщения."};
async function post(path, body) {
  const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({token, session, ...body})});
  if (r.status === 403) throw new Error("Нет доступа: войдите в панель (/login) или откройте ссылку с ?token=…");
  if (!r.ok) throw new Error("Ошибка сервера " + r.status);
  return r.json();
}
document.getElementById("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const t = document.getElementById("t"); const text = t.value.trim(); if (!text) return;
  t.value = ""; add("me", text); const wait = add("sys", "бот думает…");
  try {
    const res = await post("/playground/api/message", {text});
    wait.remove();
    res.replies.forEach(r => add("bot", r));
    res.manager.forEach(n => add("note", "Менеджеру в Telegram:\\n" + plain(n)));
    if (!res.replies.length && scopeNote[res.scope]) add("sys", scopeNote[res.scope]);
    if (!res.replies.length && res.status === "manager" && !res.manager.length) add("sys", "Диалог у менеджера: бот молчит.");
    if (res.cost_usd) add("sys", "$" + res.cost_usd.toFixed(4));
  } catch (err) { wait.textContent = err.message; }
});
document.getElementById("t").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); document.getElementById("send").click(); } });
document.getElementById("reset").addEventListener("click", async () => {
  try { await post("/playground/api/reset", {}); } catch (e) {}
  session = Math.random().toString(36).slice(2); store("pg_session", session);
  log.innerHTML = ""; add("sys", "Новый диалог. Бот видит вас как нового клиента.");
});
add("sys", "Напишите боту, как написал бы клиент. Картинки здесь не поддерживаются.");
</script></body></html>"""
