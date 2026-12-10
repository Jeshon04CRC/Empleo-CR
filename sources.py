"""Fuentes de ofertas de empleo en Costa Rica.

Cada función recibe una sesión HTTP y su sección de config, y devuelve una
lista de Job. Si una fuente falla, lanza una excepción: bot.py la registra y
sigue con las demás, así que una fuente caída nunca tumba el bot completo.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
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
    description: str = ""
    detail_url: str = ""
    experience_months: int | None = None
    internship: bool = False
    observed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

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


def request(session, method: str, url: str, *, retries: int = 3, timeout: int = 25,
            **kw) -> requests.Response:
    """Petición con reintentos para 429/5xx/errores de red."""
    last = ""
    for attempt in range(retries):
        try:
            r = session.request(method, url, timeout=timeout, **kw)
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


def _description(markup: str) -> str:
    soup = BeautifulSoup(markup or "", "html.parser")
    for element in soup.find_all(["br", "p", "li", "div", "h2", "h3", "h4"]):
        element.append("\n")
    return "\n".join(line.strip() for line in soup.get_text().splitlines() if line.strip())


def _job_postings(data):
    if isinstance(data, list):
        for value in data:
            yield from _job_postings(value)
    elif isinstance(data, dict):
        kind = data.get("@type") or []
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield data
        yield from _job_postings(data.get("@graph"))


DESCRIPTION_SELECTORS = {
    "LinkedIn": ".show-more-less-html__markup",
    "Computrabajo": "div.mb40.pb40.bb1:has(h2), .js-o-descr, .job-detail .description",
    "elempleo": ".description-block, .js-offer-description, .offer-description",
    "Tecoloco": ".job-description, #job-description",
    "GetOnBoard": ".gb-job-description, .job-description",
    "Amazon": ".job-detail, #job-detail",
}


def load_details(job: Job) -> None:
    """Completa los datos de publicación y requisitos desde el anuncio público."""
    with make_session() as session:
        response = request(session, "GET", job.detail_url or job.url, retries=1, timeout=10)
    if "application/json" in response.headers.get("content-type", ""):
        info = response.json()
        if "jobPostingInfo" in info:
            info = info["jobPostingInfo"] or {}
            job.description = job.description or _description(info.get("jobDescription") or "")
            job.posted = job.posted or info.get("postedOn") or ""
        else:  # Greenhouse
            job.description = job.description or _description(unescape(info.get("content") or ""))
            job.posted = info.get("first_published") or job.posted
        return

    soup = BeautifulSoup(response.text, "html.parser")
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            info = next(_job_postings(json.loads(script.get_text())), None)
        except ValueError:
            continue
        if info is None:
            continue
        job.description = job.description or _description(info.get("description") or "")
        published = info.get("datePosted")
        if isinstance(published, str) and (len(published) > 10 or not job.posted):
            job.posted = published
        employment = info.get("employmentType") or []
        types = [employment] if isinstance(employment, str) else employment
        job.internship = any(str(kind).upper() in {"INTERN", "INTERNSHIP"} for kind in types)
        experience = info.get("experienceRequirements")
        if isinstance(experience, dict):
            months = experience.get("monthsOfExperience")
            if isinstance(months, int) or (isinstance(months, str) and months.isdecimal()):
                job.experience_months = int(months)
        elif isinstance(experience, str):
            job.description = f"{job.description}\n{experience}".strip()
        break

    selector = DESCRIPTION_SELECTORS.get(job.source)
    if selector and not job.description:
        element = soup.select_one(selector)
        if element:
            job.description = _description(str(element))


# --------------------------------------------------------------------------
# LinkedIn (endpoint público sin login) — cubre prácticamente todas las empresas
# --------------------------------------------------------------------------
LINKEDIN_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


def _linkedin_posted(card) -> str:
    stamp = card.select_one("time")
    if not stamp:
        return ""
    exact = stamp.get("datetime", "")
    return exact if len(exact) > 10 else _txt(stamp) or exact


def parse_linkedin(html: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    out: dict[str, Job] = {}
    for card in soup.select("[data-entity-urn]"):
        m = re.search(r"jobPosting:(\d+)", card.get("data-entity-urn", ""))
        if not m:
            continue
        jid = m.group(1)
        out[jid] = Job(
            source="LinkedIn",
            id=jid,
            title=_txt(card.select_one(".base-search-card__title")),
            company=_txt(card.select_one(".base-search-card__subtitle")),
            location=_txt(card.select_one(".job-search-card__location")),
            url=f"https://www.linkedin.com/jobs/view/{jid}",
            posted=_linkedin_posted(card),
            detail_url=f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}",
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
                posted=_linkedin_posted(card),
                detail_url=f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}",
            ))
    return list(out.values())


def _linkedin_search(session, keywords: str, cfg: dict, hours: int, pages: int,
                     company_re: re.Pattern | None = None) -> tuple[dict[str, Job], int]:
    jobs: dict[str, Job] = {}
    failures = 0
    for page in range(pages):
        params = {"keywords": keywords, "location": cfg.get("location", "Costa Rica"),
                  "f_TPR": f"r{hours * 3600}", "start": page * 25}
        if cfg.get("geo_id"):
            params["geoId"] = cfg["geo_id"]
        if cfg.get("experience"):
            params["f_E"] = str(cfg["experience"]).replace(" ", "")  # 1=Prácticas 2=Entry level
        try:
            r = request(session, "GET", LINKEDIN_URL, params=params, retries=1)
        except Exception as e:  # noqa: BLE001
            log.warning("LinkedIn '%s' p%d: %s", keywords, page, e)
            failures += 1
            break
        cards = parse_linkedin(r.text)
        for j in cards:
            # LinkedIn a veces mezcla remotos de otros países: quedarse con CR
            if j.location and not CR_RE.search(j.location):
                continue
            if company_re and not company_re.search(j.company):
                continue
            jobs.setdefault(j.id, j)
        time.sleep(random.uniform(1.5, 3.5))
        if len(cards) < 10:
            break
    return jobs, failures


def linkedin(session, cfg: dict) -> list[Job]:
    """Búsqueda general por palabras clave tech."""
    jobs: dict[str, Job] = {}
    failures = 0
    hours = int(cfg.get("hours_back", 24))
    pages = int(cfg.get("pages_per_keyword", 2))
    for kw in cfg.get("keywords", []):
        found, f = _linkedin_search(session, kw, cfg, hours, pages)
        failures += f
        for k, j in found.items():
            jobs.setdefault(k, j)
    if failures and not jobs:
        raise RuntimeError(f"LinkedIn no respondió ({failures} búsquedas fallidas)")
    return list(jobs.values())


def linkedin_company(session, cfg: dict, company: dict) -> list[Job]:
    """Vacantes de una empresa en Costa Rica, sin palabras clave de área."""
    company_re = re.compile(company.get("match") or re.escape(company["name"]), re.I)
    found, failures = _linkedin_search(
        session, company.get("query") or company["name"], cfg,
        int(company.get("hours_back", cfg.get("hours_back", 24))),
        int(company.get("pages", 4)), company_re)
    if failures and not found:
        raise RuntimeError(f"LinkedIn no respondió para {company['name']}")
    for j in found.values():
        j.company = j.company or company["name"]
    return list(found.values())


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
            description=_description("\n".join(j.get(key) or "" for key in (
                "description", "basic_qualifications", "preferred_qualifications",
            ))),
        ))
    return out


# --------------------------------------------------------------------------
# Workday (Intel, HP, Broadcom, Akamai, ...)
# --------------------------------------------------------------------------
def workday_company(session, name: str, url: str, search: str = "Costa Rica") -> list[Job]:
    p = urlparse(url)
    host = p.netloc
    tenant = host.split(".")[0]
    site = [s for s in p.path.split("/") if s and not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", s)][0]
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
                detail_url=f"https://{host}/wday/cxs/{tenant}/{site}{path}",
            ))
        offset += 20
        if len(posts) < 20 or offset >= int(data.get("total", 0) or 0):
            break
        time.sleep(0.5)
    return out


# --------------------------------------------------------------------------
# Cornerstone OnDemand (csod.com) — ej. BAC Credomatic (talento360)
# La página pública entrega una sesión de visitante; con ella se consulta la
# misma búsqueda de vacantes que hace el navegador, filtrando por país.
# --------------------------------------------------------------------------
def cornerstone(session, cfg: dict) -> list[Job]:
    corp = cfg["corp"]
    site = int(cfg.get("site_id", 1))
    culture = cfg.get("culture", "es-MX")
    country = cfg.get("country", "cr").lower()
    base = f"https://{corp}.csod.com/ux/ats/careersite/{site}/home"
    html = request(session, "GET", f"{base}?c={corp}&lang={culture}").text
    tok = re.search(r'"token"\s*:\s*"([^"]+)"', html)
    cloud = re.search(r'"cloud"\s*:\s*"(https://[^"]+)"', html)
    cid = re.search(r'"cultureID"\s*:\s*(\d+)', html)
    if not tok or not cloud:
        raise RuntimeError("no se encontró la sesión del portal (¿cambió el sitio?)")
    headers = {"Authorization": f"Bearer {tok.group(1)}", "Content-Type": "application/json",
               "Accept": "application/json", "csod-accept-language": culture}
    out, page = [], 1
    while page <= 10:
        body = {"careerSiteId": site, "careerSitePageId": site, "pageNumber": page,
                "pageSize": 50, "cultureId": int(cid.group(1)) if cid else 1,
                "searchText": "", "cultureName": culture, "states": [],
                "countryCodes": [country], "cities": [], "placeID": "", "radius": None,
                "postingsWithinDays": None, "customFieldCheckboxKeys": [],
                "customFieldDropdowns": [], "customFieldRadios": []}
        r = request(session, "POST", cloud.group(1).rstrip("/") + "/rec-job-search/external/jobs",
                    json=body, headers=headers)
        data = (r.json() or {}).get("data") or {}
        reqs = data.get("requisitions") or []
        for q in reqs:
            locs = q.get("locations") or []
            if locs and not any((l.get("country") or "").lower() == country for l in locs):
                continue
            loc = "; ".join(", ".join(x for x in [l.get("city"), l.get("state")] if x) for l in locs).strip("; ")
            d = q.get("postingEffectiveDate") or ""
            m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", d)
            out.append(Job(
                source=cfg.get("name", corp), id=str(q["requisitionId"]),
                title=" ".join((q.get("displayJobTitle") or "").split()),
                company=cfg.get("name", corp), location=loc or "Costa Rica",
                url=f"{base}/requisition/{q['requisitionId']}?c={corp}&lang={culture}",
                posted=f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else d, scoped=False,
                description=_description(q.get("externalDescription") or ""),
            ))
        if len(reqs) < 50 or page * 50 >= int(data.get("totalCount") or 0):
            break
        page += 1
    return out


# --------------------------------------------------------------------------
# Portales de empleo de Costa Rica
# --------------------------------------------------------------------------
def parse_elempleo(html: str, base_url: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for item in soup.select(".result-item"):
        a = item.select_one("a.js-offer-title")
        if not a:
            continue
        href = a.get("href", "")
        m = re.search(r"/(\d+)/?$", href)
        if not m:
            continue
        out.append(Job(
            source="elempleo", id=m.group(1),
            title=(a.get("title") or _txt(a)).strip(),
            company=_txt(item.select_one(".js-offer-company")) or "Empresa confidencial",
            location=_txt(item.select_one(".js-offer-city")) or "Costa Rica",
            url=urljoin(base_url, href),
            posted=_txt(item.select_one(".js-offer-date")).replace("Publicado", "").strip(),
            scoped=False,
        ))
    return out


def elempleo(session, cfg: dict) -> list[Job]:
    out: dict[str, Job] = {}
    for url in cfg.get("urls") or ["https://www.elempleo.com/cr/ofertas-empleo/"]:
        for j in parse_elempleo(request(session, "GET", url).text, url):
            out.setdefault(j.id, j)
        time.sleep(random.uniform(1, 2))
    return list(out.values())


def parse_tecoloco(html: str, base_url: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select(".job-card"):
        a = card.select_one("h2.title a") or card.select_one("a[jobid]")
        if not a:
            continue
        href = a.get("href", "")
        jid = a.get("jobid") or (re.search(r"/(\d+)/", href) or [None, None])[1]
        if not jid:
            continue
        out.append(Job(
            source="Tecoloco", id=str(jid), title=_txt(a),
            company=_txt(card.select_one(".subtitle")) or "Empresa confidencial",
            location=_txt(card.select_one(".sub-subtitle span")) or "Costa Rica",
            url=urljoin(base_url, href),
        ))
    return out


def tecoloco(session, cfg: dict) -> list[Job]:
    out: dict[str, Job] = {}
    for url in cfg.get("urls", []):
        for j in parse_tecoloco(request(session, "GET", url).text, url):
            out.setdefault(j.id, j)
        time.sleep(random.uniform(1, 2))
    return list(out.values())


def getonbrd(session, cfg: dict) -> list[Job]:
    """Get on Board: vacantes tech (casi todas remotas) abiertas a gente en Costa Rica."""
    r = request(session, "GET", "https://www.getonbrd.com/api/v0/search/jobs", params={
        "query": cfg.get("query", ""), "per_page": 100,
        "country_code": "CR", "expand": '["company"]'})
    out = []
    for x in r.json().get("data", []):
        a = x.get("attributes") or {}
        company = (((a.get("company") or {}).get("data") or {}).get("attributes") or {}).get("name", "")
        cities = ", ".join(a.get("location_cities") or []) if isinstance(a.get("location_cities"), list) else ""
        loc = "Remoto (abierto a CR)" if a.get("remote") else (cities or "Costa Rica")
        ts = a.get("published_at")
        posted = datetime.fromtimestamp(ts, timezone.utc).isoformat() if isinstance(ts, (int, float)) else (ts or "")
        out.append(Job("GetOnBoard", x["id"], a.get("title", ""), company or "—", loc,
                       (x.get("links") or {}).get("public_url") or f"https://www.getonbrd.com/jobs/{x['id']}",
                       posted, scoped=False, description=_description(a.get("description") or "")))
    return out


# --------------------------------------------------------------------------
# ATS con API pública: Greenhouse, Lever, Ashby, SmartRecruiters
# --------------------------------------------------------------------------
def _loc_ok(text: str, latam: bool) -> bool:
    if CR_RE.search(text or ""):
        return True
    return latam and bool(re.search(r"latam|latin america|am[eé]rica latina", text or "", re.I))


def greenhouse(session, name, slug, latam=False):
    api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    r = request(session, "GET", api, params={"content": "true"})
    return [Job(name, str(j["id"]), j["title"], name, j["location"]["name"],
                j["absolute_url"], j.get("first_published") or "", scoped=False,
                description=_description(unescape(j.get("content") or "")), detail_url=f"{api}/{j['id']}")
            for j in r.json().get("jobs", [])
            if _loc_ok((j.get("location") or {}).get("name", ""), latam)]


def lever(session, name, slug, latam=False):
    r = request(session, "GET", f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        locs = " / ".join([cats.get("location") or ""] + (cats.get("allLocations") or []))
        if _loc_ok(locs, latam):
            ts = j.get("createdAt")
            posted = datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat() if ts else ""
            details = "\n".join([j.get("description") or j.get("descriptionPlain") or "",
                                  *(section.get("content", "") for section in j.get("lists") or []),
                                  j.get("additional") or j.get("additionalPlain") or ""])
            out.append(Job(name, j["id"], j["text"], name, cats.get("location") or locs,
                           j["hostedUrl"], posted, scoped=False, description=_description(details)))
    return out


def ashby(session, name, slug, latam=False):
    r = request(session, "GET", f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    out = []
    for j in r.json().get("jobs", []):
        locs = " / ".join([j.get("location") or ""] +
                          [s.get("location", "") for s in j.get("secondaryLocations") or []])
        if _loc_ok(locs, latam):
            out.append(Job(name, j["id"], j["title"], name, j.get("location", ""),
                           j.get("jobUrl", ""), j.get("publishedAt") or "", scoped=False,
                           description=_description(j.get("descriptionHtml") or j.get("descriptionPlain") or ""),
                           internship=j.get("employmentType") == "Intern"))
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
                       j.get("releasedDate") or "", scoped=False))
    return out


ATS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby,
       "smartrecruiters": smartrecruiters}
