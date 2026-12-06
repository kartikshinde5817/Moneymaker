"""Lead scrapers the admin adds from the panel.

Three kinds, all driven by settings rather than code:

  json  An API that returns JSON. Say where the list of results is and which
        field is the business name, website, phone, and so on.
  rss   An RSS or Atom feed (job boards, news, tender notices).
  html  An ordinary web page. Say which CSS selector is one result and which
        parts inside it are the name, link and text.

Every request goes through the same safe fetcher as the rest of the app: it
will not reach private networks, follows redirects only to public addresses,
and (for pages and feeds) obeys robots.txt. A scraper can therefore not be
turned against the server or its network, even by an admin typing a bad URL.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote_plus, urljoin
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from app.models import CustomSource
from app.services import catalog
from app.services.discovery.base import (
    EXPLICIT, INFERRED, REGISTRY, Prospect, RawSignal, SourceResult, keywords_for, utcnow,
)
from app.services.research.fetcher import fetch

log = logging.getLogger(__name__)

KINDS = {"json": "JSON API", "rss": "RSS / Atom feed", "html": "Web page (CSS selectors)"}

# What the evidence means, which decides how the email may talk about it.
SIGNALS = {
    "explicit_request": ("They publicly asked for this", EXPLICIT),
    "hiring_for_skill": ("They are hiring for this skill", EXPLICIT),
    "tender_match": ("An open tender or contract", EXPLICIT),
    "public_post": ("A public post describing the need", EXPLICIT),
    "no_website": ("The business has no website", INFERRED),
    "recently_incorporated": ("A newly registered business", INFERRED),
    "active_listing": ("A trading business listed in a directory", INFERRED),
}

MAX_URLS = 8       # requests per run, so one scraper cannot eat the run
MAX_BYTES_TEXT = 600
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


class _Safe(dict):
    def __missing__(self, key):
        return ""


def _dig(data, path: str):
    """data.items.0.name -> the value, or '' when any step is missing."""
    cur = data
    for part in [p for p in (path or "").split(".") if p != ""]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return ""
        if cur is None:
            return ""
    return cur


def _text(value) -> str:
    if isinstance(value, (dict, list)):
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(value or ""))).strip()


# --- parsing: each returns a list of flat dicts {field: text} ----------------------

def parse_json(body: str, cfg: dict) -> list[dict]:
    data = json.loads(body)
    items = _dig(data, cfg.get("list_path", "")) if cfg.get("list_path") else data
    if isinstance(items, dict):
        items = list(items.values())
    if not isinstance(items, list):
        raise ValueError(f"'{cfg.get('list_path') or 'the response'}' is not a list of results")
    rows = []
    for it in items:
        row = {k: _text(_dig(it, path)) for k, path in (cfg.get("fields") or {}).items() if path}
        row["_all"] = " ".join(_text(v) for v in (it.values() if isinstance(it, dict) else [it]))
        rows.append(row)
    return rows


def parse_rss(body: str, cfg: dict) -> list[dict]:
    if re.search(r"<!DOCTYPE|<!ENTITY", body[:4000], re.I):
        raise ValueError("feed uses XML entities, which are not allowed")
    root = ET.fromstring(body.encode("utf-8", "ignore"))
    rows = []
    for el in list(root.iter("item")) + [e for e in root.iter() if e.tag.endswith("}entry")]:
        def get(tag):
            for child in el:
                if child.tag.split("}")[-1] == tag:
                    return child.attrib.get("href") if tag == "link" and child.attrib.get("href") else (child.text or "")
            return ""
        rows.append({"title": _text(get("title")), "link": get("link").strip(), "text": _text(get("description") or get("summary") or get("content")),
                     "date": _text(get("pubDate") or get("updated") or get("published"))})
    return [{"name": r["title"], "url": r["link"], "text": r["text"], "title": r["title"], "date": r["date"],
             "_all": f"{r['title']} {r['text']}"} for r in rows]


def parse_html(body: str, cfg: dict, base_url: str) -> list[dict]:
    soup = BeautifulSoup(body, "lxml")
    sel = cfg.get("item_selector") or ""
    if not sel:
        raise ValueError("Item selector is required for a web page")
    rows = []
    for node in soup.select(sel)[:200]:
        row = {}
        for field, spec in (cfg.get("fields") or {}).items():
            if not spec:
                continue
            css, _, attr = spec.partition("@")
            target = node.select_one(css.strip()) if css.strip() else node
            if target is None:
                row[field] = ""
            elif attr:
                v = target.get(attr.strip(), "")
                row[field] = urljoin(base_url, v) if attr.strip() in ("href", "src") else _text(v)
            else:
                row[field] = _text(target.get_text(" "))
        row["_all"] = _text(node.get_text(" "))
        rows.append(row)
    return rows


# --- the scraper --------------------------------------------------------------------

class CustomScraper:
    needs_key = False

    def __init__(self, row: CustomSource | dict, secret: str = ""):
        g = row.get if isinstance(row, dict) else (lambda k, d=None: getattr(row, k, d))
        self.key = g("key")
        self.label = g("label")
        self.kind = g("kind")
        self.cfg = dict(g("config") or {})
        self.active = bool(g("active", True))
        self._secret = secret
        self.countries = list(self.cfg.get("countries") or [])
        self.services = list(self.cfg.get("services") or [])
        self.custom = True

    def available(self) -> bool:
        return self.active and bool(self.cfg.get("url"))

    # ------------------------------------------------------------------
    def _real(self, url: str) -> str:
        """The address with the API key put in. Never shown or stored anywhere."""
        return url.replace("{key}", quote_plus(self._secret)) if "{key}" in url else url

    def _urls(self, keywords: list[str], locations: list[str], country: str) -> list[str]:
        url = self.cfg.get("url", "").strip()
        subs = [url]
        if "{keyword}" in url:
            subs = [u.replace("{keyword}", quote_plus(k)) for u in subs for k in keywords[:4]] or [url]
        if "{location}" in url:
            locs = locations[:3] or [""]
            subs = [u.replace("{location}", quote_plus(loc)) for u in subs for loc in locs]
        subs = [u.replace("{country}", country.lower()).replace("{COUNTRY}", country.upper()) for u in subs]
        return list(dict.fromkeys(subs))[:MAX_URLS]

    def _headers(self) -> dict:
        h = {}
        name = (self.cfg.get("auth_header") or "").strip()
        if name and self._secret:
            import base64
            template = self.cfg.get("auth_template") or "{key}"
            basic = base64.b64encode(f"{self._secret}:".encode()).decode()
            h[name] = template.replace("{key_basic}", basic).replace("{key}", self._secret)
        return h

    def probe(self) -> tuple[bool, str]:
        """One small request, to tell whether the platform is reachable and the key is accepted."""
        urls = self._urls(["website"], ["Leeds"], (self.cfg.get("country") or "GB"))
        if not urls:
            return False, "No address set."
        if "{key}" in self.cfg.get("url", "") and not self._secret:
            return False, "No API key yet."
        res = fetch(self._real(urls[0]), respect_robots=bool(self.cfg.get("respect_robots", self.kind != "json")),
                    timeout=20, headers=self._headers())
        if res.status in (401, 403):
            return False, "The platform rejected the key (HTTP %s)." % res.status
        if not res.ok:
            return False, (res.error or f"HTTP {res.status}").replace(self._secret, "***") if self._secret else (res.error or f"HTTP {res.status}")
        try:
            rows = (parse_json(res.text, self.cfg) if self.kind == "json"
                    else parse_rss(res.text, self.cfg) if self.kind == "rss"
                    else parse_html(res.text, self.cfg, res.final_url or urls[0]))
        except Exception as exc:  # noqa: BLE001
            return False, f"Connected, but the reply could not be read ({type(exc).__name__})."
        return True, f"Connected. {len(rows)} sample results."

    def discover(self, *, service_category: str, keywords: list[str], countries: list[str],
                 locations: list[str], limit: int) -> SourceResult:
        out = SourceResult()
        if not self.available():
            return out
        if self.services and service_category not in self.services:
            return out
        kws = keywords_for(service_category, keywords)
        wanted = [c.upper() for c in (countries or []) if c]
        country = (self.cfg.get("country") or (wanted[0] if wanted else "GB")).upper()
        if self.countries and wanted and not set(self.countries) & set(wanted):
            return out  # this scraper does not cover the countries chosen
        seen: set[str] = set()
        for url in self._urls(kws, locations, country):
            if len(out.prospects) >= limit:
                break
            res = fetch(self._real(url), respect_robots=bool(self.cfg.get("respect_robots", self.kind != "json")),
                        timeout=20, headers=self._headers())
            if not res.ok:
                why = (res.error or 'HTTP ' + str(res.status))
                if self._secret:
                    why = why.replace(self._secret, "***").replace(quote_plus(self._secret), "***")
                out.errors.append(f"{self.label}: {why} for {url[:80]}")
                continue
            try:
                rows = (parse_json(res.text, self.cfg) if self.kind == "json"
                        else parse_rss(res.text, self.cfg) if self.kind == "rss"
                        else parse_html(res.text, self.cfg, res.final_url or url))
            except Exception as exc:  # noqa: BLE001 - a bad page must not stop the run
                out.errors.append(f"{self.label}: could not read {url[:60]} ({type(exc).__name__}: {exc})"[:300])
                continue
            out.queries.append((url[:200], len(rows)))
            for row in rows:
                p = self._to_prospect(row, kws, country, res.final_url or url, seen)
                if p:
                    out.prospects.append(p)
                    if len(out.prospects) >= limit:
                        break
        return out

    def _to_prospect(self, row: dict, kws: list[str], country: str, page: str, seen: set) -> Prospect | None:
        name = _text(row.get("name"))
        rx = self.cfg.get("name_regex")
        if rx:  # e.g. "^(.+?) is hiring" turns a headline into the company name
            try:
                m = re.search(rx, name)
                name = (m.group(1) if m and m.groups() else m.group(0) if m else "").strip()
            except re.error:
                pass
        name = name[:160]
        if len(name) < 2:
            return None
        text = _text(row.get("text") or row.get("_all"))
        if self.cfg.get("filter_keywords"):
            blob = f"{name} {text} {row.get('_all', '')}".lower()
            if not any(k.lower() in blob for k in kws):
                return None
        if self.cfg.get("skip_regex") and re.search(self.cfg["skip_regex"], name, re.I):
            return None  # e.g. recruitment agencies advertising on others' behalf
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        if key in seen:
            return None
        seen.add(key)
        link = urljoin(page, row.get("url") or "") if row.get("url") else page
        site = (row.get("website") or "").strip()
        if not site and self.cfg.get("link_is_website") and row.get("url"):
            site = link
        found = EMAIL_RE.search(text)
        email = (row.get("email") or (found.group(0) if found else "") or "").strip().lower() or None
        stype = self.cfg.get("signal") if self.cfg.get("signal") in SIGNALS else "public_post"
        template = self.cfg.get("evidence") or '{name}: {text}'
        tokens = _Safe({**{k: v for k, v in row.items() if not k.startswith("_")}, "name": name,
                        "text": text[:MAX_BYTES_TEXT], "url": link})
        try:
            quote = template.format_map(tokens)[:500]
        except (ValueError, KeyError, IndexError):
            quote = f"{name}: {text[:300]}"
        p = Prospect(
            name=name, source_kind="custom", source_url=link, country=country,
            city=row.get("city") or None, website=site or None, email=email,
            phone=(row.get("phone") or None), category=self.label, excerpt=f"{name}\n{text[:MAX_BYTES_TEXT]}",
            signals=[RawSignal(signal_type=stype, evidence_class=SIGNALS[stype][1], quote=quote,
                               observed_at=utcnow(), source_url=link, confidence=0.7)],
            extra={"website_verified": bool(site and self.cfg.get("link_is_website"))},
        )
        return p


# --- keeping the registry in step with the database ------------------------------------

def register_row(row: CustomSource) -> None:
    from app.services import tenant

    secret = tenant.decrypt(row.secret_enc) if row.secret_enc else ""
    REGISTRY[row.key] = CustomScraper(row, secret)


def unregister(key: str) -> None:
    REGISTRY.pop(key, None)


def load_all(db) -> int:
    """Called at start-up: every saved scraper becomes a platform again."""
    from sqlalchemy import select

    rows = db.execute(select(CustomSource)).scalars().all()
    for r in rows:
        register_row(r)
    return len(rows)
