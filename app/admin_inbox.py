"""«Диалоги» /admin/inbox: переписка студий с клиентами и ответ сотрудника прямо из панели.

Показываются только диалоги про тату: текст остальных мы не храним. Ответ уходит через Send API,
только в 24-часовом окне Meta и без тегов; бот в этом диалоге встаёт на паузу, пока его не вернут.
Проверяющие Meta видят диалоги только тех аккаунтов, которые подключили сами.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import ui
from .config import Settings
from .db import Account, Conversation
from .i18n import lang_of, t
from .service import Service
from .telegram import esc

BOTH = (ui.ADMIN, ui.REVIEWER)
MAX_TEXT = 3000

CSS = """<style>
.inbox{display:grid;grid-template-columns:300px 1fr;gap:16px;align-items:start}
.convs{padding:8px;margin:0;max-height:70vh;overflow-y:auto}
.convs a{display:block;padding:10px 12px;border-radius:11px;color:var(--text)}
.convs a:hover{background:var(--surface-2);text-decoration:none} .convs a.on{background:var(--accent-soft)}
.convs .top-line{display:flex;justify-content:space-between;gap:8px;font-weight:600}
.convs .last{color:var(--muted);font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.thread-card{margin:0;padding:0;overflow:hidden}
.thread-head{display:flex;align-items:center;gap:12px;padding:14px 18px;border-bottom:1px solid var(--border);flex-wrap:wrap}
.thread-head form{margin:0} .thread-head .badge{margin-left:0}
#thread{padding:18px;max-height:54vh;min-height:240px;overflow-y:auto;display:flex;flex-direction:column;gap:10px}
.msg{max-width:78%} .msg.client{align-self:flex-start} .msg.bot,.msg.manager{align-self:flex-end}
.bubble{padding:9px 13px;border-radius:16px;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--surface-2)}
.msg.bot .bubble{background:var(--accent-soft)} .msg.manager .bubble{background:var(--accent);color:var(--accent-text)}
.who{font-size:12px;color:var(--muted);margin:0 4px 3px} .msg.bot .who,.msg.manager .who{text-align:right}
.bubble img{display:block;max-width:220px;max-height:220px;border-radius:10px;margin-top:6px}
.draft{border:1px dashed var(--accent);border-radius:14px;padding:12px 14px;white-space:pre-wrap}
.compose{padding:14px 18px;border-top:1px solid var(--border)}
.compose textarea{min-height:84px;font:inherit} .compose .row-between{margin-top:10px}
@media (max-width:760px){.inbox{grid-template-columns:1fr}.convs{max-height:240px}}
</style>"""


def build_router(settings: Settings, service: Service) -> APIRouter:
    router = APIRouter()
    db = service.db

    def role_of(request: Request) -> str:
        return ui.role_of(request, settings) or ui.ADMIN

    def visible(acc: Account | None, role: str) -> bool:
        return acc is not None and (role == ui.ADMIN or acc.is_reviewer)

    def load(conversation_id: int, role: str) -> tuple[Conversation, Account]:
        conv = db.get_conversation(conversation_id)
        acc = db.get_account(conv.account_id) if conv else None
        if not conv or conv.scope != "tattoo" or not visible(acc, role):
            raise HTTPException(status_code=404)
        assert acc
        return conv, acc

    def who(conv: Conversation) -> str:
        return f"@{conv.username}" if conv.username else f"IG {conv.ig_user_id}"

    def when(ts: float | None) -> str:
        # Время показывает браузер в своём часовом поясе (скрипт local ниже); без скрипта видно UTC.
        return f"<time data-t='{ts:.0f}'>{time.strftime('%d.%m %H:%M', time.gmtime(ts))}</time>" if ts else ""

    def thread_html(conv: Conversation, lg: str) -> str:
        out = []
        for r in db.recent_messages(conv.id, 200):
            body = esc(r["text"] or "")
            for i, a in enumerate(json.loads(r["attachments"] or "[]")):
                if a.get("path"):
                    body += f"<img src='/admin/inbox/photo/{r['id']}/{i}' alt='{t(lg, 'ib_photo')}' loading='lazy'>"
                else:
                    body += f"<div class='small'>[{esc(a.get('type', 'file'))}]</div>"
            out.append(f"<div class='msg {r['author']}'><div class='who'>{t(lg, 'in_' + r['author'])} · {when(r['created_at'])}</div>"
                       f"<div class='bubble'>{body}</div></div>")
        draft = db.one("SELECT id, text FROM drafts WHERE conversation_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
                       (conv.id,))
        if draft:
            out.append(f"<div class='draft'><div class='who' style='text-align:left'>{t(lg, 'in_draft')}</div>{esc(draft['text'])}"
                       f"<form method='post' action='/admin/inbox/{conv.id}/draft/{draft['id']}' style='margin:10px 0 0'>"
                       f"<button type='submit' class='sm'>{t(lg, 'in_send_draft')}</button></form></div>")
        return "".join(out)

    @router.get("/admin/inbox", response_class=HTMLResponse)
    async def inbox(request: Request, account: int | None = None, c: int | None = None, r: str = ""):
        if (resp := ui.guard(request, settings, BOTH)) is not None:
            return resp
        role, lg = role_of(request), lang_of(request)
        chosen = load(c, role) if c is not None else None
        accounts = [a for a in db.list_accounts() if visible(a, role)]
        head = f"<div class='head'><div><h1>{t(lg, 'inbox')}</h1><p class='sub'>{t(lg, 'in_sub')}</p></div></div>"
        if not accounts:
            return ui.page(request, t(lg, "inbox"), head + f"<div class='card muted'>{t(lg, 'no_accounts_reviewer')}</div>",
                           active="inbox", role=role)
        conv = None
        if chosen:
            conv, acc = chosen
        else:
            acc = next((a for a in accounts if a.id == account), None) or accounts[0]
        options = "".join(f"<option value='{a.id}'{' selected' if a.id == acc.id else ''}>{esc(a.label)}"
                          f"{' — ' + esc(a.page_name) if a.page_name else ''}</option>" for a in accounts)
        picker = (f"<form method='get' action='/admin/inbox' class='card' style='padding:14px 18px'><label>{t(lg, 'in_account')}"
                  f"<select name='account' onchange='this.form.submit()'>{options}</select></label></form>")
        rows = db.all(
            "SELECT c.id, c.username, c.ig_user_id, c.status, c.last_activity_at, "
            "(SELECT text FROM messages m WHERE m.conversation_id = c.id ORDER BY m.created_at DESC, m.id DESC LIMIT 1) AS last "
            "FROM conversations c WHERE c.account_id = ? AND c.scope = 'tattoo' "
            "ORDER BY c.last_activity_at DESC LIMIT 200", (acc.id,))
        if not rows:
            return ui.page(request, t(lg, "inbox"), CSS + head + picker + f"<div class='card muted'>{t(lg, 'in_empty')}</div>",
                           active="inbox", role=role)
        if conv is None:
            conv = db.get_conversation(rows[0]["id"])
        assert conv
        items = "".join(
            f"<a href='/admin/inbox?c={x['id']}'{' class=on' if x['id'] == conv.id else ''}><div class='top-line'>"
            f"<span>{esc('@' + x['username'] if x['username'] else 'IG ' + x['ig_user_id'])}</span>"
            f"<span class='small muted'>{when(x['last_activity_at'])}</span></div>"
            f"<div class='last'>{esc(x['last'] or '…')}</div></a>" for x in rows)
        paused = conv.status == "manager"
        toggle = (f"<form method='post' action='/admin/inbox/{conv.id}/{'return' if paused else 'take'}'>"
                  f"<button type='submit' class='ghost sm'>{t(lg, 'in_return' if paused else 'in_take')}</button></form>")
        badge = f"<span class='badge {'off' if paused else 'bot'}'>{t(lg, 'in_paused' if paused else 'in_active')}</span>"
        note = ""
        if r in {"sent", "failed", "closed", "empty"}:
            note = f"<p class='{'ok' if r == 'sent' else 'warn'} small' style='margin:0 0 10px'>{t(lg, 'in_r_' + r, who=esc(who(conv)))}</p>"
        if service.window_open(conv):
            compose = (f"<form method='post' action='/admin/inbox/{conv.id}/send' class='compose'>{note}"
                       f"<textarea name='text' id='reply' maxlength='{MAX_TEXT}' required placeholder='{t(lg, 'in_placeholder')}'></textarea>"
                       f"<div class='row-between'><span class='small muted'>{t(lg, 'in_hint', acc=esc(acc.label))}</span>"
                       f"<button type='submit' title='{t(lg, 'in_send_tip')}'>{t(lg, 'in_send')}</button></div></form>")
        else:
            compose = f"<div class='compose'>{note}<p class='muted' style='margin:0'>{t(lg, 'in_closed')}</p></div>"
        script = """<script>
