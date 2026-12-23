"""HTTP-слой: webhook Instagram, webhook Telegram, политика конфиденциальности."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os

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
from .admin_inbox import build_router as build_admin_inbox
from .admin_review import build_router as build_admin_review
from .ig_auth import build_router as build_ig_auth
from .playground import build_router as build_playground
from .service import Service
from . import ui
from .telegram import TelegramClient, esc

log = logging.getLogger(__name__)

POLICY_DATE = "23 December 2026"  # менять при каждой правке текста политики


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
    media_dir = os.path.join(os.path.dirname(os.path.abspath(settings.db_path)), "media")
    images = ImageStore(client, settings.retention_days, media_dir=media_dir) if settings.attach_images else None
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
    app.include_router(ui.build_router(settings))
    app.include_router(build_playground(settings, service.agent, service.classifier, service.db))
    app.include_router(build_ig_auth(settings, service))
    app.include_router(build_admin_analysis(settings, service))
    app.include_router(build_admin_accounts(settings, service))
    app.include_router(build_admin_inbox(settings, service))
    app.include_router(build_admin_review(settings, service))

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

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        name = esc(settings.bot_name)
        team = ('<a class="btn ghost sm" href="/login">Team sign in</a>'
                if settings.admin_token or settings.reviewer_token else "")
        email = esc(settings.privacy_contact) if settings.privacy_contact else ""
        features = (
            ("Replies from the studio's own information",
             "Prices, styles and booking rules come from each studio's knowledge base. Nothing is invented."),
            ("People stay in charge",
             "Staff review drafts in a private Telegram group, and any conversation can be taken over in one tap."),
            ("Clear and respectful",
             "Clients always know they are talking to an AI assistant and can write “human” at any time."),
        )
        cards = "".join(f'<div class="card"><h3>{a}</h3><p class="muted" style="margin:0">{b}</p></div>' for a, b in features)
        steps = (
            ("Connect",
             "The studio shares its Facebook Page with our agency. Our team connects the Page and its linked Instagram "
             "professional account with Facebook Login for Business."),
            ("Set up",
             "The studio’s prices, styles and booking rules go into its knowledge base. The studio chooses whether staff "
             "review every reply first or the assistant answers right away."),
            ("A client writes",
             "When someone sends the studio a Direct message about a tattoo, the assistant answers from the studio’s "
             "information, in the client’s language, within the 24-hour messaging window."),
            ("People decide",
             "Drafts, booking requests and requests for a person arrive in the studio’s private Telegram group. Staff "
             "can send, edit or take over; a reply from staff in Instagram pauses the assistant."),
            ("Booking",
             "When the client is ready, the assistant collects the idea, size, placement, style, references and "
             "preferred dates and passes them to the team. Dates, deposits and payments are always handled by people."),
        )
        steps_html = "".join(f"<li><h3>{a}</h3><p>{b}</p></li>" for a, b in steps)
        faq = (
            ("Does the assistant pretend to be a person?",
             "No. It says that it is the studio’s AI assistant at the start of a conversation, after a pause of more "
             "than 24 hours and when staff hand a conversation back. Writing “human” brings in a person right away, "
             "and the assistant stops replying in that conversation."),
            ("Will it message people who have not written to the studio?",
             "No. It replies only to messages that clients send, within 24 hours. It never sends the first message, "
             "never sends promotional or bulk messages and does not use message tags."),
            ("What if a message is not about tattoos?",
             "Personal or unrelated conversations are left to the artist: the assistant does not reply and their "
             "content is not stored. Conversations the artist started and contacts marked as personal are never touched."),
            ("Can it confirm a booking or take a payment?",
             "No. It names prices only as ranges from the studio’s information and does not confirm bookings. It never "
             "asks for card numbers or identity documents and does not give medical advice."),
            ("What data is stored, and for how long?",
             "Messages and images from tattoo conversations, for up to 90 days. If a client unsends a message, we delete "
             "it at once. Data is not sold, not used for advertising and not used to train AI models. "
             "See the <a href=\"/privacy\">Privacy Policy</a>."),
            ("How can a studio disconnect or delete its data?",
             "Remove the app in Facebook or Meta Business Suite settings and let us know; we delete the studio’s data "
             "within 30 days. See <a href=\"/data-deletion\">how to delete your data</a>."),
            ("Who can use " + name + "?",
             "Tattoo studios that work with " + esc(settings.trade_name or settings.legal_name) + ". There is no public "
             "sign-up" + (f"; to ask about it, email <a href=\"mailto:{email}\">{email}</a>." if email else ".")),
        )
        faq_html = "".join(f"<details><summary>{q}</summary><p>{a}</p></details>" for q, a in faq)
        return ui.public_html(settings, name, f"""<section class="hero">
