"""Язык служебных страниц (админка): русский или английский.

Язык берётся из ?lang=ru|en (и запоминается в cookie), иначе из cookie, иначе русский.
Английский нужен, чтобы показывать админку проверяющим Meta (App Review).
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response

LANGS = ("ru", "en")
COOKIE = "admin_lang"

STRINGS: dict[str, dict[str, str]] = {
    # общие
    "save": {"ru": "Сохранить", "en": "Save"},
    "cancel": {"ru": "Отмена", "en": "Cancel"},
    "edit": {"ru": "редактировать", "en": "edit"},
    "missing_title": {"ru": "Не хватает настроек", "en": "Settings missing"},
    "missing_body": {"ru": "Добавьте в Railway → Variables: {names}.", "en": "Add to Railway → Variables: {names}."},
    # шапка и вход
    "nav_accounts": {"ru": "Аккаунты", "en": "Accounts"},
    "nav_connect": {"ru": "Подключение", "en": "Connect"},
    "nav_analysis": {"ru": "Анализ", "en": "Analysis"},
    "nav_playground": {"ru": "Тестовый чат", "en": "Test chat"},
    "logout": {"ru": "Выйти", "en": "Log out"},
    "login_title": {"ru": "Вход в {name}", "en": "Sign in to {name}"},
    "login_sub": {"ru": "Панель агентства: аккаунты студий, подключение страниц, статистика.",
                  "en": "Agency dashboard: studio accounts, Page connections and statistics."},
    "login_password": {"ru": "Пароль", "en": "Password"},
    "login_btn": {"ru": "Войти", "en": "Sign in"},
    "login_wrong": {"ru": "Неверный пароль.", "en": "Wrong password."},
    "login_locked": {"ru": "Слишком много попыток. Попробуйте через 15 минут.",
                     "en": "Too many attempts. Try again in 15 minutes."},
    # аккаунты
    "accounts_sub": {"ru": "Подключённые страницы студий и статистика за 7 дней.",
                     "en": "Connected studio Pages and statistics for the last 7 days."},
    "no_accounts": {"ru": "Пока нет подключённых страниц.", "en": "No Pages connected yet."},
    "no_accounts_reviewer": {"ru": "Подключите свою страницу кнопкой «+ Подключить страницы».",
                             "en": "Connect your Page with the “+ Connect Pages” button to start."},
    "accounts_sub_reviewer": {"ru": "Страницы, которые подключили вы, и статистика за 7 дней.",
                              "en": "The Pages you connected and statistics for the last 7 days."},
    "replies": {"ru": "Ответы", "en": "Replies"},
    "replies_review": {"ru": "Черновик на проверку в Telegram", "en": "Staff review drafts in Telegram"},
    "replies_auto": {"ru": "Отправлять сразу", "en": "Send automatically"},
    "ice_breakers": {"ru": "Кнопки быстрых вопросов в Direct", "en": "Ice breaker buttons in Direct"},
    "reviewer_tag": {"ru": "подключил проверяющий Meta", "en": "connected by a Meta reviewer"},
    "ib_set": {"ru": "Кнопки быстрых вопросов отправлены в Meta ({when}). Видны в приложении Instagram в новом диалоге.",
               "en": "Ice breakers sent to Meta ({when}). They show in the Instagram app in a new conversation."},
    "ib_error": {"ru": "Meta не приняла кнопки быстрых вопросов ({when})", "en": "Meta rejected the ice breakers ({when})"},
    "ib_wait": {"ru": "Кнопки быстрых вопросов появятся, когда включите «Бот отвечает».",
                "en": "Ice breakers will be set when the mode is “Assistant replies”."},
    "ib_unknown": {"ru": "Кнопки ещё не отправлялись: снимите и снова поставьте галочку, нажмите «Сохранить».",
                   "en": "Ice breakers have not been sent yet: untick and tick the box again and click Save."},
    "disconnect": {"ru": "Отключить", "en": "Disconnect"},
    "disconnect_confirm": {"ru": "Отключить {label}? Бот перестанет получать сообщения, а переписка, статистика и "
                                 "настройки этой страницы будут удалены. Подключить снова можно через «Подключение».",
                           "en": "Disconnect {label}? The assistant will stop receiving messages, and this Page's "
                                 "conversations, statistics and settings will be deleted. You can connect it again later."},
    "disconnect_main": {"ru": "Основной аккаунт отключается только через настройки сервера.",
                        "en": "The main account can only be disconnected in the server settings."},
    "kb_sample": {"ru": "Вставить пример", "en": "Insert sample"},
    "accounts": {"ru": "Аккаунты", "en": "Accounts"},
    "connect_pages_btn": {"ru": "+ Подключить страницы", "en": "+ Connect Pages"},
    "analysis_link": {"ru": "Анализ переписки", "en": "Conversation analysis"},
    "chatid_hint": {"ru": "ID Telegram-группы студии: добавьте бота в группу и напишите там /chatid.",
                    "en": "Studio Telegram group ID: add the bot to the group and send /chatid there."},
    "account_n": {"ru": "аккаунт #{n}", "en": "account #{n}"},
    "days7": {"ru": "7 дней:", "en": "Last 7 days:"},
    "st_dialogs": {"ru": "диалогов", "en": "conversations"},
    "st_client": {"ru": "сообщений клиентов", "en": "client messages"},
    "st_human": {"ru": "ответов человека", "en": "human replies"},
    "st_bot": {"ru": "ответов бота", "en": "assistant replies"},
    "st_unanswered": {"ru": "без ответа &gt;24 ч", "en": "unanswered &gt;24 h"},
    "mode": {"ru": "Режим", "en": "Mode"},
    "mode_off": {"ru": "Выключен", "en": "Off"},
    "mode_observe": {"ru": "Только статистика", "en": "Statistics only"},
    "mode_bot": {"ru": "Бот отвечает", "en": "Assistant replies"},
    "tg_group": {"ru": "Telegram-группа (ID)", "en": "Telegram group (ID)"},
    "tg_placeholder": {"ru": "общая группа", "en": "shared group"},
    "studio_name": {"ru": "Название студии", "en": "Studio name"},
    "kb": {"ru": "База знаний", "en": "Knowledge base"},
    "kb_filled": {"ru": "заполнена", "en": "filled in"},
    "kb_file": {"ru": "из файла knowledge_base.md", "en": "from knowledge_base.md"},
    "kb_empty": {"ru": "пустая", "en": "empty"},
    "kb_warn": {"ru": "Бот включён без базы знаний: он будет передавать все вопросы мастеру.",
                "en": "The assistant is on without a knowledge base: it will hand every question to the artist."},
    "kb_title": {"ru": "База знаний: {label}", "en": "Knowledge base: {label}"},
    "kb_hint_file": {"ru": "Пусто: используется файл knowledge/knowledge_base.md из репозитория.",
                     "en": "Empty: the knowledge/knowledge_base.md file from the repository is used."},
    "kb_hint": {"ru": "Цены, условия, стили, FAQ, примеры ответов мастера. Бот называет только то, что здесь написано.",
                "en": "Prices, policies, styles, FAQ, examples of the artist's replies. The assistant only states what is written here."},
    "kb_live": {"ru": "Новая версия начинает работать сразу.", "en": "The new version takes effect immediately."},
    "bad_chat": {"ru": "Telegram ID — это число вида -100…", "en": "A Telegram ID is a number like -100…"},
    # подключение
    "connect_title": {"ru": "Подключить страницы студий", "en": "Connect studio Pages"},
    "connect_body": {"ru": "Войдите <b>своим</b> Facebook — тем, который администратор страниц студий. В окне Meta выберите "
                           "бизнес студии, её Facebook-страницу и привязанный Instagram. Meta попросит явно разрешить "
                           "приложению управлять этими ресурсами бизнеса: без этого разрешения подключить студию нельзя. "
                           "Новые аккаунты включатся в режиме «Только статистика».",
                     "en": "Sign in with <b>your</b> Facebook account, the one that is an admin of the studios' Pages. In the Meta "
                           "window, select the studio's business, its Facebook Page and the linked Instagram account. Meta "
                           "will ask you to explicitly allow the app to manage these business assets; the studio cannot be "
                           "connected without this permission. New accounts start in “Statistics only” mode."},
    "connect_body_reviewer": {"ru": "Войдите своим Facebook и выберите бизнес, Facebook-страницу и привязанный к ней "
                                    "профессиональный аккаунт Instagram. Meta попросит явно разрешить приложению управлять "
                                    "этими ресурсами бизнеса: без этого разрешения подключить страницу нельзя. "
                                    "Затем включите бота на странице аккаунтов.",
                              "en": "Sign in with your Facebook account and select the business, the Facebook Page and the "
                                    "Instagram professional account linked to it. Meta will ask you to explicitly allow the "
                                    "app to manage these business assets; the Page cannot be connected without this "
                                    "permission. Then turn on the assistant on the Accounts page."},
    "connect_redirect": {"ru": "В настройках Meta (Facebook Login for Business → Settings → Valid OAuth Redirect URIs) должен быть адрес",
                         "en": "Meta settings (Facebook Login for Business → Settings → Valid OAuth Redirect URIs) must include"},
    "back_to_accounts": {"ru": "← к списку аккаунтов", "en": "← back to accounts"},
    "expired_title": {"ru": "Ссылка устарела", "en": "Link expired"},
    "expired_body": {"ru": "Откройте /connect заново.", "en": "Open /connect again."},
    "cancelled_title": {"ru": "Подключение отменено", "en": "Connection cancelled"},
    "cancelled_body": {"ru": "Окно Meta закрыто без разрешений.", "en": "The Meta window was closed without granting permissions."},
    "error_title": {"ru": "Не получилось", "en": "Something went wrong"},
    "done_title": {"ru": "Страницы подключены", "en": "Pages connected"},
    "no_ig": {"ru": "к странице не привязан Instagram, пропущена", "en": "no Instagram account linked, skipped"},
    "connected": {"ru": "подключена", "en": "connected"},
    "updated": {"ru": "обновлена", "en": "updated"},
    "mode_is": {"ru": "режим", "en": "mode"},
    "sub_failed": {"ru": "(подписка на сообщения не удалась, см. алерт)", "en": "(webhook subscription failed, see alert)"},
    "none_title": {"ru": "Instagram не подключён", "en": "No Instagram account connected"},
    "none_connected": {"ru": "Мы находим Instagram через Facebook-страницу, к которой он привязан. Нажмите «+ Подключить страницы» "
                             "ещё раз и в окне Meta отметьте и аккаунт Instagram, и Facebook-страницу, к которой он привязан "
                             "(в Instagram: Редактировать профиль → Страница). Если отметить только Instagram, подключать нечего.",
                       "en": "We find the Instagram account through the Facebook Page it is linked to. Click “+ Connect Pages” "
                             "again and, in the Meta window, select both the Instagram account and the Facebook Page it is "
                             "linked to (in Instagram: Edit profile → Page). Selecting only the Instagram account is not enough."},
    "no_pages": {"ru": "Страниц не выбрано", "en": "No Pages selected"},
    "done_hint": {"ru": "Откройте панель аккаунтов, чтобы включить бота, задать Telegram-группу и базу знаний.",
                  "en": "Open the accounts panel to turn on the assistant, set the Telegram group and the knowledge base."},
    "open_accounts": {"ru": "Открыть аккаунты", "en": "Open accounts"},
    # анализ
    "an_title": {"ru": "Анализ переписки и черновики базы знаний", "en": "Conversation analysis and knowledge base drafts"},
    "an_api": {"ru": "Из Instagram через API", "en": "From Instagram via the API"},
    "an_zip": {"ru": "Из ZIP-выгрузки Instagram", "en": "From an Instagram ZIP export"},
    "an_max": {"ru": "Диалогов, не больше", "en": "Max conversations"},
    "an_limit": {"ru": "Лимит расходов, $", "en": "Spending limit, $"},
    "an_run": {"ru": "Запустить анализ", "en": "Run analysis"},
    "an_upload": {"ru": "Загрузить и запустить", "en": "Upload and run"},
    "an_api_hint": {"ru": "Сервер загрузит последние диалоги (по ~20 последних сообщений в каждом), уберёт имена, ники, телефоны "
                          "и ссылки, отбросит личные диалоги и составит черновики. Сырая переписка не сохраняется. "
                          "Если оценка расходов выше лимита, анализ остановится до вызова модели.",
                    "en": "The server loads recent conversations (about 20 latest messages each), removes names, usernames, "
                          "phone numbers and links, drops personal conversations and writes drafts. Raw messages are not "
                          "stored. If the cost estimate exceeds the limit, the analysis stops before calling the model."},
    "an_zip_hint": {"ru": "Если API не отдаёт переписку (большая история, таймауты Meta), загрузите выгрузку: Instagram мастера → "
                          "Центр аккаунтов → Ваша информация и разрешения → Экспорт информации → только «Сообщения», за всё "
                          "время, формат JSON, низкое качество медиа. Архив разбирается на сервере и сразу удаляется.",
                    "en": "If the API does not return the history (large inbox, Meta timeouts), upload an export: the artist's "
                          "Instagram → Accounts Center → Your information and permissions → Export your information → "
                          "Messages only, all time, JSON format, low media quality. The archive is parsed on the server and "
                          "deleted right away."},
    "an_running": {"ru": "Идёт анализ…", "en": "Analysis in progress…"},
    "an_autoreload": {"ru": "Страница обновится сама.", "en": "This page refreshes automatically."},
    "an_error": {"ru": "Ошибка", "en": "Error"},
    "an_too_much": {"ru": "Уменьшите число диалогов или поднимите лимит.", "en": "Reduce the number of conversations or raise the limit."},
    "an_result": {"ru": "Результат от {when}, @{account}", "en": "Result of {when}, @{account}"},
    "an_counts": {"ru": "Диалогов загружено: {n}. Про тату: {t}, прочих: {p}. Потрачено: ${c}.",
                  "en": "Conversations loaded: {n}. About tattoos: {t}, other: {p}. Spent: ${c}."},
    "an_drafts_hint": {"ru": "Это черновики: проверьте цены и условия с мастером, прежде чем бот начнёт ими пользоваться.",
                       "en": "These are drafts: check prices and policies with the artist before the assistant uses them."},
    "an_kb": {"ru": "Черновик базы знаний", "en": "Knowledge base draft"},
    "an_style": {"ru": "Стиль мастера", "en": "Artist's writing style"},
    "an_tests": {"ru": "Тестовые вопросы", "en": "Test questions"},
    "an_personal": {"ru": "Возможные личные контакты", "en": "Possible personal contacts"},
    "an_personal_hint": {"ru": "Диалоги не про тату. Проверьте список и отправьте нужные в Telegram командой /personal @ник.",
                         "en": "Conversations not about tattoos. Review the list and send the ones you want to Telegram with /personal @username."},
    "an_choose": {"ru": "Выберите файл .zip", "en": "Choose a .zip file"},
    "an_uploading": {"ru": "Загрузка", "en": "Uploading"},
    "an_upload_err": {"ru": "Ошибка загрузки", "en": "Upload error"},
    "an_net_err": {"ru": "Сеть оборвалась, попробуйте ещё раз", "en": "Network error, please try again"},
}


def lang_of(request: Request) -> str:
    q = request.query_params.get("lang")
    if q in LANGS:
        return q
    c = request.cookies.get(COOKIE)
    return c if c in LANGS else "ru"


def t(lang: str, key: str, **kw: object) -> str:
    entry = STRINGS.get(key)
    text = (entry.get(lang) or entry["ru"]) if entry else key
    return text.format(**kw) if kw else text


def remember(request: Request, response: Response) -> Response:
    """Запоминает язык, если он пришёл в ?lang=."""
    q = request.query_params.get("lang")
    if q in LANGS:
        response.set_cookie(COOKIE, q, max_age=365 * 86400, samesite="lax", httponly=True)
    return response


def brand(request: Request | None) -> str:
    """Название сервиса (BOT_NAME) — заголовок FastAPI-приложения."""
    title = getattr(getattr(request, "app", None), "title", "") if request else ""
    return title if title and title != "FastAPI" else "IdeAAds"


def switcher(request: Request) -> str:
    """Ссылки RU / EN на ту же страницу с теми же параметрами."""
    current = lang_of(request)
    params = {k: v for k, v in request.query_params.items() if k != "lang"}
    parts = []
    for code in LANGS:
        query = "&".join(f"{k}={quote(v)}" for k, v in {**params, "lang": code}.items())
        label = code.upper()
        parts.append(f"<b>{label}</b>" if code == current else f'<a href="{request.url.path}?{query}">{label}</a>')
    return f'<div class="lang">{" · ".join(parts)}</div>'
