"""Общий вид страниц сервиса и вход в панель агентства.

Один стиль для всех страниц: публичных (главная, политика, удаление данных) и панели агентства
(аккаунты, подключение страниц, анализ, тестовый чат).

Вход: /login с паролем ADMIN_TOKEN (или PLAYGROUND_TOKEN). После входа ставится подписанная cookie
на 30 дней, и пароль больше не нужен в адресе. Старые ссылки с ?token=… работают: сервер ставит
cookie и сразу убирает пароль из адресной строки. Смена пароля завершает все сессии.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .config import Settings
from .i18n import brand, lang_of, remember, switcher, t
from .telegram import esc

SESSION_COOKIE = "ideaads_session"
SESSION_TTL = 30 * 86400
MAX_FAILS = 10  # неудачных попыток входа с одного адреса за FAIL_WINDOW
FAIL_WINDOW = 900

CSS = """
:root{--bg:#f6f6f3;--surface:#fff;--surface-2:#f1f1ed;--text:#17171a;--muted:#686870;--border:#e3e3de;
--accent:#3d5afe;--accent-2:#7c4dff;--accent-text:#fff;--accent-soft:#eceffe;--ok:#1b7f3b;--ok-soft:#e6f4ea;
--warn:#a85300;--warn-soft:#fdf1e3;--off:#8a8a92;--off-soft:#efefec;--shadow:0 1px 2px rgba(0,0,0,.04),0 4px 16px rgba(0,0,0,.04)}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#0e0e11;--surface:#17171b;--surface-2:#1f1f24;
--text:#ececef;--muted:#9b9ba4;--border:#2a2a31;--accent:#6f86ff;--accent-2:#a184ff;--accent-text:#fff;--accent-soft:#1d2340;
--ok:#5cc97d;--ok-soft:#15301f;--warn:#ffb35c;--warn-soft:#33240f;--off:#8a8a92;--off-soft:#232328;--shadow:none}}
:root[data-theme="dark"]{--bg:#0e0e11;--surface:#17171b;--surface-2:#1f1f24;--text:#ececef;--muted:#9b9ba4;--border:#2a2a31;
--accent:#6f86ff;--accent-2:#a184ff;--accent-text:#fff;--accent-soft:#1d2340;--ok:#5cc97d;--ok-soft:#15301f;--warn:#ffb35c;
--warn-soft:#33240f;--off:#8a8a92;--off-soft:#232328;--shadow:none}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--accent);text-decoration:none} a:hover{text-decoration:underline}
h1{font-size:26px;line-height:1.25;margin:0 0 6px;letter-spacing:-.01em} h2{font-size:18px;margin:0 0 10px}
h3{font-size:15px;margin:0 0 6px} p{margin:0 0 12px} code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;
background:var(--surface-2);padding:2px 6px;border-radius:6px;word-break:break-all}
.wrap{max-width:1080px;margin:0 auto;padding:0 16px}
.wrap.narrow{max-width:760px}
.top{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--surface) 88%,transparent);
backdrop-filter:saturate(1.4) blur(10px);border-bottom:1px solid var(--border)}
.top-in{display:flex;align-items:center;gap:20px;min-height:58px;flex-wrap:wrap}
.logo{display:flex;align-items:center;gap:9px;font-weight:700;font-size:17px;color:var(--text);letter-spacing:-.01em}
.logo:hover{text-decoration:none}
.mark{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,var(--accent),var(--accent-2));
display:grid;place-items:center;color:#fff;font-size:12px;font-weight:800;letter-spacing:.02em}
.nav{display:flex;gap:4px;flex:1;overflow-x:auto;scrollbar-width:none}
.nav a{color:var(--muted);padding:7px 11px;border-radius:9px;white-space:nowrap;font-weight:500}
.nav a:hover{background:var(--surface-2);color:var(--text);text-decoration:none}
.nav a.on{background:var(--accent-soft);color:var(--accent)}
.top-right{display:flex;align-items:center;gap:12px;margin-left:auto}
.lang{font-size:13px;color:var(--muted)} .lang a{color:var(--muted)} .lang b{color:var(--text)}
main{padding:28px 0 56px}
.head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:20px}
.sub{color:var(--muted);margin:0}
.card{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:20px;margin-bottom:16px;
box-shadow:var(--shadow)}
.muted{color:var(--muted)} .ok{color:var(--ok)} .warn{color:var(--warn)} .small{font-size:13px}
.btn,button{display:inline-flex;align-items:center;justify-content:center;gap:8px;font:inherit;font-weight:600;
background:var(--accent);color:var(--accent-text);border:1px solid transparent;border-radius:11px;padding:9px 16px;
cursor:pointer;text-decoration:none;line-height:1.3}
.btn:hover,button:hover{filter:brightness(1.06);text-decoration:none}
.btn.ghost,button.ghost{background:transparent;color:var(--text);border-color:var(--border)}
.btn.ghost:hover,button.ghost:hover{background:var(--surface-2)}
.btn.sm,button.sm{padding:6px 11px;font-size:13px;border-radius:9px}
button.danger,.btn.danger{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 40%,transparent)}
.row-between{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-top:14px}
.row-between form{margin:0}
.btn.fb{background:#1877f2;color:#fff}
label{display:flex;flex-direction:column;gap:5px;font-size:13px;color:var(--muted);font-weight:500}
input[type=text],input[type=password],input[type=number],select,textarea{font:inherit;font-size:15px;color:var(--text);
background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:9px 11px;min-width:0}
input:focus,select:focus,textarea:focus{outline:2px solid color-mix(in srgb,var(--accent) 35%,transparent);
border-color:var(--accent)}
textarea{width:100%;min-height:420px;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
label.check{justify-content:flex-end;padding-bottom:10px} label.check span{display:flex;gap:8px;align-items:center;color:var(--text);font-size:14px}
.grid-form{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;align-items:end}
.acc{display:flex;gap:10px 14px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
.acc>div:nth-child(2){flex:1;min-width:0}
.avatar{width:42px;height:42px;border-radius:12px;background:var(--accent-soft);color:var(--accent);display:grid;
place-items:center;font-weight:700;font-size:17px;flex:none}
.acc-name{font-weight:650;font-size:16px} .acc-meta{color:var(--muted);font-size:13px}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600;padding:3px 9px;border-radius:999px;
margin-left:auto;white-space:nowrap}
.badge::before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}
.badge.bot{background:var(--ok-soft);color:var(--ok)} .badge.observe{background:var(--accent-soft);color:var(--accent)}
.badge.off{background:var(--off-soft);color:var(--off)}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:8px;margin:0 0 16px}
.stat{background:var(--surface-2);border-radius:11px;padding:9px 12px}
.stat b{display:block;font-size:20px;line-height:1.2} .stat span{color:var(--muted);font-size:12px}
.stat.alert b{color:var(--warn)}
.note{background:var(--warn-soft);color:var(--warn);border-radius:10px;padding:9px 12px;font-size:14px;margin:12px 0 0}
.list{list-style:none;margin:0 0 14px;padding:0} .list li{padding:10px 0;border-bottom:1px solid var(--border)}
.list li:last-child{border-bottom:0}
.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.center{min-height:calc(100vh - 59px);display:grid;place-items:center;padding:24px 16px}
.login{width:100%;max-width:380px}
.login .mark{width:44px;height:44px;border-radius:13px;font-size:17px;margin-bottom:16px}
.login form{display:flex;flex-direction:column;gap:14px;margin-top:18px}
.login button{width:100%;padding:11px}
.error{background:var(--warn-soft);color:var(--warn);border-radius:10px;padding:9px 12px;font-size:14px}
.hero{padding:56px 0 24px}
.hero h1{font-size:clamp(30px,5vw,44px);margin-bottom:14px}
.hero p{font-size:18px;color:var(--muted);max-width:640px}
.features{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin:28px 0}
.section{margin:44px 0 0} .section>h2{font-size:24px;margin-bottom:16px;letter-spacing:-.01em}
.steps{list-style:none;margin:0;padding:0;display:grid;gap:12px;counter-reset:step}
.steps li{counter-increment:step;display:grid;grid-template-columns:36px 1fr;gap:4px 14px;background:var(--surface);
border:1px solid var(--border);border-radius:16px;padding:16px 18px;box-shadow:var(--shadow)}
.steps li::before{content:counter(step);grid-row:span 2;width:32px;height:32px;border-radius:10px;display:grid;place-items:center;
background:var(--accent-soft);color:var(--accent);font-weight:700}
.steps h3{margin:4px 0 0} .steps p{margin:0;color:var(--muted)}
.faq details{background:var(--surface);border:1px solid var(--border);border-radius:14px;margin-bottom:10px;box-shadow:var(--shadow)}
.faq summary{cursor:pointer;list-style:none;padding:15px 18px;font-weight:600;display:flex;justify-content:space-between;gap:12px}
.faq summary::-webkit-details-marker{display:none}
.faq summary::after{content:"+";color:var(--muted);font-weight:400;font-size:20px;line-height:1}
.faq details[open] summary::after{content:"–"}
.faq details p{margin:0;padding:0 18px 16px;color:var(--muted)}
.doc h2{margin-top:28px} .doc p,.doc li{color:var(--text)} .doc ul{padding-left:20px}
.foot{border-top:1px solid var(--border);padding:22px 0 40px;color:var(--muted);font-size:13px}
.foot a{color:var(--muted)}
@media (max-width:640px){.top-in{gap:8px;padding:8px 0}.nav{order:3;flex-basis:100%}h1{font-size:22px}
.card{padding:16px}.hero{padding:32px 0 8px}}
"""

NAV = (("accounts", "/admin/accounts", "nav_accounts"), ("inbox", "/admin/inbox", "nav_inbox"),
       ("connect", "/connect", "nav_connect"), ("review", "/admin/review", "nav_review"),
       ("analysis", "/admin/analysis", "nav_analysis"), ("playground", "/playground", "nav_playground"))
REVIEWER_NAV = ("accounts", "inbox", "connect")  # проверяющим Meta: только свои аккаунты, их диалоги и подключение
ADMIN, REVIEWER = "admin", "reviewer"


def _doc(lang: str, title: str, header: str, body: str, footer: str = "") -> str:
    return (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{title}</title><style>{CSS}</style></head><body>{header}{body}{footer}</body></html>")


def admin_header(request: Request, active: str = "", role: str = ADMIN) -> str:
    lg = lang_of(request)
    links = "".join(f'<a href="{href}"{" class=on" if key == active else ""}>{t(lg, label)}</a>'
                    for key, href, label in NAV if role == ADMIN or key in REVIEWER_NAV)
    return (f'<header class="top"><div class="wrap top-in">'
            f'<a class="logo" href="/admin/accounts"><span class="mark">IA</span>{esc(brand(request))}</a>'
            f'<nav class="nav">{links}</nav>'
            f'<div class="top-right">{switcher(request)}<a class="btn ghost sm" href="/logout">{t(lg, "logout")}</a></div>'
            f"</div></header>")


def public_header(name: str, right: str = "") -> str:
    return (f'<header class="top"><div class="wrap top-in">'
            f'<a class="logo" href="/"><span class="mark">IA</span>{esc(name)}</a>'
            f'<div class="top-right">{right}</div></div></header>')


def public_footer(settings: Settings) -> str:
    operator = esc(settings.trade_name or settings.legal_name)
    year = time.gmtime().tm_year
    return (f'<footer class="foot"><div class="wrap">© {year} {operator} · '
            f'<a href="/privacy">Privacy Policy</a> · <a href="/data-deletion">Data deletion</a></div></footer>')


def page(request: Request, title: str, body: str, active: str = "", narrow: bool = False,
         role: str = ADMIN) -> HTMLResponse:
    """Страница панели агентства: шапка с разделами, язык, выход."""
    lg = lang_of(request)
    html = _doc(lg, f"{esc(title)} · {esc(brand(request))}", admin_header(request, active, role),
                f'<main><div class="wrap{" narrow" if narrow else ""}">{body}</div></main>')
    return remember(request, HTMLResponse(html))


def public_html(settings: Settings, title: str, body: str, narrow: bool = True, footer: bool = True,
                header_right: str = "") -> str:
    name = settings.bot_name
    return _doc("en", esc(title), public_header(name, header_right),
                f'<main><div class="wrap{" narrow" if narrow else ""}">{body}</div></main>',
                public_footer(settings) if footer else "")


# ---------------------------------------------------------------------------- вход
def _key(settings: Settings) -> bytes:
    secret = f"{settings.admin_token}\0{settings.reviewer_token}".encode()
    return hashlib.sha256(b"ideaads-session:" + secret).digest()


def _sign(settings: Settings, payload: str) -> str:
    return hmac.new(_key(settings), payload.encode(), hashlib.sha256).hexdigest()


def make_session(settings: Settings, role: str = ADMIN, now: float | None = None) -> str:
    payload = f"{role}.{int((now or time.time()) + SESSION_TTL)}"
    return f"{payload}.{_sign(settings, payload)}"


def session_role(settings: Settings, value: str | None, now: float | None = None) -> str | None:
    if not value or value.count(".") != 2:
        return None
    role, exp, sig = value.split(".")
    if role not in (ADMIN, REVIEWER) or not exp.isdigit() or int(exp) < (now or time.time()):
        return None
    if role == ADMIN and not settings.admin_token or role == REVIEWER and not settings.reviewer_token:
        return None
    return role if hmac.compare_digest(sig, _sign(settings, f"{role}.{exp}")) else None


def session_ok(settings: Settings, value: str | None, now: float | None = None) -> bool:
    return session_role(settings, value, now) == ADMIN


def token_ok(settings: Settings, token: str | None) -> bool:
    return bool(settings.admin_token and token and hmac.compare_digest(token, settings.admin_token))


def password_role(settings: Settings, password: str) -> str | None:
    if token_ok(settings, password):
        return ADMIN
    if settings.reviewer_token and password and hmac.compare_digest(password, settings.reviewer_token):
        return REVIEWER
    return None


def role_of(request: Request, settings: Settings) -> str | None:
    return session_role(settings, request.cookies.get(SESSION_COOKIE))


def authed(request: Request, settings: Settings) -> bool:
    """Вошёл сотрудник агентства (не проверяющий)."""
    return role_of(request, settings) == ADMIN


def _secure(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def set_session(request: Request, response: Response, settings: Settings, role: str = ADMIN) -> Response:
    response.set_cookie(SESSION_COOKIE, make_session(settings, role), max_age=SESSION_TTL, httponly=True,
                        samesite="lax", secure=_secure(request), path="/")
    return response


def _clean_url(request: Request) -> str:
    params = {k: v for k, v in request.query_params.items() if k != "token"}
    return request.url.path + (f"?{urlencode(params)}" if params else "")


def guard(request: Request, settings: Settings, allow: tuple[str, ...] = (ADMIN,)) -> Response | None:
    """Для страниц (GET). None — можно показывать. Иначе ответ: на вход или на адрес без пароля."""
    token = request.query_params.get("token")
    if token and token_ok(settings, token):
        # Пароль из адреса превращаем в cookie и убираем из адресной строки.
        return remember(request, set_session(request, RedirectResponse(_clean_url(request), status_code=303), settings))
    role = role_of(request, settings)
    if role in allow:
        return None
    if role is not None:
        return RedirectResponse("/admin/accounts", status_code=303)  # раздел не для этой роли
    return RedirectResponse(f"/login?next={quote(_clean_url(request), safe='')}", status_code=303)


def require(request: Request, settings: Settings, token: str | None = None,
            allow: tuple[str, ...] = (ADMIN,)) -> str:
    """Для действий (POST, API): cookie сессии нужной роли или пароль агентства, иначе 403. Возвращает роль."""
    role = role_of(request, settings)
    if role in allow:
        return role  # type: ignore[return-value]
    if token_ok(settings, token or request.query_params.get("token")):
        return ADMIN
    raise HTTPException(status_code=403)


def _safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/admin/accounts"


def build_router(settings: Settings) -> APIRouter:
    router = APIRouter()
    fails: dict[str, list[float]] = {}

    def login_page(request: Request, nxt: str, error: str = "", status: int = 200) -> HTMLResponse:
        lg = lang_of(request)
        err = f'<div class="error">{error}</div>' if error else ""
        body = f"""<div class="center"><div class="card login">
