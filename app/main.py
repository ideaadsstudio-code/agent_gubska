"""HTTP-слой: webhook Instagram, webhook Telegram, политика конфиденциальности."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .agent import Agent, load_prompt_template, load_system_prompt
from .classifier import TopicClassifier
from .config import Settings
from .db import Database
from .images import ImageStore
from .instagram import InstagramClient, verify_signature
from .learning import Learner
from .admin_accounts import build_router as build_admin_accounts
from .admin_analysis import build_router as build_admin_analysis
from .ig_auth import build_router as build_ig_auth
from .playground import build_router as build_playground
from .service import Service
from .telegram import TelegramClient, esc

log = logging.getLogger(__name__)

POLICY_DATE = "30 November 2026"  # менять при каждой правке текста политики


def build_service(settings: Settings) -> Service:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # HTTP-библиотеки пишут в лог полный адрес запроса, а в адресах Telegram и Meta бывают токены.
    for noisy in ("httpx2", "httpx", "httpcore", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    db = Database(settings.db_path)
    # ANTHROPIC_API_KEY читается SDK из окружения.
    client = anthropic.AsyncAnthropic(max_retries=2)
    base_prompt = load_system_prompt(settings)
    agent = Agent(settings, client, base_prompt)
    def default_token() -> str:
        acc = db.get_account(1)
        return (acc.page_token if acc and acc.page_token else None) or db.kv_get("ig_token") or settings.ig_access_token

    ig = InstagramClient(default_token, settings.graph_api_version, mode=settings.ig_api_mode)
    tg = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)

    def ig_factory(acc):
        # Токен читается из базы при каждом запросе: после переподключения страницы подхватится новый.
        return InstagramClient(lambda: (db.get_account(acc.id).page_token or ""), settings.graph_api_version,
                               http=ig.http, mode="facebook")

    def tg_factory(chat_id: str):
        return TelegramClient(settings.telegram_bot_token, chat_id, http=tg.http)
    images = ImageStore(client, settings.retention_days) if settings.attach_images else None
    classifier = TopicClassifier(client, settings.classifier_model) if settings.topic_filter else None
    service = Service(settings, db, agent, ig, tg, images=images, classifier=classifier,
                      ig_factory=ig_factory, tg_factory=tg_factory, prompt_template=load_prompt_template(settings))
    service.learner = Learner(service, base_prompt)
    service.learner.apply()  # выученные и принятые правила — в системный промпт
    return service


async def _scheduler(service: Service) -> None:
    while True:
        try:
            await service.tick()
        except Exception:
            log.exception("scheduler tick failed")
        await asyncio.sleep(60)


def create_app(settings: Settings | None = None, service: Service | None = None, run_scheduler: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    service = service or build_service(settings)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_scheduler:
            await service.register_webhooks()
        task = asyncio.create_task(_scheduler(service)) if run_scheduler else None
        yield
        if task:
            task.cancel()
        await service.drain()

    app = FastAPI(title=settings.bot_name, lifespan=lifespan)
    app.state.service = service
    app.include_router(build_playground(settings, service.agent, service.classifier, service.db))
    app.include_router(build_ig_auth(settings, service))
    app.include_router(build_admin_analysis(settings, service))
    app.include_router(build_admin_accounts(settings, service))

    if settings.playground_token and not settings.playground_token.isalnum():
        log.warning("PLAYGROUND_TOKEN лучше задавать только из букв и цифр: спецсимволы ломаются в адресе страницы.")

    @app.get("/health")
    async def health():
        return {"ok": True, "model": settings.claude_model, "approval_mode": settings.approval_mode}

    @app.get("/webhooks/instagram")
    async def verify(request: Request):
        q = request.query_params
        token = q.get("hub.verify_token", "")
        if (
            q.get("hub.mode") == "subscribe"
            and settings.ig_verify_token
            and hmac.compare_digest(token, settings.ig_verify_token)
        ):
            return PlainTextResponse(q.get("hub.challenge", ""))
        raise HTTPException(status_code=403, detail="verification failed")

    @app.post("/webhooks/instagram")
    async def instagram_webhook(request: Request):
        body = await request.body()
        if not verify_signature(settings.ig_app_secret, body, request.headers.get("X-Hub-Signature-256")):
            raise HTTPException(status_code=403, detail="bad signature")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad json")
        # Быстро отвечаем 200: ответ клиенту готовится в фоне.
        await service.handle_instagram(payload)
        return {"ok": True}

    @app.post("/webhooks/telegram")
    async def telegram_webhook(request: Request):
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not settings.telegram_webhook_secret or not hmac.compare_digest(secret, settings.telegram_webhook_secret):
            raise HTTPException(status_code=403, detail="bad secret")
        await service.handle_telegram(await request.json())
        return {"ok": True}

    legal_style = ("body{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 16px;"
                   "line-height:1.55;color:#1d1d1f;background:#fff}"
                   "@media (prefers-color-scheme: dark){body{color:#f2f2f3;background:#121214}a{color:#7aa7ff}}")

    @app.get("/", response_class=HTMLResponse)
    async def home():
        name = esc(settings.bot_name)
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{name}</title>
<style>{legal_style}</style></head><body>
<h1>{name}</h1>
<p>{name} is an AI assistant service by Ideaadsstudio for tattoo studios. It helps studios answer Instagram Direct
messages about their services and passes booking requests to the studio's staff. Studio staff review the assistant's
replies and can take over any conversation.</p>
<p><a href="/privacy">Privacy Policy</a> · <a href="/data-deletion">Data deletion</a></p>
</body></html>"""

    @app.get("/data-deletion", response_class=HTMLResponse)
    async def data_deletion():
        name = esc(settings.bot_name)
        contact = f" or email {esc(settings.privacy_contact)}" if settings.privacy_contact else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{name} — Data Deletion</title>