<h1>An AI assistant for tattoo studios’ Instagram Direct</h1>
<p>{name} helps tattoo studios answer questions about their services, collects booking requests and passes them to the
studio’s team. Built by {esc(settings.trade_name or settings.legal_name)}.</p></section>
<div class="features">{cards}</div>
<section class="section"><h2>How it works</h2><ol class="steps">{steps_html}</ol></section>
<section class="section faq"><h2>FAQ</h2>{faq_html}</section>""", narrow=False, header_right=team)

    def operator_block() -> str:
        """Кто оператор сервиса: те же данные, что в верификации бизнес-портфолио Meta."""
        lines = [f"<b>{esc(settings.legal_name)}</b>" + (f" (trading as {esc(settings.trade_name)})" if settings.trade_name else "")]
        if settings.legal_address:
            lines.append(f"Address: {esc(settings.legal_address)}")
        if settings.privacy_contact:
            lines.append(f'Email: <a href="mailto:{esc(settings.privacy_contact)}">{esc(settings.privacy_contact)}</a>')
        if settings.legal_phone:
            lines.append(f"Phone: {esc(settings.legal_phone)}")
        if settings.legal_website:
            lines.append(f'Website: <a href="{esc(settings.legal_website)}">{esc(settings.legal_website)}</a>')
        return "<p>" + "<br>".join(lines) + "</p>"

    @app.get("/data-deletion", response_class=HTMLResponse)
    async def data_deletion():
        name = esc(settings.bot_name)
        contact = f" or email {esc(settings.privacy_contact)}" if settings.privacy_contact else ""
        return ui.public_html(settings, f"{name} — Data Deletion", f"""<div class="doc">
<h1>How to delete your data</h1>
<p>{name} is the AI assistant service that tattoo studios use to answer Instagram Direct messages. Each studio keeps
its conversations with clients for up to {settings.retention_days} days, after which they are deleted automatically.</p>
<h2>If you messaged a studio</h2>
<p>Send the studio a Direct message on Instagram saying "delete my data"{contact}. We will delete your conversation,
the images you sent and any booking request within 30 days and confirm it to you.
If you delete a single message in Instagram, we delete our copy of it automatically.</p>
<h2>If you are a studio or connected a Page with Facebook</h2>
<p>To stop {name}'s access right away, remove the app:</p>
<ul>
<li>in Facebook: Settings &amp; privacy → Settings → Apps and websites → {name} → Remove; or</li>
<li>in Meta Business Suite: Settings → Integrations → Connected apps → {name} → Remove.</li>
</ul>
<p>Removing the app stops our access, but does not by itself delete the data we already store. To delete all of your
studio's data from {name} (conversations, images, booking requests, settings and access tokens), email us from the
studio's address or message us on Instagram. We delete it within 30 days and confirm it to you.</p>
<h2>Contact</h2>
{operator_block()}
<p>See also our <a href="/privacy">Privacy Policy</a>.</p>
</div>""")

    @app.get("/privacy", response_class=HTMLResponse)
    async def privacy():
        name = esc(settings.bot_name)
        operator = esc(settings.legal_name) + (f" ({esc(settings.trade_name)})" if settings.trade_name else "")
        email = esc(settings.privacy_contact) if settings.privacy_contact else ""
        write_to = f" or by email at {email}" if email else ""
        general = (f'<p>This policy supplements the <a href="{esc(settings.company_policy_url)}">general Privacy Policy</a> '
                   f"of {operator}, which covers our website and other services. For the {name} service, this policy "
                   "applies.</p>") if settings.company_policy_url else ""
        return ui.public_html(settings, f"{name} — Privacy Policy", f"""<div class="doc">
<h1>{name} Privacy Policy</h1>
<p><i>Last updated: {POLICY_DATE}</i></p>

<h2>1. Who we are</h2>
<p>{name} is an AI assistant service for tattoo studios that use Instagram Direct. It is operated by {operator}
("we", "us"), registered in Ukraine:</p>
{operator_block()}
<p>This policy applies to the {name} app on Meta platforms, to this website and to the pages of the service.
It does not cover the studios' own websites or Instagram accounts.</p>
{general}

<h2>2. Our role</h2>
<p>For messages that people send to a studio, the studio is the data controller and we act as its data processor:
we handle the data only to provide the service to that studio and on its instructions. For the accounts of studio
staff who use our service, we are the controller.</p>

