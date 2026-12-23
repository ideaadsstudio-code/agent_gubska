"""«Ревью» /admin/review: как студия общается с клиентами, по ZIP-выгрузке Instagram.

Разрешения Meta не нужны, клиентам ничего не отправляется. Архив удаляется сразу после разбора,
имена и контакты убираются до отправки модели, в базе остаётся только готовый отчёт.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from . import ui
from .admin_analysis import AnalysisRunner, receive_zip
from .classifier import TopicClassifier
from .config import Settings
from .history_analysis import LOST_AFTER, OUTCOMES, REVIEW_KEYS, Thread, review_threads, within_period
from .i18n import lang_of, t
from .service import Service
from .telegram import esc

log = logging.getLogger(__name__)
PERIODS = (30, 90, 365, 0)


class ReviewRunner(AnalysisRunner):
    state_key = "review:latest"
    days = 90

    async def run_review(self, path: Path, days: int, max_conversations: int, max_usd: float) -> None:
        self.days = days
        await self.run_export(path, max_conversations, max_usd)

    def select(self, threads: list[Thread]) -> list[Thread]:
        return within_period(threads, self.days)

    async def process(self, threads: list[Thread], owner_name: str, client: Any, classifier: TopicClassifier, model: str) -> None:
        result = await review_threads(threads, owner_name, client, classifier, progress=lambda m: self.save(step=m), model=model)
        if result["cost_usd"]:
            self.service.db.record_usage(None, f"{model} (review)", 0, 0, 0, 0, result["cost_usd"])
        self.save(status="done", step="", finished_at=time.time(), days=self.days,
                  result={**result, "account": owner_name})
        await self.service.notice(
            f"🔎 Ревью переписки «{esc(owner_name)}» готово: диалогов про тату {result['metrics']['dialogs']}, "
            f"потрачено ${result['cost_usd']:.2f}. Отчёт в панели, раздел «Ревью».")


def _duration(minutes: int | None, lg: str) -> str:
    if minutes is None:
        return "—"
    m, h, d = ("мин", "ч", "дн") if lg == "ru" else ("min", "h", "d")
    if minutes < 60:
        return f"{minutes} {m}"
    return f"{minutes / 60:.0f} {h}" if minutes < 2880 else f"{minutes / 1440:.0f} {d}"


def build_router(settings: Settings, service: Service) -> APIRouter:
    router = APIRouter()
    runner = ReviewRunner(settings, service)

    def bars(lg: str, prefix: str, keys: tuple[str, ...], counts: dict[str, int]) -> str:
        total = sum(counts.values()) or 1
        rows = sorted(((k, counts[k]) for k in keys if counts.get(k)), key=lambda x: -x[1])
        return "".join(
            f"<div style='margin-bottom:10px'><div class='row-between' style='margin:0 0 4px'><span>{t(lg, prefix + k)}</span>"
            f"<b>{n} <span class='muted small'>· {n / total * 100:.0f}%</span></b></div><div style='height:8px;border-radius:4px;"
            f"background:var(--surface-2)'><div style='height:8px;border-radius:4px;background:var(--accent);width:{n / total * 100:.1f}%'>"
            f"</div></div></div>" for k, n in rows)

    def report(lg: str, st: dict[str, Any]) -> str:
        res = st.get("result") or {}
        m, outcomes = res.get("metrics") or {}, res.get("outcomes") or {}
        head = (f"<div class='head' style='margin-top:32px'><div><h2 style='font-size:22px;margin:0 0 4px'>"
                f"{t(lg, 'rv_result', account=esc(res.get('account', '')))}</h2><p class='sub'>"
                + t(lg, "rv_meta", period=t(lg, f"rv_p{st.get('days', 0)}"), cost=f"{res.get('cost_usd', 0):.2f}",
                    when=time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(st.get("finished_at", 0)))) + "</p></div></div>")
        if not m.get("dialogs"):
            return head + f"<div class='card muted'>{t(lg, 'rv_none')}</div>"
        booked, asked = outcomes.get("booked", 0), sum(outcomes.values()) - outcomes.get("not_inquiry", 0)
        share = f" <span class='small muted'>({booked / asked * 100:.0f}%)</span>" if asked else ""
        tiles = "".join(f"<div class='stat{' alert' if bad else ''}'><b>{value}</b><span>{t(lg, 'rv_m_' + key)}</span></div>"
                        for key, value, bad in (
                            ("inquiries", m["dialogs"], False), ("booked", f"{booked}{share}", False),
                            ("median", _duration(m["first_reply_median_minutes"], lg), False),
                            ("slow", m["waited_over_day"], m["waited_over_day"] > 0),
                            ("noreply", m["never_replied"], m["never_replied"] > 0),
                            ("lastclient", m["client_wrote_last"], False)))

        def section(key: str) -> str:
            text = res.get(key)
            return (f"<div class='card'><h2>{t(lg, 'rv_s_' + key)}</h2><div style='white-space:pre-wrap;overflow-wrap:anywhere;"
                    f"max-width:760px'>{esc(text)}</div></div>") if text else ""

        lost = bars(lg, "rv_l_", LOST_AFTER, res.get("lost_after") or {})
        charts = (f"<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px;margin-bottom:16px'>"
                  f"<div class='card' style='margin:0'><h2>{t(lg, 'rv_outcomes')}</h2>{bars(lg, 'rv_o_', OUTCOMES, outcomes)}</div>"
                  + (f"<div class='card' style='margin:0'><h2>{t(lg, 'rv_lost')}</h2>{lost}</div>" if lost else "") + "</div>")
        first, *rest = REVIEW_KEYS
        return (head + f"<div class='stats'>{tiles}</div>" + section(first) + charts + "".join(section(k) for k in rest)
                + f"<p class='muted small'>{t(lg, 'rv_note')}</p>")

    @router.get("/admin/review", response_class=HTMLResponse)
    async def page(request: Request):
        if (r := ui.guard(request, settings)) is not None:
            return r
        lg = lang_of(request)
        st = runner.state()
        head = f"<div class='head'><div><h1>{t(lg, 'rv_title')}</h1><p class='sub'>{t(lg, 'rv_sub')}</p></div></div>"
        if runner.running:
            return ui.page(request, t(lg, "rv_title"), head +
                           f"<div class='card'><h2>{t(lg, 'an_running')}</h2><p>{esc(st.get('step', ''))}</p>"
                           f"<p class='muted' style='margin:0'>{t(lg, 'an_autoreload')}</p></div>"
                           "<script>setTimeout(()=>location.reload(),5000)</script>", active="review")
        status, warn = st.get("status"), ""
        if status == "error":
            warn = f"{t(lg, 'an_error')}: {esc(st.get('error', ''))}"
        elif status == "too_expensive":
            warn = f"{esc(st.get('step', ''))}. {t(lg, 'an_too_much')}"
        elif status == "running":
            warn = t(lg, "rv_interrupted")
        periods = "".join(f"<option value='{d}'{' selected' if d == 90 else ''}>{t(lg, f'rv_p{d}')}</option>" for d in PERIODS)
        js = json.dumps({"choose": t(lg, "an_choose"), "uploading": t(lg, "an_uploading"), "err": t(lg, "an_upload_err"),
                         "net": t(lg, "an_net_err")}, ensure_ascii=False)
        form = f"""<div class="card"><h2>{t(lg, 'rv_new')}</h2>{f"<p class='error'>{warn}</p>" if warn else ""}
