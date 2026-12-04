"""Bot de ofertas de empleo tech en Costa Rica -> Telegram.

Corre una vez y termina (GitHub Actions lo ejecuta cada 30 min):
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
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

import sources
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


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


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


def format_job(j: Job) -> str:
    e = html.escape
    lines = [f"💼 <b>{e(j.title)}</b>", f"🏢 {e(j.company or '—')}"]
    if j.location:
        lines.append(f"📍 {e(j.location)}")
    today = datetime.now(CR_TZ).date()
    d = parse_posted(j.posted, today) or (today if not j.posted else None)
    if d:
        lines.append("🗓 " + ("Hoy" if d >= today else "Ayer" if d == today - timedelta(days=1)
                              else d.strftime("%d/%m/%Y")))
    tags = " ".join(dict.fromkeys(t for t in (hashtag(j.source), hashtag(j.company)) if t))
    lines.append(f"🔎 {e(j.source)}  {tags}".rstrip())
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Recolección
# --------------------------------------------------------------------------
def collect(cfg: dict) -> tuple[list[Job], list[str], int]:
    session = sources.make_session()
    jobs: list[Job] = []
    errors: list[str] = []
    attempted = 0

    def run(label, fn, *args, keep_all=False):
        nonlocal attempted
        attempted += 1
        try:
            found = fn(session, *args)
            if keep_all:  # empresas marcadas con all: true -> sin filtro de títulos
                for j in found:
                    j.unfiltered = True
            log.info("%-30s %3d ofertas", label, len(found))
            jobs.extend(found)
        except Exception as e:  # noqa: BLE001
            log.warning("%-30s ERROR: %s", label, e)
            errors.append(f"{label}: {e}")

    li = cfg.get("linkedin") or {}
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
    junior_on = jcfg.get("enabled", True)
    strict = str(jcfg.get("modo", "estricto")).lower().startswith("estricto")
    senior = _kw_re(jcfg.get("excluir"))
    junior_kw = _kw_re(jcfg.get("incluir"))
    out = []
    for j in jobs:
        if not j.title or not j.url:
            continue
        t, c = norm(j.title), norm(j.company)
        if exclude_co and exclude_co.search(c):
            continue
        if junior_on:
            # Puestos senior/jefaturas fuera SIEMPRE (también BAC)
            if senior and senior.search(t) and not (junior_kw and junior_kw.search(t)):
                continue
        if j.unfiltered:  # empresas con all: true (BAC): sin filtro de área ni palabras junior
            out.append(j)
            continue
        if exclude and exclude.search(t):
            continue
        # Fuentes "amplias" (todas las vacantes de una empresa) -> solo títulos tech
        if not j.scoped and include and not include.search(t):
            continue
        # Modo estricto: tiene que verse junior (LinkedIn nivel de entrada o palabra junior)
        if junior_on and strict and not j.junior and not (junior_kw and junior_kw.search(t)):
            continue
        out.append(j)
    return out


# --------------------------------------------------------------------------
# Fechas: cada fuente publica la fecha en un formato distinto
# --------------------------------------------------------------------------
CR_TZ = timezone(timedelta(hours=-6))  # Costa Rica, sin horario de verano
MESES = {"ene": 1, "jan": 1, "feb": 2, "mar": 3, "abr": 4, "apr": 4, "may": 5, "jun": 6,
         "jul": 7, "ago": 8, "aug": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11,
         "dic": 12, "dec": 12}


def parse_posted(text: str, today: date) -> date | None:
    s = (text or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return date(int(m[3]), int(m[2]), int(m[1]))
    n = norm(s)
    m = re.search(r"\b([a-z]{3})[a-z]* (\d{1,2}) (\d{4})\b", n)          # November 30 2026
    if m and m[1] in MESES:
        return date(int(m[3]), MESES[m[1]], int(m[2]))
    m = re.search(r"\b(\d{1,2}) (?:de )?([a-z]{3})[a-z]* (?:de )?(\d{4})\b", n)  # 2 Dic 2026
    if m and m[2] in MESES:
        return date(int(m[3]), MESES[m[2]], int(m[1]))
    if re.search(r"\b(today|hoy|just now|minut|hora|hour)", n):
        return today
    if re.search(r"\b(yesterday|ayer)\b", n):
        return today - timedelta(days=1)
    m = re.search(r"(\d+)\+? (?:days?|dias?)", n)
    if m:
        return today - timedelta(days=int(m[1]))
    if re.search(r"\b(week|semana|month|mes)", n):
        return today - timedelta(days=7)
    return None


def is_priority(j: Job, patterns: list[re.Pattern]) -> bool:
    return any(p.search(j.source) or p.search(j.company) for p in patterns)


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
    window = int(cfg.get("ventana_dias", 2))  # 2 = hoy y ayer
    priority = [re.compile(p, re.I) for p in cfg.get("prioridad") or []]
    state = load_state()
    seen = state["seen"]
    known = set(state["meta"].get("known_sources") or [])
    today_cr = datetime.now(CR_TZ).date()
    oldest = today_cr - timedelta(days=window - 1)

    raw, errors, attempted = collect(cfg)
    jobs = apply_filters(raw, cfg)

    # Nuevas = ni el id ni el par título+empresa se han enviado antes
    new, batch_keys = [], set()
    for j in jobs:
        if j.key in seen or dup_key(j) in seen or dup_key(j) in batch_keys:
            continue
        batch_keys.add(dup_key(j))
        new.append(j)

    # Solo hoy y ayer. Sin fecha (ej. Tecoloco): cuenta como nueva si la fuente ya
    # se conocía (apareció desde la corrida anterior); si la fuente es nueva, se
    # indexa sin enviar para no mandar ofertas viejas.
    fresh, dated = [], []
    for j in new:
        d = parse_posted(j.posted, today_cr)
        if d is None:
            if j.source in known:
                dated.append((j, today_cr))
            else:
                fresh.append(j)
        elif oldest <= d <= today_cr + timedelta(days=1):
            dated.append((j, d))
    for j in fresh:
        seen[j.key] = seen[dup_key(j)] = TODAY

    # Orden: BAC (prioridad) primero, luego las más recientes
    dated.sort(key=lambda x: (not is_priority(x[0], priority), -x[1].toordinal()))
    to_send = [j for j, _ in dated][:max_per_run]
    log.info("Total: %d recolectadas, %d junior/tech, %d nuevas, %d de hoy/ayer",
             len(raw), len(jobs), len(new), len(dated))

    if not state["meta"].get("initialized"):
        tg.send("🤖 <b>Bot de empleos junior CR activo.</b>\n"
                "Te llegan ofertas junior / sin experiencia de hoy y ayer, BAC primero.")
        state["meta"]["initialized"] = TODAY

    sent = 0
    if to_send:
        n_pri = sum(1 for j in to_send if is_priority(j, priority))
        hora = datetime.now(CR_TZ).strftime("%d/%m")
        extra = f" · {n_pri} de BAC" if n_pri else ""
        n = len(to_send)
        tg.send(f"📬 <b>{n} oferta{'s' if n != 1 else ''} junior nueva{'s' if n != 1 else ''}</b>"
                f" (hoy y ayer, {hora}){extra}")
        for j in to_send:
            if tg.send(format_job(j), j.url):
                seen[j.key] = seen[dup_key(j)] = TODAY
                sent += 1
                time.sleep(0 if dry else delay)
    log.info("Enviadas: %d", sent)

    # Aviso si TODAS las fuentes fallan (máx. 1 aviso por día)
    if attempted and len(errors) == attempted and state["meta"].get("last_alert") != TODAY:
        tg.send("⚠️ <b>Ninguna fuente respondió en esta corrida.</b>\n"
                + html.escape("\n".join(errors)[:3000]))
        state["meta"]["last_alert"] = TODAY

    state["meta"]["known_sources"] = sorted(known | {j.source for j in raw})
    state["meta"]["last_run"] = TODAY  # solo la fecha: evita un commit por corrida
    if not dry:
        save_state(state, int(cfg.get("keep_days", 45)))


if __name__ == "__main__":
    main()