<h2>3. What data we process</h2>
<p><b>People who message a connected studio:</b> Instagram-scoped ID, username, the content of messages, including images
you send, and booking details you choose to share (tattoo idea, size, placement, style, preferred dates, name).</p>
<p><b>Studio staff:</b> the Facebook user ID of the person who connects a studio's Page, the list of Pages they grant
us access to, the Page and Instagram account IDs, names and usernames, and Page access tokens.
The Page's public profile and recent posts are shown to staff in our dashboard so they can check that the right Page is
connected; we load them from Facebook when the screen is opened and do not store them.</p>
<p><b>Exports:</b> a studio may give us an export of its own Instagram conversations to review how it replies to clients.
We remove names, usernames and contact details before the text is analysed, leave out personal conversations and delete the
file right after it is read; only the resulting report is kept.</p>
<p><b>Usage data:</b> technical logs and counts of messages and replies, used for statistics and to keep the service running.
They do not contain message text.</p>
<p>We do not ask for card numbers, identity documents or health information, and we ask you not to send them in chat.</p>

<h2>4. How we use it</h2>
<p>An AI assistant drafts replies to questions about the studio's services from the studio's own information, prepares
booking requests and passes conversations to the studio's staff. A person from the studio reviews replies and can take
over at any time. Write "human" to talk to a person. The assistant only replies to messages you send, within 24 hours,
and never sends promotional or bulk messages. It does not make decisions about you that have legal or similar effects:
bookings, prices and payments are always handled by the studio's staff.</p>
<p>The assistant answers only conversations about tattoo services. Other conversations with the artist are not answered
by the assistant, and their content is not stored. The first messages of a new conversation are checked automatically
to decide this.</p>

<h2>5. Legal basis</h2>
<p>We process data to perform our contract with the studio, on the basis of legitimate interests, to comply with legal
obligations, and on your explicit consent where it is required. The studio relies on its legitimate interest in answering
enquiries and on steps you ask it to take before a booking. Where processing is based on consent, you can withdraw it at
any time; this does not affect processing carried out before.</p>
<p>We serve studios in several jurisdictions, including the United Kingdom, the European Union and the United States.
Data is processed in line with the laws that apply to it, including the Law of Ukraine "On Personal Data Protection",
the UK GDPR, the GDPR and, where applicable, the California Consumer Privacy Act (CCPA).</p>

<h2>6. Who we share it with</h2>
<p>Only with service providers that help us run the service: Meta Platforms (Instagram messaging), Anthropic
(the AI model that drafts replies), Railway (hosting) and Telegram (private notifications to the studio's staff).
They process data on our instructions. Anthropic does not use the data to train its models. Some of these providers
process data outside Ukraine, the UK and the EU, under their standard contractual safeguards.</p>
<p>We do not sell or share personal data (including as defined by the CCPA), do not use it for advertising and do not use
it to train AI models. We may disclose data to authorities when the law requires it.</p>
<p>Instagram and Facebook are operated by Meta and have their own privacy policies; see
<a href="https://privacycenter.instagram.com/policy">Instagram's Privacy Policy</a>.</p>

<h2>7. How long we keep it</h2>
<p>Conversations, images and booking requests are kept for up to {settings.retention_days} days and then deleted
automatically. If you delete a message in Instagram, we delete our copy. When a studio disconnects, we delete its data
within 30 days. See <a href="/data-deletion">how to delete your data</a>.</p>

<h2>8. Security</h2>
<p>Data is sent over encrypted connections. Access to the service is limited to our staff and to each studio's own staff;
one studio cannot see another studio's conversations. Access tokens are stored on our server and are never shown in chats.</p>

<h2>9. Your rights</h2>
<p>You can ask to access, correct or delete your data, restrict or object to its processing, or receive a copy of it.
Message the studio on Instagram{write_to}. We answer within 30 days. You can also complain to a data protection authority:
in Ukraine, the Ukrainian Parliament Commissioner for Human Rights; in the UK, the Information Commissioner's Office;
in the EU, the authority of your country.</p>

<h2>10. Cookies</h2>
<p>The public pages of {name} do not use analytics or advertising cookies. The dashboard for our staff uses two
strictly necessary cookies: one keeps the staff member signed in, the other remembers the chosen interface language.</p>

<h2>11. Children</h2>
<p>The service is meant for adults. Studios do not tattoo minors, and we do not knowingly process data of children.
If you are a parent or guardian and believe that your child has sent us personal data, please contact us and we will
delete it.</p>

<h2>12. Changes</h2>
<p>We may update this policy from time to time. We will post the new version on this page and update the date above,
and we will inform connected studios of material changes by email.</p>

<h2>13. Contact us</h2>
<p>Questions about this policy or your data: {email or "see the contact details in section 1"}.</p>
</div>""")

    return app