(() => { const box = document.getElementById("thread"), p = (n) => String(n).padStart(2, "0"); let last = null;
const local = () => document.querySelectorAll("time[data-t]").forEach(e => { const d = new Date(e.dataset.t * 1000);
e.textContent = `${p(d.getDate())}.${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`; });
local(); box.scrollTop = box.scrollHeight;
setInterval(async () => { try { const r = await fetch("/admin/inbox/%d/thread"); if (!r.ok || r.redirected) return;
const html = await r.text(); if (html !== last) { last = html;
const bottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80; box.innerHTML = html; local();
if (bottom) box.scrollTop = box.scrollHeight; } } catch (e) {} }, 3000);
})();</script>""" % conv.id
        body = f"""{CSS}{head}{picker}<div class="inbox"><nav class="card convs">{items}</nav>
<section class="card thread-card"><div class="thread-head"><div style="flex:1;min-width:150px"><div class="acc-name">{esc(who(conv))}</div>
<div class="acc-meta">{t(lg, 'in_to')} {esc(acc.label)}</div></div>{badge}{toggle}</div>
<div id="thread">{thread_html(conv, lg)}</div>{compose}</section></div>{script}"""
        return ui.page(request, t(lg, "inbox"), body, active="inbox", role=role)

    @router.get("/admin/inbox/{conversation_id}/thread", response_class=HTMLResponse)
    async def thread(conversation_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        conv, _ = load(conversation_id, role)
        return HTMLResponse(thread_html(conv, lang_of(request)))

    @router.get("/admin/inbox/photo/{message_id}/{index}")
    async def photo(message_id: int, index: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        row = db.one("SELECT conversation_id, attachments FROM messages WHERE id = ?", (message_id,))
        if not row:
            raise HTTPException(status_code=404)
        load(row["conversation_id"], role)
        files: list[dict[str, Any]] = json.loads(row["attachments"] or "[]")
        path = files[index].get("path") if 0 <= index < len(files) else None
        if not path or not os.path.exists(path):
            raise HTTPException(status_code=404)
        return FileResponse(path, headers={"Cache-Control": "private, no-store"})

    def back(conversation_id: int, result: str = "") -> RedirectResponse:
        return RedirectResponse(f"/admin/inbox?c={conversation_id}" + (f"&r={result}" if result else ""), status_code=303)

    @router.post("/admin/inbox/{conversation_id}/send")
    async def send(conversation_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        load(conversation_id, role)
        form = parse_qs((await request.body()).decode(), keep_blank_values=True)
        text = form.get("text", [""])[0].replace("\r\n", "\n")[:MAX_TEXT]
        return back(conversation_id, await service.send_as_manager(conversation_id, text) or "sent")

    @router.post("/admin/inbox/{conversation_id}/draft/{draft_id}")
    async def send_draft(conversation_id: int, draft_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        load(conversation_id, role)
        row = db.one("SELECT status FROM drafts WHERE id = ? AND conversation_id = ?", (draft_id, conversation_id))
        if not row or row["status"] != "pending":
            return back(conversation_id)
        await service.panel_action(conversation_id, "send", draft_id)
        row = db.one("SELECT status FROM drafts WHERE id = ?", (draft_id,))
        return back(conversation_id, "sent" if row and row["status"] == "sent" else "failed")

    @router.post("/admin/inbox/{conversation_id}/{action}")
    async def toggle_bot(conversation_id: int, action: str, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        load(conversation_id, role)
        if action not in {"take", "return"}:
            raise HTTPException(status_code=404)
        await service.panel_action(conversation_id, action, conversation_id)
        return back(conversation_id)

    return router
