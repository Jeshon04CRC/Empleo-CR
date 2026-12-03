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
from datetime import datetime, timedelta, timezone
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
    if j.posted:
        lines.append(f"🗓 {e(j.posted[:10] if re.match(r'\d{4}-\d\d-\d\d', j.posted) else j.posted)}")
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


def apply_filters(jobs: list[Job], cfg: dict) -> list[Job]:
    f = cfg.get("filters") or {}
    include = [norm(k) for k in f.get("include_title") or []]
    exclude = [norm(k) for k in f.get("exclude_title") or []]
    exclude_co = [norm(k) for k in f.get("exclude_company") or []]
    out = []
    for j in jobs:
        t, c = f" {norm(j.title)} ", norm(j.company)
        if not j.title or not j.url:
            continue
        if j.unfiltered:  # empresas pedidas explícitamente: pasan todas
            out.append(j)
            continue
        if any(f" {k} " in t for k in exclude) or any(k and k in c for k in exclude_co):
            continue
        # Fuentes "amplias" (todas las vacantes de una empresa) -> solo títulos tech
        if not j.scoped and include and not any(f" {k} " in t for k in include):
            continue
        out.append(j)
    return out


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
    max_per_run = int(tcfg.get("max_per_run", 25))
    delay = float(tcfg.get("delay_seconds", 3.2))
    state = load_state()
    seen = state["seen"]
    first_run = not state["meta"].get("initialized")

    raw, errors, attempted = collect(cfg)
    jobs = apply_filters(raw, cfg)

    # Nuevas = ni el id ni el par título+empresa se han enviado antes
    new, batch_keys = [], set()
    for j in jobs:
        if j.key in seen or dup_key(j) in seen or dup_key(j) in batch_keys:
            continue
        batch_keys.add(dup_key(j))
        new.append(j)
    new.sort(key=lambda j: j.posted if re.match(r"\d{4}-", j.posted or "") else "", reverse=True)
    log.info("Total: %d recolectadas, %d tras filtros, %d nuevas", len(raw), len(jobs), len(new))

    if first_run and not new:
        to_send = []  # todavía no hay nada que indexar; se reintenta la próxima corrida
    elif first_run:
        # Primera vez: no inundar el grupo. Se marcan todas como vistas y se
        # mandan solo las más recientes como muestra.
        sample = new[: int(tcfg.get("first_run_sample", 10))]
        tg.send(f"🤖 <b>Bot de empleos tech CR activo.</b>\n"
                f"Indexé {len(new)} ofertas actuales; te mando las {len(sample)} más recientes. "
                f"De aquí en adelante solo llegan las nuevas.")
        for j in new:
            seen[j.key] = seen[dup_key(j)] = TODAY
        to_send = sample
        state["meta"]["initialized"] = TODAY
    else:
        # Fuente agregada recién (ej. un portal nuevo en config.yaml): sus ofertas
        # actuales se indexan sin mandarlas, para no inundar el chat. Excepción:
        # empresas con all: true / linkedin.companies, que sí se mandan completas.
        known = set(state["meta"].get("known_sources") or [])
        if known:
            fresh = [j for j in new if j.source not in known and not j.unfiltered]
            for j in fresh:
                seen[j.key] = seen[dup_key(j)] = TODAY
            if fresh:
                log.info("%d ofertas de fuentes nuevas indexadas sin enviar", len(fresh))
            new = [j for j in new if j.source in known or j.unfiltered]
        to_send = new[:max_per_run]
        if len(new) > max_per_run:
            log.info("%d quedan para la próxima corrida", len(new) - max_per_run)

    sent = 0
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

    state["meta"]["known_sources"] = sorted(set(state["meta"].get("known_sources") or [])
                                            | {j.source for j in raw})
    state["meta"]["last_run"] = TODAY  # solo la fecha: evita un commit por corrida
    if not dry:
        save_state(state, int(cfg.get("keep_days", 45)))


if __name__ == "__main__":
    main()