<style>{legal_style}</style></head><body>
<h1>How to delete your data</h1>
<p>{name} is the AI assistant service that tattoo studios use to answer Instagram Direct messages. Each studio keeps
its conversations with clients for up to {settings.retention_days} days, after which they are deleted automatically.</p>
<p>To delete your data sooner, send the studio a Direct message on Instagram saying "delete my data"{contact}.
A person from the studio will delete your conversation, the images you sent and any booking request within 30 days
and confirm it to you.</p>
<p>If you delete a single message in Instagram, we delete our copy of it automatically.</p>
<p>See also our <a href="/privacy">Privacy Policy</a>.</p>
</body></html>"""

    @app.get("/privacy", response_class=HTMLResponse)
    async def privacy():
        name = esc(settings.bot_name)
        operator = esc(settings.legal_name or "Ideaadsstudio")
        address = f", {esc(settings.legal_address)}" if settings.legal_address else ""
        email = esc(settings.privacy_contact) if settings.privacy_contact else ""
        contact = f"<p>Contact: {email}</p>" if email else ""
        write_to = f" or by email at {email}" if email else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{name} — Privacy Policy</title>
<style>{legal_style}</style></head><body>
<h1>{name} Privacy Policy</h1>
<p><i>Last updated: {POLICY_DATE}</i></p>
<h2>Who we are</h2>
<p>{name} is an AI assistant service operated by {operator}{address} ("we"). Tattoo studios use it to answer messages
sent to their Instagram accounts. This policy explains how messages to those studios are handled.</p>
<p>Each studio is the controller of its clients' data. We process that data on the studio's behalf and only on its
instructions.</p>
<h2>What we process</h2>
<p>When you message a studio on Instagram, we receive your Instagram-scoped ID, username, and the content of your messages,
including images you send. An AI assistant helps answer your questions, and a person from the studio can take over at any time.
Write "human" to talk to a person.</p>
<p>For studio staff who connect a studio's Facebook Page, we receive their Facebook user ID and the access granted
to the Page and its linked Instagram account.</p>
<h2>Why and on what basis</h2>
<p>To answer your questions about the studio's services, prepare booking requests, and pass your request to the studio's
staff. The studio relies on its legitimate interest in answering enquiries and on steps you ask it to take before a booking.</p>
<h2>Service providers and transfers</h2>
<p>Messages are processed by Meta (Instagram), Anthropic (AI model provider), Railway (hosting) and Telegram (internal
notifications to the studio's staff). Some of them process data outside the UK and the EU, under their standard
contractual safeguards. We do not use your messages to train AI models, and we do not sell your data or use it for advertising.</p>
<h2>Retention and deletion</h2>
<p>Conversations are kept for up to {settings.retention_days} days and then deleted. If you delete a message in Instagram,
we delete it from our records. When a studio disconnects, its data is deleted. See <a href="/data-deletion">how to delete your data</a>.</p>
<h2>Your rights</h2>
<p>You can ask for access to, correction or deletion of your data, or object to its processing, by messaging the studio
on Instagram{write_to}. If you are in the UK or the EU, you can also complain to your data protection authority
(in the UK, the Information Commissioner's Office).</p>
<h2>Personal conversations</h2>
<p>The assistant answers only conversations about tattoo services. Other conversations with the artist are not answered
by the assistant, and their content is not stored. The first messages of a new conversation are checked automatically to decide this.</p>
<h2>Payments</h2>
<p>We never ask for card numbers or identity documents in chat.</p>
<h2>Changes</h2>
<p>We will post any changes to this policy on this page and update the date above.</p>
{contact}
</body></html>"""

    return app