<div class="grid-form"><label>.zip<input type="file" id="zip" accept=".zip,application/zip"></label>
<label>{t(lg, 'rv_period')}<select id="days">{periods}</select></label>
<label>{t(lg, 'an_max')}<input type="number" id="max" value="300" min="10" max="2000"></label>
<label>{t(lg, 'an_limit')}<input type="number" id="usd" value="15" min="1" max="200"></label>
<div><button type="button" id="up">{t(lg, 'an_upload')}</button></div></div>
<p id="st" class="muted" style="margin:10px 0 0"></p><p class="muted small" style="margin:12px 0 0">{t(lg, 'rv_how')}</p></div>
<script>
const L = {js}, $ = (id) => document.getElementById(id);
$("up").onclick = () => {{
  const f = $("zip").files[0]; if (!f) {{ $("st").textContent = L.choose; return; }}
  $("up").disabled = true;
  const x = new XMLHttpRequest();
  x.open("POST", "/admin/review/upload?" + new URLSearchParams({{days: $("days").value, max_conversations: $("max").value, max_usd: $("usd").value}}));
  x.setRequestHeader("Content-Type", "application/zip");
  x.upload.onprogress = (e) => {{ if (e.lengthComputable) $("st").textContent = L.uploading + ": " + Math.round(e.loaded / e.total * 100) + "%"; }};
  x.onload = () => {{ if (x.status < 300) location.reload(); else {{ $("st").textContent = L.err + ": " + x.status + " " + x.responseText; $("up").disabled = false; }} }};
  x.onerror = () => {{ $("st").textContent = L.net; $("up").disabled = false; }};
  x.send(f);
}};
</script>"""
        return ui.page(request, t(lg, "rv_title"), head + form + (report(lg, st) if st.get("result") else ""), active="review")

    @router.post("/admin/review/upload")
    async def upload(request: Request, days: int = 90, max_conversations: int = 300, max_usd: float = 15):
        ui.require(request, settings)
        if runner.running:
            raise HTTPException(status_code=409, detail="Ревью уже идёт")
        if days not in PERIODS:
            raise HTTPException(status_code=400, detail="bad period")
        path, size = await receive_zip(request, settings)
        service._spawn(runner.run_review(path, days, max(10, min(max_conversations, 2000)), max(1.0, min(max_usd, 200.0))))
        return {"ok": True, "bytes": size}

    return router
