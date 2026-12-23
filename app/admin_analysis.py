"""Страница /admin/analysis: анализ переписки аккаунта и черновики базы знаний.

Сервер сам забирает последние диалоги через API (токен страницы уже есть), обезличивает их,
оставляет только тату-диалоги и пишет черновики. Сырая переписка нигде не сохраняется:
в базе остаются только черновики, статистика и список возможных личных контактов (ники).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import zipfile
from pathlib import Path
from typing import Any

from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .classifier import TopicClassifier
from .config import Settings
from . import ui
from .i18n import lang_of, t
from .history_analysis import Message, Thread, analyze_threads, estimate, find_owner, read_export
from .service import Service
from .telegram import esc

log = logging.getLogger(__name__)

STATE_KEY = "analysis:latest"
MAX_UPLOAD_BYTES = 2 * 1024**3


def threads_from_api(conversations: list[dict], owner_id: str, owner_name: str) -> list[Thread]:
    threads = []
    for conv in conversations:
        msgs = conv.get("messages", [])
        others = sorted({m["from_username"] or m["from_id"] for m in msgs if m["from_id"] != owner_id})
        messages = [
            Message(sender=owner_name if m["from_id"] == owner_id else (m["from_username"] or m["from_id"]),
                    text=m["text"], ts=m["ts"])
            for m in sorted(msgs, key=lambda m: m["ts"])
        ]
        path = others[0] if others else "unknown"
        threads.append(Thread(path=path, participants=[owner_name, *others], messages=messages))
    return threads


async def receive_zip(request: Request, settings: Settings) -> tuple[Path, int]:
    """Принимает архив потоком во временный файл рядом с базой. Удаляет его тот, кто разбирает."""
    path = Path(settings.db_path).parent / f"upload-{secrets.token_hex(8)}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    try:
        with path.open("wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Файл больше 2 ГБ: выгрузите только сообщения, низкое качество медиа")
                f.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="Пустой файл")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path, size


class AnalysisRunner:
    state_key = STATE_KEY

    def __init__(self, settings: Settings, service: Service):
        self.settings = settings
        self.service = service
        self.running = False

    def state(self) -> dict[str, Any]:
        raw = self.service.db.kv_get(self.state_key)
        return json.loads(raw) if raw else {"status": "idle"}

    def save(self, **fields: Any) -> None:
        state = self.state()
        state.update(fields, updated_at=time.time())
        self.service.db.kv_set(self.state_key, json.dumps(state, ensure_ascii=False))

    async def run(self, max_conversations: int, max_usd: float) -> None:
        """Источник — переписка через API Instagram."""
        async def load() -> tuple[list[Thread], str]:
            self.save(step="Загрузка диалогов из Instagram")
            ig = self.service.ig
            owner_id, owner_name = await ig.own_account()
            owner_name = owner_name or "artist"
            conversations = await ig.fetch_history(max_conversations, progress=lambda m: self.save(step=m))
            return [t for t in threads_from_api(conversations, owner_id, owner_name) if t.messages], owner_name

        await self._run(load, max_usd, source="api")

    async def run_export(self, path: Path, max_conversations: int, max_usd: float) -> None:
        """Источник — ZIP-выгрузка из Instagram (Центр аккаунтов → Экспорт информации → Сообщения, JSON).
        Файл удаляется сразу после разбора."""
        async def load() -> tuple[list[Thread], str]:
            self.save(step="Разбор выгрузки")
            try:
                threads = await asyncio.to_thread(read_export, path)
            except zipfile.BadZipFile:
                raise ValueError("Файл не похож на ZIP-архив выгрузки Instagram")
            finally:
                path.unlink(missing_ok=True)
            owner = find_owner(threads)
            threads = [t for t in threads if t.messages]
            threads.sort(key=lambda t: t.messages[-1].ts, reverse=True)
            return self.select(threads)[:max_conversations], owner

        await self._run(load, max_usd, source="export")

    def select(self, threads: list[Thread]) -> list[Thread]:
        return threads

    async def _run(self, load, max_usd: float, source: str) -> None:
        if self.running:
            return
        self.running = True
        try:
            self.save(status="running", started_at=time.time(), error="", source=source)
            threads, owner_name = await load()
            model = self.settings.analysis_model
            tokens, usd = estimate(threads, owner_name, model)
            self.save(conversations=len(threads), estimate_usd=round(usd, 2), account=owner_name)
            if usd > max_usd:
                self.save(status="too_expensive", step=f"Оценка ${usd:.2f} больше лимита ${max_usd:.2f}")
                return
            client = self.service.agent.client
            classifier = self.service.classifier or TopicClassifier(client, self.settings.classifier_model)
            await self.process(threads, owner_name, client, classifier, model)
        except Exception as e:
            log.exception("analysis failed")
            detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            self.save(status="error", error=detail[:500])
            await self.service.alert(f"Анализ переписки не удался: {esc(detail)}")
        finally:
            self.running = False

    async def process(self, threads: list[Thread], owner_name: str, client: Any, classifier: TopicClassifier, model: str) -> None:
        result = await analyze_threads(threads, owner_name, client, classifier,
                                       progress=lambda m: self.save(step=m), model=model)
        if result["cost_usd"]:
            self.service.db.record_usage(None, f"{model} (analysis)", 0, 0, 0, 0, result["cost_usd"])
        self.save(status="done", step="Готово", finished_at=time.time(), **{
            k: result.get(k) for k in ("tattoo", "personal", "personal_contacts", "batches", "cost_usd",
                                       "knowledge_base", "style_guide", "test_cases")
        })
        await self.service.notice(
            f"📚 Анализ переписки @{esc(owner_name)} готов: тату-диалогов {result['tattoo']}, "
            f"прочих {result['personal']}, потрачено ${result['cost_usd']:.2f}. Черновики на странице /admin/analysis."
        )


def build_router(settings: Settings, service: Service) -> APIRouter:
    router = APIRouter()
    runner = AnalysisRunner(settings, service)

    @router.get("/admin/analysis", response_class=HTMLResponse)
    async def page(request: Request):
        if (r := ui.guard(request, settings)) is not None:
            return r
        lg = lang_of(request)
        st = runner.state()
        status = st.get("status", "idle")
        parts = [f"<div class='head'><div><h1>{t(lg, 'an_title')}</h1></div></div>"]
        form = f"""<p class="muted">{t(lg, 'an_api_hint')}</p>
