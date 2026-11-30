"""Подключение страниц студий и панель аккаунтов (только для команды агентства).

/connect?token=…           → «Continue with Facebook»: вход своим Facebook (администратор страниц студий),
                              выбор страниц в окне Meta.
/connect/callback           → долгий токен пользователя → токены страниц (бессрочные) → аккаунты,
                              подписка каждой страницы на сообщения.
/admin/accounts?token=…     → список аккаунтов: режим (выкл / статистика / бот), Telegram-группа студии,
                              база знаний, статистика за 7 дней.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode

import httpx2 as httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .config import Settings
from .db import Account
from .service import Service
from .telegram import esc

log = logging.getLogger(__name__)

SCOPES = ("pages_show_list,pages_manage_metadata,pages_read_engagement,instagram_basic,"
          "instagram_manage_messages,business_management")
MODES = {"off": "Выключен", "observe": "Только статистика", "bot": "Бот отвечает"}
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


def _page(title: str, body: str) -> str:
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(title)}</title>
<style>
:root{{--bg:#f6f5f2;--card:#fff;--text:#1d1d1f;--muted:#6e6e73;--accent:#0a66ff;--border:#ddd;--ok:#1a7f37;--warn:#b25000}}
@media (prefers-color-scheme: dark){{:root{{--bg:#121214;--card:#1c1c1f;--text:#f2f2f3;--muted:#9a9aa1;--accent:#3a82ff;--border:#333;--ok:#4ac26b;--warn:#ffb067}}}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,sans-serif}}
main{{max-width:1100px;margin:0 auto;padding:24px 16px}} h1{{margin:0 0 16px}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:16px;margin-bottom:14px}}
.muted{{color:var(--muted)}} .ok{{color:var(--ok)}} .warn{{color:var(--warn)}}
a.btn,button{{display:inline-block;font:inherit;background:var(--accent);color:#fff;border:0;border-radius:10px;padding:9px 14px;cursor:pointer;text-decoration:none}}
select,input[type=text],textarea{{font:inherit;border:1px solid var(--border);background:var(--bg);color:var(--text);border-radius:8px;padding:6px 8px}}
textarea{{width:100%;min-height:420px;font:13px/1.45 ui-monospace,monospace}}
.row{{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center}} .acc-name{{font-weight:600;font-size:16px}}
.stats{{display:flex;gap:16px;flex-wrap:wrap;font-size:14px}} .stats b{{font-size:16px}}
</style></head><body><main>{body}</main></body></html>"""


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

    def check(token: str) -> None:
        if not settings.admin_token or not hmac.compare_digest(token, settings.admin_token):
            raise HTTPException(status_code=403)

    async def form(request: Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs((await request.body()).decode(), keep_blank_values=True).items()}

    # ------------------------------------------------------------------ подключение
    @router.get("/connect", response_class=HTMLResponse)
    async def connect(token: str = ""):
        check(token)
        missing = [n for n, v in (("META_APP_ID", settings.meta_app_id), ("IG_APP_SECRET", settings.ig_app_secret),
                                  ("PUBLIC_URL / домен Railway", settings.public_url)) if not v]
        if missing:
            return _page("Не хватает настроек", f"<h1>Не хватает настроек</h1><div class='card'>Добавьте в Railway → "
                         f"Variables: {esc(', '.join(missing))}.</div>")
        state = secrets.token_urlsafe(24)
        db.kv_set(f"connect_state:{state}", str(time.time() + STATE_TTL))
        return _page("Подключить страницы", f"""<h1>Подключить страницы студий</h1>
<div class="card"><p>Войдите <b>своим</b> Facebook — тем, который администратор страниц студий. В окне Meta отметьте
страницы, к которым привязаны Instagram студий. Новые аккаунты включатся в режиме «Только статистика».</p>
<p><a class="btn" href="{esc(fb.login_url(state))}">Continue with Facebook</a></p>
<p class="muted">В настройках Meta (Facebook Login for Business → Settings → Valid OAuth Redirect URIs) должен быть
адрес <code>{esc(fb.redirect_uri())}</code>.</p></div>
<p><a href="/admin/accounts?token={quote(token)}">← к списку аккаунтов</a></p>""")

    @router.get("/connect/callback", response_class=HTMLResponse)
    async def callback(request: Request):
        q = request.query_params
        state = q.get("state", "")
        expires = db.kv_get(f"connect_state:{state}") if state else None
        if not expires or float(expires) < time.time():
            return _page("Ссылка устарела", "<h1>Ссылка устарела</h1><div class='card'>Откройте /connect заново.</div>")
        db.execute("DELETE FROM kv WHERE key = ?", (f"connect_state:{state}",))
        if q.get("error"):
            return _page("Отменено", "<h1>Подключение отменено</h1><div class='card'>Окно Meta закрыто без разрешений.</div>")
        try:
            user_token = await fb.user_token(q.get("code", ""))
            pages = await fb.pages(user_token)
        except Exception as e:
            log.exception("connect failed")
            await service.alert(f"Подключение страниц не удалось: {esc(e)}")
            return _page("Ошибка", f"<h1>Не получилось</h1><div class='card warn'>{esc(e)}</div>")
        lines = []
        for p in pages:
            ig = p.get("instagram_business_account") or {}
            if not ig.get("id"):
                lines.append(f"<li class='muted'>{esc(p.get('name'))}: к странице не привязан Instagram, пропущена</li>")
                continue
            acc, created = db.upsert_account(str(p["id"]), p.get("name", ""), str(ig["id"]), ig.get("username", ""),
                                             p.get("access_token", ""))
            ok = await service.subscribe_account(acc) if acc.mode != "off" else True
            state_txt = "подключена" if created else "обновлена"
            sub = "" if ok else " <span class='warn'>(подписка на сообщения не удалась, см. алерт)</span>"
            lines.append(f"<li><b>{esc(acc.label)}</b> — {esc(p.get('name'))}: {state_txt}, режим "
                         f"«{MODES.get(acc.mode, acc.mode)}»{sub}</li>")
        await service.alert(f"🔗 Подключение страниц: обработано {len(pages)}.")
        return _page("Готово", f"""<h1>Страницы подключены</h1><div class="card"><ul>{''.join(lines) or '<li>Страниц не выбрано</li>'}</ul>
<p class="muted">Откройте панель аккаунтов, чтобы включить бота, задать Telegram-группу и базу знаний.</p></div>""")

    # ------------------------------------------------------------------ панель
    @router.get("/admin/accounts", response_class=HTMLResponse)
    async def accounts(token: str = ""):
        check(token)
        t = quote(token)
        cards = []
        for acc in db.list_accounts():
            st = _stats(service, acc)
            options = "".join(f"<option value='{k}'{' selected' if acc.mode == k else ''}>{v}</option>"
                              for k, v in MODES.items())
            if acc.knowledge_base:
                kb_state = "<span class='ok'>заполнена</span>"
            elif acc.id == 1:
                kb_state = "из файла knowledge_base.md"
            else:
                kb_state = "<span class='warn'>пустая</span>"
            warn = ""
            if acc.mode == "bot" and not acc.knowledge_base and acc.id != 1:
                warn = "<p class='warn'>Бот включён без базы знаний: он будет передавать все вопросы мастеру.</p>"
            group = acc.telegram_chat_id or ""
            cards.append(f"""<div class="card">
<div class="row"><span class="acc-name">{esc(acc.label)}</span><span class="muted">{esc(acc.page_name or '')} · #{acc.id}</span></div>
<div class="stats muted" style="margin:8px 0">7 дней: <span>диалогов <b>{st['dialogs']}</b></span>
<span>сообщений клиентов <b>{st['client']}</b></span><span>ответов человека <b>{st['human']}</b></span>
<span>ответов бота <b>{st['bot']}</b></span><span>без ответа &gt;24 ч <b class="{'warn' if st['unanswered'] else ''}">{st['unanswered']}</b></span></div>
<form method="post" action="/admin/accounts/{acc.id}?token={t}" class="row">
<label>Режим <select name="mode">{options}</select></label>
<label>Telegram-группа (ID) <input type="text" name="telegram_chat_id" value="{esc(group)}" placeholder="общая группа" size="16"></label>
<label>Название студии <input type="text" name="studio_name" value="{esc(acc.studio_name or '')}" size="18"></label>
<button type="submit">Сохранить</button>
<span>База знаний: {kb_state} · <a href="/admin/accounts/{acc.id}/kb?token={t}">редактировать</a></span>
</form>{warn}</div>""")
        body = (f"<h1>Аккаунты</h1><p><a class='btn' href='/connect?token={t}'>+ Подключить страницы</a> "
                f"<a href='/admin/analysis?token={t}'>Анализ переписки</a></p>"
                "<p class='muted'>ID Telegram-группы студии: добавьте бота в группу и напишите там /chatid.</p>"
                + "".join(cards))
        return _page("Аккаунты", body)

    @router.post("/admin/accounts/{account_id}")
    async def save_account(account_id: int, request: Request, token: str = ""):
        check(token)
        f = await form(request)
        acc = db.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404)
        mode = f.get("mode", acc.mode)
        if mode not in MODES:
            raise HTTPException(status_code=400, detail="bad mode")
        chat = f.get("telegram_chat_id", "").strip() or None
        if chat and not chat.lstrip("-").isdigit():
            raise HTTPException(status_code=400, detail="Telegram ID — это число вида -100…")
        db.update_account(account_id, mode=mode, telegram_chat_id=chat,
                          studio_name=f.get("studio_name", "").strip() or None)
        if mode != "off" and acc.mode == "off" and acc.page_token:
            await service.subscribe_account(db.get_account(account_id))  # type: ignore[arg-type]
        return RedirectResponse(f"/admin/accounts?token={quote(token)}", status_code=303)

    @router.get("/admin/accounts/{account_id}/kb", response_class=HTMLResponse)
    async def kb_page(account_id: int, token: str = ""):
        check(token)
        acc = db.get_account(account_id)
        if not acc:
            raise HTTPException(status_code=404)
        current = acc.knowledge_base or ""
        hint = ("Пусто: используется файл knowledge/knowledge_base.md из репозитория." if account_id == 1 and not current
                else "Цены, условия, стили, FAQ, примеры ответов мастера. Бот называет только то, что здесь написано.")
        return _page("База знаний", f"""<h1>База знаний: {esc(acc.label)}</h1>
<form method="post" action="/admin/accounts/{acc.id}/kb?token={quote(token)}" class="card">
<p class="muted">{esc(hint)} Новая версия начинает работать сразу.</p>
<textarea name="knowledge_base">{esc(current)}</textarea>
<p><button type="submit">Сохранить</button> <a href="/admin/accounts?token={quote(token)}">отмена</a></p></form>""")

    @router.post("/admin/accounts/{account_id}/kb")
    async def kb_save(account_id: int, request: Request, token: str = ""):
        check(token)
        if not db.get_account(account_id):
            raise HTTPException(status_code=404)
        text = (await form(request)).get("knowledge_base", "").strip()
        db.update_account(account_id, knowledge_base=text or None)
        if account_id == 1 and service.learner:
            service.learner.apply()  # промпт аккаунта 1 по умолчанию
        return RedirectResponse(f"/admin/accounts?token={quote(token)}", status_code=303)

    return router