<div class="mark">IA</div>
<h1>{t(lg, 'login_title', name=esc(brand(request)))}</h1>
<p class="sub">{t(lg, 'login_sub')}</p>
<form method="post" action="/login">
{err}
<input type="hidden" name="next" value="{esc(nxt)}">
<label>{t(lg, 'login_password')}<input type="password" name="password" autocomplete="current-password" autofocus required></label>
<button type="submit">{t(lg, 'login_btn')}</button>
</form></div></div>"""
        html = _doc(lg, f"{t(lg, 'login_btn')} · {esc(brand(request))}", public_header(brand(request), switcher(request)), body)
        return remember(request, HTMLResponse(html, status_code=status))

    @router.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request, next: str = ""):  # noqa: A002
        if not settings.admin_token and not settings.reviewer_token:
            raise HTTPException(status_code=404)
        if role_of(request, settings):
            return RedirectResponse(_safe_next(next), status_code=303)
        return login_page(request, _safe_next(next))

    @router.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        if not settings.admin_token and not settings.reviewer_token:
            raise HTTPException(status_code=404)
        from urllib.parse import parse_qs

        form = {k: v[0] for k, v in parse_qs((await request.body()).decode(), keep_blank_values=True).items()}
        nxt = _safe_next(form.get("next"))
        ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "?")
        now = time.time()
        recent = [x for x in fails.get(ip, []) if now - x < FAIL_WINDOW]
        lg = lang_of(request)
        if len(recent) >= MAX_FAILS:
            fails[ip] = recent
            return login_page(request, nxt, t(lg, "login_locked"), status=429)
        role = password_role(settings, form.get("password", ""))
        if role is None:
            recent.append(now)
            fails[ip] = recent
            return login_page(request, nxt, t(lg, "login_wrong"), status=401)
        fails.pop(ip, None)
        if role == REVIEWER and not nxt.startswith(("/admin/accounts", "/admin/inbox", "/connect")):
            nxt = "/admin/accounts"
        return set_session(request, RedirectResponse(nxt, status_code=303), settings, role)

    @router.get("/logout")
    async def logout(request: Request):
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    return router
