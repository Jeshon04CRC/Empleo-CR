"""Bot de ofertas de empleo tech en Costa Rica -> Telegram.

Corre una vez y termina (GitHub Actions lo ejecuta a las 06:00, 12:00 y 18:00 en Costa Rica):
  1. Consulta todas las fuentes activas en config.yaml
  2. Descarta las ofertas ya enviadas (seen.json)
  3. Manda las nuevas al grupo/canal de Telegram
  4. Guarda seen.json (el workflow lo commitea al repo)

Variables de entorno:
  TELEGRAM_BOT_TOKEN  token de @BotFather          (obligatoria salvo DRY_RUN)
  TELEGRAM_CHAT_ID    id del grupo/canal (-100...)  (obligatoria salvo DRY_RUN)
  DRY_RUN=1           imprime en consola, no envía ni guarda nada
  TEST_MESSAGE=1      solo manda un mensaje de prueba y termina
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

import sources
from criteria import CR_TZ, entry_experience, norm, publication_time, spanish_job
from sources import Job

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "seen.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# Estado
# --------------------------------------------------------------------------
def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            data.setdefault("seen", {})
            data.setdefault("meta", {})
            return data
        except json.JSONDecodeError:
            log.warning("seen.json corrupto, se empieza de cero")
    return {"seen": {}, "meta": {}}


def save_state(state: dict, keep_days: int) -> None:
    cutoff = (NOW - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=0, sort_keys=True),
                          encoding="utf-8")


def dup_key(j: Job) -> str:
    """Misma oferta publicada en dos fuentes, o reposteada con otro id."""
    return f"tc:{norm(j.title)}|{norm(j.company)}"


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
class Telegram:
    def __init__(self, token: str, chat_id: str, dry: bool):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.dry = dry

    def send(self, text: str, button_url: str | None = None) -> bool:
        if self.dry:
            print("-" * 60 + "\n" + text + (f"\n[Ver oferta] {button_url}" if button_url else ""))
            return True
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if button_url:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": "👉 Ver oferta", "url": button_url}]]}
        for _ in range(4):
            try:
                r = requests.post(f"{self.base}/sendMessage", json=payload, timeout=20)
            except requests.RequestException as e:
                log.warning("Telegram: %s", e)
                time.sleep(5)
                continue
            if r.ok:
                return True
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code == 429:
                time.sleep(int(data.get("parameters", {}).get("retry_after", 10)) + 1)
                continue
            if r.status_code == 400 and "button" in str(data.get("description", "")).lower():
                payload.pop("reply_markup", None)  # URL rara: mandar sin botón
                continue
            log.error("Telegram %s: %s", r.status_code, data.get("description", r.text[:200]))
            if r.status_code in (401, 403) or "chat not found" in str(data).lower():
                sys.exit("❌ Token o TELEGRAM_CHAT_ID incorrectos, o el bot no está en el grupo.")
            return False
        return False


def hashtag(s: str) -> str:
    t = re.sub(r"[^A-Za-z0-9_]", "", norm(s).title().replace(" ", ""))
    return f"#{t}" if t and not t[0].isdigit() else ""


def format_job(j: Job, posted: datetime, today: date, spanish: bool) -> str:
    e = html.escape
    lines = [f"💼 <b>{e(j.title)}</b>", f"🏢 {e(j.company or '—')}"]
    if j.location:
        lines.append(f"📍 {e(j.location)}")
    published_day = posted.astimezone(CR_TZ).date()
    lines.append("🗓 " + ("Hoy" if published_day == today else "Ayer" if published_day == today - timedelta(days=1)
                          else published_day.strftime("%d/%m/%Y")))
    if spanish:
        lines.append("🗣 Español")
    tags = " ".join(dict.fromkeys(t for t in (hashtag(j.source), hashtag(j.company)) if t))
    lines.append(f"🔎 {e(j.source)}  {tags}".rstrip())
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Recolección
# --------------------------------------------------------------------------
def collect(cfg: dict, hours: int) -> tuple[list[Job], list[str], int]:
    session = sources.make_session()
    jobs: list[Job] = []
    errors: list[str] = []
    attempted = 0

    def run(label, fn, *args, keep_all=False):
        nonlocal attempted
        attempted += 1
        try:
            found = fn(session, *args)
            if keep_all:  # all: true omite solo el filtro de área tech
                for j in found:
                    j.scoped = True
            log.info("%-30s %3d ofertas", label, len(found))
            jobs.extend(found)
        except Exception as e:  # noqa: BLE001
            log.warning("%-30s ERROR: %s", label, e)
            errors.append(f"{label}: {e}")

    li = {**(cfg.get("linkedin") or {}), "hours_back": hours}
    if li.get("enabled"):
        run("LinkedIn", sources.linkedin, li)
        for c in li.get("companies") or []:
            run(f"LinkedIn/{c['name']}", sources.linkedin_company, li, c)
    for key, fn, label in [("computrabajo", sources.computrabajo, "Computrabajo"),
                           ("elempleo", sources.elempleo, "elempleo"),
                           ("tecoloco", sources.tecoloco, "Tecoloco"),
                           ("getonbrd", sources.getonbrd, "GetOnBoard"),
                           ("amazon", sources.amazon, "Amazon")]:
        if (cfg.get(key) or {}).get("enabled"):
            run(label, fn, cfg[key])
    for c in cfg.get("cornerstone") or []:
        run(f"Cornerstone/{c['name']}", sources.cornerstone, c, keep_all=bool(c.get("all")))
    for c in cfg.get("workday") or []:
        run(f"Workday/{c['name']}", sources.workday_company, c["name"], c["url"],
            keep_all=bool(c.get("all")))
    for kind, fn in sources.ATS.items():
        for c in cfg.get(kind) or []:
            run(f"{kind}/{c['name']}", fn, c["name"], c["slug"], bool(c.get("latam")),
                keep_all=bool(c.get("all")))
    return jobs, errors, attempted


# --------------------------------------------------------------------------
# Nivel junior / sin experiencia
# --------------------------------------------------------------------------
def _kw_re(words: list[str]) -> re.Pattern | None:
    words = [norm(w) for w in words or [] if norm(w)]
    if not words:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b")


def apply_filters(jobs: list[Job], cfg: dict) -> list[Job]:
    f = cfg.get("filters") or {}
    jcfg = cfg.get("junior") or {}
    include = _kw_re(f.get("include_title"))
    exclude = _kw_re(f.get("exclude_title"))
    exclude_co = _kw_re(f.get("exclude_company"))
    senior = _kw_re(jcfg.get("excluir"))
    out = []
    for j in jobs:
        if not j.title or not j.url:
            continue
        t, c = norm(j.title), norm(j.company)
        if exclude_co and exclude_co.search(c):
            continue
        if senior and senior.search(t):
            continue
        if exclude and exclude.search(t):
            continue
        # Fuentes "amplias" (todas las vacantes de una empresa) -> solo títulos tech
        if not j.scoped and include and not include.search(t):
            continue
        out.append(j)
    return out


# --------------------------------------------------------------------------
# Selección y orden de envío
# --------------------------------------------------------------------------
def enrich_job(job: Job) -> None:
    try:
        sources.load_details(job)
    except (requests.RequestException, sources.NotFound, RuntimeError, ValueError) as error:
        log.debug("No se pudo leer %s: %s", job.key, error)


def select_jobs(jobs: list[Job], seen: dict, window: timedelta, priority: list[re.Pattern],
                now: datetime | None = None) -> list[tuple[Job, datetime, bool]]:
    # Una fecha sin hora puede ganar hasta un día de precisión al abrir el anuncio.
    cutoff = (now or datetime.now(timezone.utc)) - window
    oldest = cutoff - timedelta(days=1)
    candidates = {}
    needs_details = []
    for job in jobs:
        if job.key in seen or dup_key(job) in seen or job.key in candidates or job.internship:
            continue
        posted = publication_time(job.posted, job.observed_at)
        if posted is None or posted >= oldest:
            candidates[job.key] = job
            if not job.description or posted is None or posted < cutoff:
                needs_details.append(job)

    if needs_details:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(enrich_job, needs_details))

    now = now or datetime.now(timezone.utc)
    ranked = []
    for job in candidates.values():
        posted = publication_time(job.posted, job.observed_at)
        if job.internship or posted is None or not now - window <= posted <= now:
            continue
        if entry_experience(job.title, job.description, job.experience_months):
            ranked.append((job, posted, spanish_job(job.description)))

    def rank(offer):
        job, posted, spanish = offer
        preferred_company = any(p.search(job.source) or p.search(job.company) for p in priority)
        return (not spanish, not preferred_company, -posted.timestamp())

    new = {}
    for offer in sorted(ranked, key=rank):
        new.setdefault(dup_key(offer[0]), offer)
    return list(new.values())


# --------------------------------------------------------------------------
def main() -> None:
    dry = os.getenv("DRY_RUN") == "1"
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat = os.getenv("TELEGRAM_CHAT_ID", "")
    if not dry and not (token and chat):
        sys.exit("❌ Faltan los secrets TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID.")
    tg = Telegram(token, chat, dry)

    if os.getenv("TEST_MESSAGE") == "1":
        ok = tg.send("✅ <b>Bot de empleos CR conectado.</b>\nAquí van a llegar las ofertas nuevas.")
        sys.exit(0 if ok else 1)

    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    tcfg = cfg.get("telegram") or {}
    max_per_run = int(tcfg.get("max_per_run", 50))
    delay = float(tcfg.get("delay_seconds", 3.2))
    hours = int(cfg.get("ventana_horas", 24))
    priority = [re.compile(p, re.I) for p in cfg.get("prioridad") or []]
    state = load_state()
    seen = state["seen"]

    raw, errors, attempted = collect(cfg, hours)
    jobs = apply_filters(raw, cfg)
    fresh = select_jobs(jobs, seen, timedelta(hours=hours), priority)
    to_send = fresh[:max_per_run]
    log.info("Total: %d recolectadas, %d tras filtrar títulos, %d nuevas junior en las últimas %d h",
             len(raw), len(jobs), len(fresh), hours)

    if not state["meta"].get("initialized"):
        tg.send("🤖 <b>Bot de empleos junior CR activo.</b>\n"
                f"Te llegan ofertas de 0 a 1 año de experiencia de las últimas {hours} horas, primero en español.")
        state["meta"]["initialized"] = TODAY

    sent = 0
    if to_send:
        n = len(to_send)
        today = datetime.now(CR_TZ).date()
        tg.send(f"📬 <b>{n} oferta{'s' if n != 1 else ''} junior nueva{'s' if n != 1 else ''}</b>"
                f" (últimas {hours} h)")
        for j, posted, spanish in to_send:
            if tg.send(format_job(j, posted, today, spanish), j.url):
                seen[j.key] = seen[dup_key(j)] = TODAY
                sent += 1
                time.sleep(0 if dry else delay)
    log.info("Enviadas: %d", sent)

    # Aviso si TODAS las fuentes fallan (máx. 1 aviso por día)
    if attempted and len(errors) == attempted and state["meta"].get("last_alert") != TODAY:
        tg.send("⚠️ <b>Ninguna fuente respondió en esta corrida.</b>\n"
                + html.escape("\n".join(errors)[:3000]))
        state["meta"]["last_alert"] = TODAY

    state["meta"]["last_run"] = TODAY  # solo la fecha: evita un commit por corrida
    if not dry:
        save_state(state, int(cfg.get("keep_days", 45)))


if __name__ == "__main__":
    main()