<form method="post" action="/admin/analysis/start" class="grid-form">
<label>{t(lg, 'an_max')}<input type="number" name="max_conversations" value="300" min="10" max="2000"></label>
<label>{t(lg, 'an_limit')}<input type="number" name="max_usd" value="15" min="1" max="200" step="1"></label>
<div><button type="submit">{t(lg, 'an_run')}</button></div></form>"""
        if status == "running" or runner.running:
            parts.append(f"<div class='card'><h2>{t(lg, 'an_running')}</h2><p>{esc(st.get('step', ''))}</p>"
                         f"<p class='muted'>{t(lg, 'an_autoreload')}</p></div>"
                         "<script>setTimeout(()=>location.reload(),5000)</script>")
        else:
            if status == "error":
                parts.append(f"<div class='card'><p class='warn'>{t(lg, 'an_error')}: {esc(st.get('error', ''))}</p></div>")
            if status == "too_expensive":
                parts.append(f"<div class='card'><p class='warn'>{esc(st.get('step', ''))}. {t(lg, 'an_too_much')}</p></div>")
            parts.append(f"<div class='card'><h2>{t(lg, 'an_api')}</h2>{form}</div>")
            js = json.dumps({"choose": t(lg, "an_choose"), "uploading": t(lg, "an_uploading"),
                             "err": t(lg, "an_upload_err"), "net": t(lg, "an_net_err")}, ensure_ascii=False)
            parts.append(f"""<div class='card'><h2>{t(lg, 'an_zip')}</h2>
