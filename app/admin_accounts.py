"""Подключение страниц студий и панель аккаунтов (только для команды агентства).

/connect                    → «Continue with Facebook»: вход своим Facebook (администратор страниц студий),
                              выбор страниц в окне Meta.
/connect/callback           → долгий токен пользователя → токены страниц (бессрочные) → аккаунты,
                              подписка каждой страницы на сообщения.
/admin/accounts             → список аккаунтов: режим (выкл / статистика / бот), Telegram-группа студии,
                              база знаний, статистика за 7 дней.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx2 as httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .config import Settings
from .db import Account
from . import samples, ui
from .i18n import lang_of, t
from .service import Service
from .telegram import esc
from .tg_i18n import tr

log = logging.getLogger(__name__)

SCOPES = ("pages_show_list,pages_manage_metadata,pages_read_engagement,instagram_basic,"
          "instagram_manage_messages,business_management")
MODES = ("off", "observe", "bot")
STATE_TTL = 1800


class FacebookConnect:
    """OAuth Facebook Login for Business и получение токенов страниц."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.http = http or httpx.AsyncClient(timeout=30.0)
        self.graph = f"https://graph.facebook.com/{settings.graph_api_version}"

    def redirect_uri(self) -> str:
        return f"{self.settings.public_url}/connect/callback"

    def login_url(self, state: str) -> str:
        params = {"client_id": self.settings.meta_app_id, "redirect_uri": self.redirect_uri(), "state": state,
                  "response_type": "code"}
        if self.settings.fb_login_config_id:
            params["config_id"] = self.settings.fb_login_config_id
        else:
            params["scope"] = SCOPES
        return f"https://www.facebook.com/{self.settings.graph_api_version}/dialog/oauth?" + urlencode(params)

    async def _get(self, url: str, params: dict[str, str], what: str) -> dict[str, Any]:
        resp = await self.http.get(url, params=params)
        if resp.is_error:
            # В адресе запроса секрет приложения и токены: в текст ошибки берём только ответ Meta.
            try:
                err = resp.json().get("error") or {}
                detail = f"{err.get('message', '')} (code {err.get('code')})"
            except ValueError:
                detail = ""
            raise RuntimeError(f"{what}: HTTP {resp.status_code} {detail}".strip())
        return resp.json()

    async def user_token(self, code: str) -> str:
        short = await self._get(f"{self.graph}/oauth/access_token", {
            "client_id": self.settings.meta_app_id, "client_secret": self.settings.ig_app_secret,
            "redirect_uri": self.redirect_uri(), "code": code}, "Обмен кода на токен")
        long = await self._get(f"{self.graph}/oauth/access_token", {
            "grant_type": "fb_exchange_token", "client_id": self.settings.meta_app_id,
            "client_secret": self.settings.ig_app_secret, "fb_exchange_token": short["access_token"]},
            "Долгий токен")
        return long["access_token"]

    async def pages(self, user_token: str) -> list[dict[str, Any]]:
        """Страницы пользователя с токенами. Токен страницы из долгого токена пользователя не истекает."""
        out: list[dict[str, Any]] = []
        url: str | None = f"{self.graph}/me/accounts"
        params: dict[str, str] | None = {
            "fields": "id,name,access_token,instagram_business_account{id,username}", "limit": "100",
            "access_token": user_token}
        while url:
            body = await self._get(url, params or {}, "Список страниц")
            out.extend(body.get("data", []))
            url = (body.get("paging") or {}).get("next")
            params = None  # в ссылке next всё уже есть
            if len(out) > 500:
                break
        return out


