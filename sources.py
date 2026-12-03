"""Fuentes de ofertas de empleo en Costa Rica.

Cada función recibe una sesión HTTP y su sección de config, y devuelve una
lista de Job. Si una fuente falla, lanza una excepción: bot.py la registra y
sigue con las demás, así que una fuente caída nunca tumba el bot completo.
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("fuentes")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CR_RE = re.compile(r"costa\s*rica", re.I)
PROVINCIAS_RE = re.compile(
    r"\b(San Jos[eé]|Alajuela|Heredia|Cartago|Puntarenas|Lim[oó]n|Guanacaste)\b[^\n|]*",
    re.I,
)


@dataclass
class Job:
    source: str          # nombre que se muestra (LinkedIn, Intel, ...)
    id: str              # id único dentro de la fuente
    title: str
    company: str
    location: str
    url: str
    posted: str = ""     # fecha ISO o texto ("Hace 2 horas")
    scoped: bool = True  # True si la fuente ya filtra por puestos tech

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept-Language": "es-CR,es;q=0.9,en;q=0.8",
    })
    return s


class NotFound(Exception):
    pass


def request(session, method: str, url: str, *, retries: int = 3, **kw) -> requests.Response:
    """Petición con reintentos para 429/5xx/errores de red."""
    last = ""
    for attempt in range(retries):
        try:
            r = session.request(method, url, timeout=25, **kw)
        except requests.RequestException as e:
            last = str(e)
        else:
            if r.status_code == 200:
                return r
            if r.status_code in (404, 410, 422):
                raise NotFound(f"HTTP {r.status_code} en {url}")
            last = f"HTTP {r.status_code}"
        if attempt < retries - 1:
            time.sleep(3 * 2 ** attempt + random.random() * 2)
    raise RuntimeError(f"{url}: {last}")


def _txt(el) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el else ""


# --------------------------------------------------------------------------
# LinkedIn (endpoint público sin login) — cubre prácticamente todas las empresas
# --------------------------------------------------------------------------
LINKEDIN_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


def parse_linkedin(html: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    out: dict[str, Job] = {}
    for card in soup.select("[data-entity-urn]"):
        m = re.search(r"jobPosting:(\d+)", card.get("data-entity-urn", ""))
        if not m:
            continue
        jid = m.group(1)
        t = card.select_one("time")
        out[jid] = Job(
            source="LinkedIn",
            id=jid,
            title=_txt(card.select_one(".base-search-card__title")),
            company=_txt(card.select_one(".base-search-card__subtitle")),
            location=_txt(card.select_one(".job-search-card__location")),
            url=f"https://www.linkedin.com/jobs/view/{jid}",
            posted=t.get("datetime", "") if t else "",
        )
    # Variante de tarjeta sin data-entity-urn: sacar el id del enlace
    if not out:
        for a in soup.select("a.base-card__full-link, a[href*='/jobs/view/']"):
            m = re.search(r"/jobs/view/(?:[^/?]*-)?(\d{6,})", a.get("href", ""))
            if not m:
                continue
            card = a.find_parent("li") or a.parent
            jid = m.group(1)
            out.setdefault(jid, Job(
                source="LinkedIn",
                id=jid,
                title=_txt(card.select_one(".base-search-card__title")) or _txt(a),
                company=_txt(card.select_one(".base-search-card__subtitle")),
                location=_txt(card.select_one(".job-search-card__location")),
                url=f"https://www.linkedin.com/jobs/view/{jid}",
            ))
    return list(out.values())


def linkedin(session, cfg: dict) -> list[Job]:
    jobs: dict[str, Job] = {}
    location = cfg.get("location", "Costa Rica")
    seconds = int(cfg.get("hours_back", 24)) * 3600
    pages = int(cfg.get("pages_per_keyword", 2))
    failures = 0
    for kw in cfg.get("keywords", []):
        for page in range(pages):
            params = {"keywords": kw, "location": location,
                      "f_TPR": f"r{seconds}", "start": page * 25}
            if cfg.get("geo_id"):
                params["geoId"] = cfg["geo_id"]
            try:
                r = request(session, "GET", LINKEDIN_URL, params=params)
            except Exception as e:  # noqa: BLE001
                log.warning("LinkedIn '%s' p%d: %s", kw, page, e)
                failures += 1
                break
            cards = parse_linkedin(r.text)
            for j in cards:
                # LinkedIn a veces mezcla remotos de otros países: quedarse con CR
                if not j.location or CR_RE.search(j.location):
                    jobs.setdefault(j.id, j)
            time.sleep(random.uniform(1.5, 3.5))
            if len(cards) < 10:
                break
    if failures and not jobs:
        raise RuntimeError(f"LinkedIn no respondió ({failures} búsquedas fallidas)")
    return list(jobs.values())


# --------------------------------------------------------------------------
# Computrabajo Costa Rica (portal local, categoría Informática)
# --------------------------------------------------------------------------
def parse_computrabajo(html: str, base_url: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for art in soup.select("article[data-id]"):
        a = art.select_one("h2 a") or art.select_one("a.js-o-link")
        if not a:
            continue
        company = (_txt(art.select_one("a[offer-grid-article-company-url]"))
                   or _txt(art.select_one("p.dFlex a"))
                   or _txt(art.select_one("p a")))
        loc = _txt(art.select_one("span.mr10"))
        if not loc:
            m = PROVINCIAS_RE.search(art.get_text("\n", strip=True))
            loc = m.group(0).strip() if m else "Costa Rica"
        posted = _txt(art.select_one("p.fc_aux")) or _txt(art.select_one("[class*=fc_aux]"))
        out.append(Job(
            source="Computrabajo",
            id=art["data-id"],
            title=_txt(a),
            company=company or "Empresa confidencial",
            location=loc,
            url=urljoin(base_url, a.get("href", "").split("#")[0]),
            posted=posted,
        ))
    return out


def computrabajo(session, cfg: dict) -> list[Job]:
    out: dict[str, Job] = {}
    pages = int(cfg.get("pages", 2))
    for url in cfg.get("urls", []):
        for p in range(1, pages + 1):
            u = url if p == 1 else f"{url}{'&' if '?' in url else '?'}p={p}"
            r = request(session, "GET", u)
            jobs = parse_computrabajo(r.text, u)
            for j in jobs:
                out.setdefault(j.id, j)
            time.sleep(random.uniform(1, 2.5))
            if not jobs:
                break
    return list(out.values())


# --------------------------------------------------------------------------
# Amazon (API JSON de amazon.jobs)
# --------------------------------------------------------------------------
def amazon(session, cfg: dict) -> list[Job]:
    r = request(session, "GET", "https://www.amazon.jobs/en/search.json", params={
        "normalized_country_code[]": "CRI", "result_limit": 100,
        "sort": "recent", "offset": 0,
    })
    out = []
    for j in r.json().get("jobs", []):
        loc = j.get("normalized_location") or j.get("location") or ""
        # Defensa: si el filtro de país fallara, nunca mandar ofertas de otros países
        if j.get("country_code") != "CRI" and not CR_RE.search(loc) and ", CRI" not in loc:
            continue
        out.append(Job(
            source="Amazon", id=str(j.get("id_icims") or j.get("id")),
            title=j.get("title", ""), company=j.get("company_name") or "Amazon",
            location=loc or "Costa Rica",
            url="https://www.amazon.jobs" + j.get("job_path", ""),
            posted=j.get("posted_date", ""), scoped=False,
        ))
    return out


# --------------------------------------------------------------------------
# Workday (Intel, HP, Broadcom, Akamai, ...)
# --------------------------------------------------------------------------
def workday_company(session, name: str, url: str, search: str = "Costa Rica") -> list[Job]:
    p = urlparse(url)
    host = p.netloc
    tenant = host.split(".")[0]
    site = [s for s in p.path.split("/") if s and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", s)][-1]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    out, offset = [], 0
    while offset < 200:
        r = request(session, "POST", api, json={
            "appliedFacets": {}, "limit": 20, "offset": offset, "searchText": search,
        }, headers={"Accept": "application/json", "Content-Type": "application/json"})
        data = r.json()
        posts = data.get("jobPostings", [])
        for jp in posts:
            path = jp.get("externalPath", "")
            loc = jp.get("locationsText", "")
            if not CR_RE.search(f"{loc} {path.replace('-', ' ')}"):
                continue
            jid = (jp.get("bulletFields") or [path])[0]
            out.append(Job(
                source=name, id=str(jid), title=jp.get("title", ""), company=name,
                location=loc if CR_RE.search(loc) else "Costa Rica",
                url=f"https://{host}/{site}{path}",
                posted=jp.get("postedOn", ""), scoped=False,
            ))
        offset += 20
        if len(posts) < 20 or offset >= int(data.get("total", 0) or 0):
            break
        time.sleep(0.5)
    return out


# --------------------------------------------------------------------------
# ATS con API pública: Greenhouse, Lever, Ashby, SmartRecruiters
# --------------------------------------------------------------------------
def _loc_ok(text: str, latam: bool) -> bool:
    if CR_RE.search(text or ""):
        return True
    return latam and bool(re.search(r"latam|latin america|am[eé]rica latina", text or "", re.I))


def greenhouse(session, name, slug, latam=False):
    r = request(session, "GET", f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return [Job(name, str(j["id"]), j["title"], name, j["location"]["name"],
                j["absolute_url"], j.get("updated_at", "")[:10], scoped=False)
            for j in r.json().get("jobs", [])
            if _loc_ok((j.get("location") or {}).get("name", ""), latam)]


def lever(session, name, slug, latam=False):
    r = request(session, "GET", f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        locs = " / ".join([cats.get("location") or ""] + (cats.get("allLocations") or []))
        if _loc_ok(locs, latam):
            out.append(Job(name, j["id"], j["text"], name, cats.get("location") or locs,
                           j["hostedUrl"], scoped=False))
    return out


def ashby(session, name, slug, latam=False):
    r = request(session, "GET", f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    out = []
    for j in r.json().get("jobs", []):
        locs = " / ".join([j.get("location") or ""] +
                          [s.get("location", "") for s in j.get("secondaryLocations") or []])
        if _loc_ok(locs, latam):
            out.append(Job(name, j["id"], j["title"], name, j.get("location", ""),
                           j.get("jobUrl", ""), (j.get("publishedAt") or "")[:10], scoped=False))
    return out


def smartrecruiters(session, name, slug, latam=False):
    r = request(session, "GET", f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                params={"country": "cr", "limit": 100})
    out = []
    for j in r.json().get("content", []):
        loc = j.get("location") or {}
        loc_txt = ", ".join(x for x in [loc.get("city"), loc.get("country")] if x)
        if (loc.get("country") or "").lower() != "cr" and not _loc_ok(loc_txt, latam):
            continue
        out.append(Job(name, str(j["id"]), j["name"], name, loc_txt or "Costa Rica",
                       f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                       (j.get("releasedDate") or "")[:10], scoped=False))
    return out


ATS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby,
       "smartrecruiters": smartrecruiters}