<p class="muted">{t(lg, 'an_zip_hint')}</p>
<div class="grid-form">
<label>.zip<input type="file" id="zip" accept=".zip,application/zip"></label>
<label>{t(lg, 'an_max')}<input type="number" id="zmax" value="300" min="10" max="2000"></label>
<label>{t(lg, 'an_limit')}<input type="number" id="zusd" value="15" min="1" max="200"></label>
<div><button type="button" id="up">{t(lg, 'an_upload')}</button></div></div>
<p id="upstatus" class="muted" style="margin-top:10px"></p>
<script>
const L = {js};
document.getElementById("up").onclick = () => {{
  const f = document.getElementById("zip").files[0];
  const st = document.getElementById("upstatus");
  if (!f) {{ st.textContent = L.choose; return; }}
  const q = new URLSearchParams({{max_conversations: document.getElementById("zmax").value,
                                  max_usd: document.getElementById("zusd").value}});
  const x = new XMLHttpRequest();
  x.open("POST", "/admin/analysis/upload?" + q.toString());
  x.setRequestHeader("Content-Type", "application/zip");
  x.upload.onprogress = (e) => {{ if (e.lengthComputable) st.textContent = L.uploading + ": " + Math.round(e.loaded / e.total * 100) + "%"; }};
  x.onload = () => {{ if (x.status < 300) location.reload(); else st.textContent = L.err + ": " + x.status + " " + x.responseText; }};
  x.onerror = () => {{ st.textContent = L.net; }};
  x.send(f);
}};
</script></div>""")
        if status == "done":
            finished = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(st.get("finished_at", 0)))
            parts.append(f"""<div class='card'><h2>{esc(t(lg, 'an_result', when=finished, account=st.get('account', '')))}</h2>
<p>{t(lg, 'an_counts', n=st.get('conversations', 0), t=st.get('tattoo', 0), p=st.get('personal', 0), c=f"{st.get('cost_usd', 0):.2f}")}</p>
<p class="muted">{t(lg, 'an_drafts_hint')}</p></div>""")
            for title_key, key in (("an_kb", "knowledge_base"), ("an_style", "style_guide"), ("an_tests", "test_cases")):
                parts.append(f"<div class='card'><h2>{t(lg, title_key)}</h2><textarea readonly>{esc(st.get(key) or '')}</textarea></div>")
            contacts = st.get("personal_contacts") or []
            parts.append(f"<div class='card'><h2>{t(lg, 'an_personal')}</h2><p class='muted'>{t(lg, 'an_personal_hint')}</p>"
                         f"<textarea readonly style='min-height:160px'>{esc(chr(10).join('@' + c for c in contacts))}</textarea></div>")
        return ui.page(request, t(lg, "an_title"), "".join(parts), active="analysis")

    @router.post("/admin/analysis/start")
    async def start(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        ui.require(request, settings, form.get("token", ""))
        try:
            max_conversations = int(form.get("max_conversations", 300))
            max_usd = float(form.get("max_usd", 15))
        except ValueError:
            raise HTTPException(status_code=400, detail="bad numbers")
        if not runner.running:
            service._spawn(runner.run(max(10, min(max_conversations, 2000)), max(1.0, min(max_usd, 200.0))))
        return RedirectResponse("/admin/analysis", status_code=303)

    @router.post("/admin/analysis/upload")
    async def upload(request: Request, token: str = "", max_conversations: int = 300, max_usd: float = 15):
        ui.require(request, settings, token)
        if runner.running:
            raise HTTPException(status_code=409, detail="Анализ уже идёт")
        path, size = await receive_zip(request, settings)
        service._spawn(runner.run_export(path, max(10, min(max_conversations, 2000)), max(1.0, min(max_usd, 200.0))))
        return {"ok": True, "bytes": size}

    router.runner = runner  # type: ignore[attr-defined]  # для тестов
    return router