def _stats(service: Service, acc: Account, days: int = 7) -> dict[str, Any]:
    since = service.clock() - days * 86400
    row = service.db.one(
        "SELECT COUNT(DISTINCT contact_id) AS dialogs, SUM(author = 'client') AS client, "
        "SUM(author = 'human') AS human, SUM(author = 'bot') AS bot FROM activity "
        "WHERE account_id = ? AND created_at >= ?", (acc.id, since))
    # Без ответа: последний ход в диалоге за клиентом и прошло больше 24 ч.
    unanswered = service.db.one(
        "SELECT COUNT(*) AS n FROM (SELECT contact_id, MAX(created_at) AS last, "
        "(SELECT author FROM activity a2 WHERE a2.account_id = a.account_id AND a2.contact_id = a.contact_id "
        " ORDER BY created_at DESC, id DESC LIMIT 1) AS last_author FROM activity a "
        "WHERE account_id = ? AND created_at >= ? GROUP BY contact_id) "
        "WHERE last_author = 'client' AND last < ?", (acc.id, since, service.clock() - 86400))
    return {"dialogs": row["dialogs"] or 0, "client": row["client"] or 0, "human": row["human"] or 0,
            "bot": row["bot"] or 0, "unanswered": unanswered["n"] or 0}


def build_router(settings: Settings, service: Service, fb: FacebookConnect | None = None) -> APIRouter:
    router = APIRouter()
    fb = fb or FacebookConnect(settings)
    db = service.db

    async def form(request: Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs((await request.body()).decode(), keep_blank_values=True).items()}

    BOTH = (ui.ADMIN, ui.REVIEWER)

    def done_page(request: Request, lg: str, title: str, body: str, warn: bool = False) -> HTMLResponse:
        back = (f'<div class="actions" style="margin-top:6px"><a class="btn" href="/admin/accounts">{t(lg, "open_accounts")}</a>'
                f'<a class="btn ghost" href="/connect">{t(lg, "connect_pages_btn")}</a></div>')
        return ui.page(request, title, f"""<div class="head"><div><h1>{title}</h1></div></div>
<div class="card">{f'<p class="warn">{body}</p>' if warn else body}{back}</div>""", active="connect", narrow=True,
                       role=ui.role_of(request, settings) or ui.ADMIN)

    def visible(acc: Account | None, role: str) -> bool:
        return acc is not None and (role == ui.ADMIN or acc.is_reviewer)

    # ------------------------------------------------------------------ подключение
    @router.get("/connect", response_class=HTMLResponse)
    async def connect(request: Request):
        if (r := ui.guard(request, settings, BOTH)) is not None:
            return r
        role = ui.role_of(request, settings) or ui.ADMIN
        lg = lang_of(request)
        missing = [n for n, v in (("META_APP_ID", settings.meta_app_id), ("IG_APP_SECRET", settings.ig_app_secret),
                                  ("PUBLIC_URL", settings.public_url)) if not v]
        if missing:
            return ui.page(request, t(lg, "missing_title"), f"<div class='head'><h1>{t(lg, 'missing_title')}</h1></div>"
                           f"<div class='card'>{t(lg, 'missing_body', names=esc(', '.join(missing)))}</div>",
                           active="connect", narrow=True, role=role)
        state = secrets.token_urlsafe(24)
        db.kv_set(f"connect_state:{state}", str(time.time() + STATE_TTL))
        db.kv_set(f"connect_lang:{state}", lg)
        db.kv_set(f"connect_role:{state}", role)
        body_key = "connect_body_reviewer" if role == ui.REVIEWER else "connect_body"
        redirect = "" if role == ui.REVIEWER else (
            f"<p class='muted small'>{t(lg, 'connect_redirect')} <code>{esc(fb.redirect_uri())}</code></p>")
        return ui.page(request, t(lg, "connect_title"), f"""<div class="head"><div><h1>{t(lg, 'connect_title')}</h1></div></div>
<div class="card"><p>{t(lg, body_key)}</p>
<p style="margin:18px 0"><a class="btn fb" href="{esc(fb.login_url(state))}">Continue with Facebook</a></p>
{redirect}</div>
<p><a href="/admin/accounts">{t(lg, 'back_to_accounts')}</a></p>""", active="connect", narrow=True, role=role)

    @router.get("/connect/callback", response_class=HTMLResponse)
    async def callback(request: Request):
        q = request.query_params
        state = q.get("state", "")
        expires = db.kv_get(f"connect_state:{state}") if state else None
        lg = (db.kv_get(f"connect_lang:{state}") if state else None) or lang_of(request)
        role = (db.kv_get(f"connect_role:{state}") if state else None) or ui.ADMIN
        if not expires or float(expires) < time.time():
            return done_page(request, lg, t(lg, "expired_title"), t(lg, "expired_body"))
        db.execute("DELETE FROM kv WHERE key IN (?, ?, ?)",
                   (f"connect_state:{state}", f"connect_lang:{state}", f"connect_role:{state}"))
        if q.get("error"):
            return done_page(request, lg, t(lg, "cancelled_title"), t(lg, "cancelled_body"))
        try:
            user_token = await fb.user_token(q.get("code", ""))
            pages = await fb.pages(user_token)
        except Exception as e:
            log.exception("connect failed")
            await service.alert(f"Подключение страниц не удалось: {esc(e)}")
            return done_page(request, lg, t(lg, "error_title"), esc(e), warn=True)
        lines = []
        connected = 0
        for p in pages:
            ig = p.get("instagram_business_account") or {}
            if not ig.get("id"):
                lines.append(f"<li class='muted'>{esc(p.get('name'))}: {t(lg, 'no_ig')}</li>")
                continue
            acc, created = db.upsert_account(str(p["id"]), p.get("name", ""), str(ig["id"]), ig.get("username", ""),
                                             p.get("access_token", ""),
                                             owner=ui.REVIEWER if role == ui.REVIEWER else None)
            if role == ui.REVIEWER and not acc.is_reviewer:
                continue  # страница уже подключена агентством: проверяющему её не показываем
            ok = await service.subscribe_account(acc) if acc.mode != "off" else True
            state_txt = t(lg, "connected") if created else t(lg, "updated")
            sub = "" if ok else f" <span class='warn'>{t(lg, 'sub_failed')}</span>"
            lines.append(f"<li><b>{esc(acc.label)}</b> — {esc(p.get('name'))}: {state_txt}, {t(lg, 'mode_is')} "
                         f"«{t(lg, 'mode_' + acc.mode)}»{sub}</li>")
            connected += 1
        who = " (Meta reviewer)" if role == ui.REVIEWER else ""
        await service.notice(tr("🔗 Подключение страниц: обработано {n}, подключено {c}.", n=len(pages), c=connected) + who)
        items = "".join(lines) or f"<li>{t(lg, 'no_pages')}</li>"
        hint = t(lg, "done_hint") if connected else f"<span class='warn'>{t(lg, 'none_connected')}</span>"
        return done_page(request, lg, t(lg, "done_title") if connected else t(lg, "none_title"),
                         f"<ul class='list'>{items}</ul><p class='muted'>{hint}</p>")

    # ------------------------------------------------------------------ панель
    @router.get("/admin/accounts", response_class=HTMLResponse)
    async def accounts(request: Request):
        if (r := ui.guard(request, settings, BOTH)) is not None:
            return r
        role = ui.role_of(request, settings) or ui.ADMIN
        lg = lang_of(request)
        cards = []
        for acc in db.list_accounts():
            if not visible(acc, role):
                continue
            st = _stats(service, acc)
            options = "".join(f"<option value='{k}'{' selected' if acc.mode == k else ''}>{t(lg, 'mode_' + k)}</option>"
                              for k in MODES)
            drafts = service._review_drafts(acc.id)
            reply_opts = "".join(f"<option value='{v}'{' selected' if drafts == (v == 'review') else ''}>{t(lg, 'replies_' + v)}</option>"
                                 for v in ("review", "auto"))
            if acc.knowledge_base:
                kb_state = f"<span class='ok'>{t(lg, 'kb_filled')}</span>"
            elif acc.id == 1:
                kb_state = t(lg, "kb_file")
            else:
                kb_state = f"<span class='warn'>{t(lg, 'kb_empty')}</span>"
            warn = ""
            if acc.mode == "bot" and not acc.knowledge_base and acc.id != 1:
                warn = f"<p class='note'>{t(lg, 'kb_warn')}</p>"
            group = acc.telegram_chat_id or ""
            label = acc.label if (acc.ig_username or acc.page_name) else t(lg, "account_n", n=acc.id)
            initial = esc((acc.ig_username or acc.page_name or "#").lstrip("@")[:1].upper())
            tiles = "".join(
                f"<div class='stat{' alert' if key == 'unanswered' and st[key] else ''}'><b>{st[key]}</b>"
                f"<span>{t(lg, 'st_' + key)}</span></div>"
                for key in ("dialogs", "client", "human", "bot", "unanswered"))
            tg_field = "" if role == ui.REVIEWER else (
                f"<label>{t(lg, 'tg_group')}<input type='text' name='telegram_chat_id' value='{esc(group)}' "
                f"placeholder='{t(lg, 'tg_placeholder')}'></label>")
            ib_raw = db.kv_get(f"ice_breakers_status:{acc.id}")
            ib = json.loads(ib_raw) if ib_raw else {}
            ib_note = ""
            if acc.ice_breakers:
                when = time.strftime("%d.%m %H:%M UTC", time.gmtime(ib.get("at", 0))) if ib else ""
                if ib.get("status") == "set":
                    ib_note = f"<span class='ok'>{t(lg, 'ib_set', when=when)}</span>"
                elif ib.get("status") == "error":
                    ib_note = f"<span class='warn'>{t(lg, 'ib_error', when=when)}: {esc(ib.get('error', ''))}</span>"
                elif acc.mode != "bot":
                    ib_note = f"<span class='muted'>{t(lg, 'ib_wait')}</span>"
                else:
                    ib_note = f"<span class='muted'>{t(lg, 'ib_unknown')}</span>"
            ib_line = f"<p class='small' style='margin:10px 0 0'>{ib_note}</p>" if ib_note else ""
            confirm_text = json.dumps(t(lg, "disconnect_confirm", label=acc.label)).replace("</", "<\\/")
            disconnect = "" if acc.id == 1 else (
                f"<form method='post' action='/admin/accounts/{acc.id}/disconnect' "
                f"onsubmit='return confirm({html.escape(confirm_text, quote=True)})'><button type='submit' class='ghost danger sm'>"
                f"{t(lg, 'disconnect')}</button></form>")
            reviewer_tag = f" · <span class='warn'>{t(lg, 'reviewer_tag')}</span>" if acc.is_reviewer and role == ui.ADMIN else ""
            cards.append(f"""<div class="card">
<div class="acc"><div class="avatar">{initial}</div><div><div class="acc-name">{esc(label)}</div>
<div class="acc-meta">{esc(acc.page_name or '')} · #{acc.id}{reviewer_tag}</div></div>
<span class="badge {acc.mode}">{t(lg, 'mode_' + acc.mode)}</span></div>
<div class="muted small" style="margin-bottom:6px">{t(lg, 'days7')}</div>
<div class="stats">{tiles}</div>
<form method="post" action="/admin/accounts/{acc.id}" class="grid-form">
<label>{t(lg, 'mode')}<select name="mode">{options}</select></label>
<label>{t(lg, 'replies')}<select name="replies">{reply_opts}</select></label>
{tg_field}
<label>{t(lg, 'studio_name')}<input type="text" name="studio_name" value="{esc(acc.studio_name or '')}"></label>
<label class="check"><span><input type="checkbox" name="ice_breakers" value="1"{' checked' if acc.ice_breakers else ''}> {t(lg, 'ice_breakers')}</span></label>
<div><button type="submit">{t(lg, 'save')}</button></div>
</form>
<div class="row-between"><p class="small" style="margin:0">{t(lg, 'kb')}: {kb_state} · <a href="/admin/accounts/{acc.id}/kb">{t(lg, 'edit')}</a>
 · <a href="/admin/inbox?account={acc.id}">{t(lg, 'inbox')}</a> · <a href="/admin/accounts/{acc.id}/page">{t(lg, 'pg_link')}</a></p>
{disconnect}</div>
{ib_line}{warn}</div>""")
        empty = t(lg, "no_accounts_reviewer" if role == ui.REVIEWER else "no_accounts")
        sub = t(lg, "accounts_sub_reviewer" if role == ui.REVIEWER else "accounts_sub")
        hint = "" if role == ui.REVIEWER else f"<p class='muted small'>{t(lg, 'chatid_hint')}</p>"
        body = (f"<div class='head'><div><h1>{t(lg, 'accounts')}</h1><p class='sub'>{sub}</p></div>"
                f"<a class='btn' href='/connect'>{t(lg, 'connect_pages_btn')}</a></div>"
                + ("".join(cards) or f"<div class='card muted'>{empty}</div>") + hint)
        return ui.page(request, t(lg, "accounts"), body, active="accounts", role=role)

    @router.post("/admin/accounts/{account_id}")
    async def save_account(account_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        f = await form(request)
        acc = db.get_account(account_id)
        if not visible(acc, role):
            raise HTTPException(status_code=404)
        assert acc
        mode = f.get("mode", acc.mode)
        if mode not in MODES:
            raise HTTPException(status_code=400, detail="bad mode")
        fields: dict[str, Any] = {"mode": mode, "studio_name": f.get("studio_name", "").strip() or None}
        if role == ui.ADMIN:
            chat = f.get("telegram_chat_id", "").strip() or None
            if chat and not chat.lstrip("-").isdigit():
                raise HTTPException(status_code=400, detail=t(lang_of(request), "bad_chat"))
            fields["telegram_chat_id"] = chat
        if f.get("replies") in ("review", "auto"):
            fields["review_drafts"] = 1 if f["replies"] == "review" else 0
        fields["ice_breakers"] = 1 if f.get("ice_breakers") == "1" else 0
        db.update_account(account_id, **fields)
        new = db.get_account(account_id)
        assert new
        if mode != "off" and acc.mode == "off" and acc.page_token:
            await service.subscribe_account(new)
        ib_state = json.loads(db.kv_get(f"ice_breakers_status:{account_id}") or "{}").get("status")
        if new.page_token and (new.ice_breakers != acc.ice_breakers or
                               (new.ice_breakers and (new.mode == "bot") != (acc.mode == "bot")) or
                               (new.ice_breakers and new.mode == "bot" and ib_state != "set")):
            await service.apply_ice_breakers(new)
        return RedirectResponse("/admin/accounts", status_code=303)

    @router.post("/admin/accounts/{account_id}/disconnect")
    async def disconnect(account_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        acc = db.get_account(account_id)
        if not visible(acc, role):
            raise HTTPException(status_code=404)
        assert acc
        if acc.id == 1:
            raise HTTPException(status_code=400, detail=t(lang_of(request), "disconnect_main"))
        await service.disconnect_account(acc)
        return RedirectResponse("/admin/accounts", status_code=303)

    @router.get("/admin/accounts/{account_id}/page", response_class=HTMLResponse)
    async def facebook_page(account_id: int, request: Request):
        """Facebook-страница студии: кто подключён и что публикует. Читаем при открытии, не сохраняем."""
        if (r := ui.guard(request, settings, BOTH)) is not None:
            return r
        role = ui.role_of(request, settings) or ui.ADMIN
        lg = lang_of(request)
        acc = db.get_account(account_id)
        if not visible(acc, role):
            raise HTTPException(status_code=404)
        assert acc
        back = f"<p><a href='/admin/accounts'>{t(lg, 'back_to_accounts')}</a></p>"
        try:
            page = await service.page_overview(acc)
        except Exception as e:
            log.exception("page overview failed for account %s", acc.id)
            return ui.page(request, t(lg, "pg_link"), f"<div class='head'><h1>{esc(acc.page_name or acc.label)}</h1></div>"
                           f"<div class='card'><p class='warn' style='margin:0'>{t(lg, 'pg_error')}: {esc(e)}</p></div>{back}",
                           active="accounts", role=role)

        def link(url: str | None, text: str) -> str:
            # В href только адреса Facebook: содержимое публикаций приходит извне.
            ok = str(url or "").startswith("https://")
            return f"<a href='{html.escape(str(url), quote=True)}' target='_blank' rel='noopener noreferrer'>{text}</a>" if ok else ""

        def img(url: str | None, style: str) -> str:
            ok = str(url or "").startswith("https://")
            return (f"<img src='{html.escape(str(url), quote=True)}' alt='' referrerpolicy='no-referrer' "
                    f"loading='lazy' style='{style}'>") if ok else ""

        picture = ((page.get("picture") or {}).get("data") or {}).get("url")
        followers = page.get("followers_count")
        meta = " · ".join(x for x in (
            esc(page.get("category") or ""), f"{followers} {t(lg, 'pg_followers')}" if followers is not None else "",
            f"ID {esc(page.get('id') or '')}") if x)
        posts = "".join(
            f"<div class='card' style='margin:0'>{img(p.get('full_picture'), 'width:100%;height:180px;object-fit:cover;border-radius:10px;margin-bottom:10px')}"
            f"<p class='small muted' style='margin:0 0 6px'>{esc(str(p.get('created_time') or '')[:10])}</p>"
            f"<p style='white-space:pre-wrap;overflow-wrap:anywhere'>{esc(str(p.get('message') or '')[:400])}</p>"
            f"<p class='small' style='margin:0'>{link(p.get('permalink_url'), t(lg, 'pg_open'))}</p></div>"
            for p in page.get("posts", []))
        grid = (f"<div style='display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px;margin-bottom:20px'>{posts}</div>"
                if posts else f"<div class='card muted'>{t(lg, 'pg_no_posts')}</div>")
        about = f"<p style='margin:14px 0 0'>{esc(page['about'])}</p>" if page.get("about") else ""
        return ui.page(request, t(lg, "pg_link"), f"""<div class="head"><div><h1>{t(lg, 'pg_link')}</h1>
<p class="sub">{t(lg, 'pg_sub')}</p></div></div>
<div class="card"><div class="acc" style="margin:0">{img(picture, 'width:64px;height:64px;border-radius:14px') or "<div class='avatar'>F</div>"}
<div><div class="acc-name">{esc(page.get('name') or acc.page_name or '')}</div><div class="acc-meta">{meta}</div>
<div class="acc-meta">{t(lg, 'pg_linked')}: {esc(acc.label)}</div></div>{link(page.get('link'), t(lg, 'pg_open'))}</div>{about}</div>
<h2>{t(lg, 'pg_posts')}</h2>{grid}{back}""", active="accounts", role=role)

    @router.get("/admin/accounts/{account_id}/kb", response_class=HTMLResponse)
    async def kb_page(account_id: int, request: Request):
        if (r := ui.guard(request, settings, BOTH)) is not None:
            return r
        role = ui.role_of(request, settings) or ui.ADMIN
        lg = lang_of(request)
        acc = db.get_account(account_id)
        if not visible(acc, role):
            raise HTTPException(status_code=404)
        assert acc
        current = acc.knowledge_base or ""
        hint = t(lg, "kb_hint_file") if account_id == 1 and not current else t(lg, "kb_hint")
        sample = json.dumps(samples.SAMPLE_KNOWLEDGE_BASE).replace("</", "<\\/")
        return ui.page(request, t(lg, "kb"), f"""<div class="head"><div><h1>{esc(t(lg, 'kb_title', label=acc.label))}</h1>
<p class="sub">{esc(hint)} {t(lg, 'kb_live')}</p></div></div>
<form method="post" action="/admin/accounts/{acc.id}/kb" class="card">
<textarea name="knowledge_base" id="kb">{esc(current)}</textarea>
<div class="actions" style="margin-top:14px"><button type="submit">{t(lg, 'save')}</button>
<button type="button" class="ghost" id="sample">{t(lg, 'kb_sample')}</button>
<a class="btn ghost" href="/admin/accounts">{t(lg, 'cancel')}</a></div></form>
<script>document.getElementById("sample").onclick = () => {{ document.getElementById("kb").value = {sample}; }};</script>""",
                       active="accounts", role=role)

    @router.post("/admin/accounts/{account_id}/kb")
    async def kb_save(account_id: int, request: Request):
        role = ui.require(request, settings, allow=BOTH)
        if not visible(db.get_account(account_id), role):
            raise HTTPException(status_code=404)
        text = (await form(request)).get("knowledge_base", "").strip()
        db.update_account(account_id, knowledge_base=text or None)
        if account_id == 1 and service.learner:
            service.learner.apply()  # промпт аккаунта 1 по умолчанию
        return RedirectResponse("/admin/accounts", status_code=303)

    return router
