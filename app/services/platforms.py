"""Lead platforms: connect one by pasting its key, and see whether it works.

Three groups:

  built-in   Platforms the app already knows how to use. They need a key (or
             two). The key can come from the server's environment as before, or
             be pasted in the admin panel, which wins and is kept encrypted.
  catalog    Ready-made setups for platforms the app does not ship with. Name
             plus key is all it needs: the address, the fields, the evidence
             and the bots that should use it are filled in from here.
  custom     Anything the admin built by hand under Scrapers.

Every platform has a connection check: one small request that says whether the
platform answers and accepts the key. The last result is remembered, so the
page shows "Connected" or what is wrong without spending a search each visit.
"""

from __future__ import annotations

import datetime as dt
import logging
import re

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AppState, Bot, CustomSource, PlatformKey, utcnow
from app.services import tenant

log = logging.getLogger(__name__)
UA = {"User-Agent": settings.scraper_user_agent}
STATUS_KEY = "platform_status"


# ---------------------------------------------------------------------------
# Built-in platforms
# ---------------------------------------------------------------------------

BUILTIN = [
    {"id": "serper", "name": "Serper", "signup": "https://serper.dev",
     "about": "Google search for people who say they need what you sell, Google Maps businesses, and LinkedIn posts. One key powers three platforms.",
     "sources": ["serper", "serper_places", "linkedin_search"],
     "fields": [("SERPER_API_KEY", "serper_api_key", "API key")]},
    {"id": "brave", "name": "Brave Search", "signup": "https://brave.com/search/api/",
     "about": "A second web search with its own free quota, so agents find more people asking for what you sell.",
     "sources": ["brave_search"], "fields": [("BRAVE_API_KEY", "brave_api_key", "API key")]},
    {"id": "adzuna", "name": "Adzuna", "signup": "https://developer.adzuna.com",
     "about": "Job ads. A business hiring for the skill you sell has the problem and the budget.",
     "sources": ["adzuna"],
     "fields": [("ADZUNA_APP_ID", "adzuna_app_id", "App ID"), ("ADZUNA_APP_KEY", "adzuna_app_key", "App key")]},
    {"id": "brevo", "name": "Brevo (account emails)", "signup": "https://app.brevo.com/settings/keys/api",
     "about": "Sends sign-up confirmations and password resets over HTTPS, so they arrive even where the host blocks email ports (Render's free plan). Free: 300 emails a day. Verify your sender address in Brevo first.",
     "sources": [], "fields": [("BREVO_API_KEY", "brevo_api_key", "API key")]},
    {"id": "resend", "name": "Resend (account emails)", "signup": "https://resend.com/api-keys",
     "about": "The same job as Brevo: account emails over HTTPS. Needs your sending domain verified in Resend.",
     "sources": [], "fields": [("RESEND_API_KEY", "resend_api_key", "API key")]},
    {"id": "companies_house", "name": "UK Companies House", "signup": "https://developer.company-information.service.gov.uk",
     "about": "Brand-new UK companies, which often have no website yet.",
     "sources": ["companies_house"], "fields": [("COMPANIES_HOUSE_KEY", "companies_house_key", "API key")]},
    {"id": "sam_gov", "name": "SAM.gov", "signup": "https://sam.gov/content/api-keys",
     "about": "US federal contract opportunities.",
     "sources": ["sam_gov"], "fields": [("SAM_GOV_API_KEY", "sam_gov_api_key", "API key")]},
]
FREE = [
    {"id": "contracts_finder", "name": "UK Contracts Finder", "about": "Open UK public-sector contracts. No key needed.", "sources": ["contracts_finder"]},
    {"id": "find_a_tender", "name": "UK Find a Tender", "about": "Higher-value UK public contracts. No key needed.", "sources": ["find_a_tender"]},
    {"id": "hacker_news", "name": "Hacker News", "about": "Start-ups stating a need in public posts. No key needed.", "sources": ["hacker_news"]},
    {"id": "openstreetmap", "name": "OpenStreetMap", "about": "Free map data. Plenty of businesses, few emails. No key needed.", "sources": ["openstreetmap"]},
]

# When one of these connects for the first time, the bots it suits start using
# it. (They can still be changed under Bots & pricing.)
AUTO_USE = {
    "brave": {"brave_search": ["web_development", "digital_marketing", "ai_agent", "ai_automation", "computer_vision"]},
    "serper": {"serper_places": ["web_development", "digital_marketing"]},
}

# The values the server started with, so "disconnect" can fall back to them.
_ENV_ORIGINAL = {attr: getattr(settings, attr, "") for p in BUILTIN for _, attr, _ in p["fields"]}


# ---------------------------------------------------------------------------
# Catalog: name + key is all that is needed
# ---------------------------------------------------------------------------

ALL_SERVICES = ["web_development", "digital_marketing", "ai_agent", "ai_automation", "computer_vision"]
RECRUITERS = r"recruit|staffing|resourc|talent|agency|personnel|headhunt|search & selection|solutions? ltd"

CATALOG = {
    "reed": {
        "name": "Reed", "aliases": ["reed", "reed.co.uk", "reed jobs"], "signup": "https://www.reed.co.uk/developers",
        "about": "UK job ads. A business hiring for the skill you sell has the problem and the budget.",
        "kind": "json", "countries": ["GB"], "services": ALL_SERVICES,
        "config": {
            "url": "https://www.reed.co.uk/api/1.0/search?keywords={keyword}&locationName={location}&resultsToTake=50",
            "list_path": "results",
            "fields": {"name": "employerName", "text": "jobTitle", "url": "jobUrl", "city": "locationName"},
            "signal": "hiring_for_skill", "evidence": '{name} is advertising for "{text}".', "country": "GB",
            "countries": ["GB"], "auth_header": "Authorization", "auth_template": "Basic {key_basic}",
            "skip_regex": RECRUITERS, "respect_robots": False,
        },
    },
    "opencorporates": {
        "name": "OpenCorporates", "aliases": ["opencorporates", "open corporates"], "signup": "https://opencorporates.com/api_accounts/new",
        "about": "Company registers from many countries, newest first. New companies usually have no website yet.",
        "kind": "json", "countries": ["GB", "IE", "AU", "NZ"], "services": ["web_development", "digital_marketing"],
        "config": {
            "url": "https://api.opencorporates.com/v0.4/companies/search?q={keyword}&jurisdiction_code={country}"
                   "&order=incorporation_date&per_page=30&api_token={key}",
            "list_path": "results.companies",
            "fields": {"name": "company.name", "url": "company.opencorporates_url",
                       "city": "company.registered_address_in_full", "text": "company.incorporation_date"},
            "signal": "recently_incorporated", "evidence": "{name} was registered on {text} ({city}).",
            "countries": ["GB", "IE", "AU", "NZ"], "respect_robots": False,
        },
    },
}


_BUILTIN_ALIASES = {"brevo": "brevo", "sendinblue": "brevo", "resend": "resend", "serper": "serper", "serper.dev": "serper", "brave": "brave", "brave search": "brave",
                    "brave api": "brave", "adzuna": "adzuna", "companies house": "companies_house",
                    "uk companies house": "companies_house", "sam.gov": "sam_gov", "sam gov": "sam_gov", "sam": "sam_gov"}


def find_builtin(name: str) -> dict | None:
    n = re.sub(r"[^a-z0-9. ]", "", (name or "").lower()).strip()
    pid = _BUILTIN_ALIASES.get(n)
    return _builtin(pid) if pid else None


def find_template(name: str) -> tuple[str, dict] | None:
    n = re.sub(r"[^a-z0-9. ]", "", (name or "").lower()).strip()
    for tid, t in CATALOG.items():
        if n == tid or n in t["aliases"] or n == t["name"].lower():
            return tid, t
    return None


# ---------------------------------------------------------------------------
# Keys entered in the panel
# ---------------------------------------------------------------------------

def load_overrides(db: Session) -> int:
    """At start-up: keys pasted in the panel replace the environment's."""
    n = 0
    names = {env: attr for p in BUILTIN for env, attr, _ in p["fields"]}
    for row in db.execute(select(PlatformKey)).scalars():
        attr = names.get(row.env_name)
        value = tenant.decrypt(row.secret_enc)
        if attr and value:
            setattr(settings, attr, value)
            n += 1
    return n


def _builtin(pid: str) -> dict | None:
    return next((p for p in BUILTIN if p["id"] == pid), None)


def set_builtin_keys(db: Session, pid: str, values: dict[str, str]) -> None:
    p = _builtin(pid)
    for env, attr, label in p["fields"]:
        v = (values.get(env) or "").strip()
        if not v:
            continue
        row = db.get(PlatformKey, env)
        if row is None:
            db.add(PlatformKey(env_name=env, secret_enc=tenant.encrypt(v)))
        else:
            row.secret_enc, row.updated_at = tenant.encrypt(v), utcnow()
        setattr(settings, attr, v)
    db.flush()


def clear_builtin_keys(db: Session, pid: str) -> None:
    p = _builtin(pid)
    for env, attr, _ in p["fields"]:
        row = db.get(PlatformKey, env)
        if row is not None:
            db.delete(row)
        setattr(settings, attr, _ENV_ORIGINAL.get(attr, ""))
    db.flush()


def _mask(value: str) -> str:
    return ("•" * 6 + value[-4:]) if value and len(value) > 8 else ("•" * len(value))


# ---------------------------------------------------------------------------
# Connection checks - one small request each
# ---------------------------------------------------------------------------

def _get(url: str, **kw) -> httpx.Response:
    kw["headers"] = {**UA, **kw.get("headers", {})}
    return httpx.get(url, timeout=20, **kw)


def _judge(r: httpx.Response, ok_text: str = "Connected.") -> tuple[bool, str]:
    if r.status_code in (401, 403, 422):
        try:
            said = (r.json().get("message") or "")[:220]
        except ValueError:
            said = ""
        msg = f"The platform rejected the key (HTTP {r.status_code})."
        if "ip" in said.lower() and "unrecogni" in said.lower():
            return False, (msg + " Brevo is blocking this server's address: in Brevo open Security → Authorised IPs "
                           "and switch the blocking off (Render's address changes), then press Check.")
        return False, msg + (f" The platform says: {said}" if said else " Check you copied it whole.")
    if r.status_code == 429:
        return True, "Connected (rate limit reached right now, the key itself works)."
    if r.status_code != 200:
        return False, f"The platform answered HTTP {r.status_code}."
    return True, ok_text


def check_builtin(pid: str) -> tuple[bool, str]:
    s = settings
    try:
        if pid == "serper":
            if not s.serper_api_key:
                return False, "No key yet."
            r = httpx.post("https://google.serper.dev/search", timeout=20, headers={"X-API-KEY": s.serper_api_key},
                           json={"q": "test", "num": 1})
        elif pid == "brave":
            if not s.brave_api_key:
                return False, "No key yet."
            r = _get("https://api.search.brave.com/res/v1/web/search", params={"q": "test", "count": 1},
                     headers={"X-Subscription-Token": s.brave_api_key, "Accept": "application/json"})
        elif pid == "adzuna":
            if not (s.adzuna_app_id and s.adzuna_app_key):
                return False, "Needs both the App ID and the App key."
            r = _get("https://api.adzuna.com/v1/api/jobs/gb/search/1",
                     params={"app_id": s.adzuna_app_id, "app_key": s.adzuna_app_key, "results_per_page": 1, "what": "test"})
        elif pid == "brevo":
            if not s.brevo_api_key:
                return False, "No key yet."
            r = _get("https://api.brevo.com/v3/account", headers={"api-key": s.brevo_api_key, "accept": "application/json"})
        elif pid == "resend":
            if not s.resend_api_key:
                return False, "No key yet."
            r = _get("https://api.resend.com/domains", headers={"Authorization": f"Bearer {s.resend_api_key}"})
        elif pid == "companies_house":
            if not s.companies_house_key:
                return False, "No key yet."
            r = httpx.get("https://api.company-information.service.gov.uk/search/companies", timeout=20,
                          auth=(s.companies_house_key, ""), headers=UA, params={"q": "test", "items_per_page": 1})
        elif pid == "sam_gov":
            if not s.sam_gov_api_key:
                return False, "No key yet."
            today = dt.date.today()
            r = _get("https://api.sam.gov/opportunities/v2/search", params={
                "api_key": s.sam_gov_api_key, "limit": 1, "postedFrom": (today - dt.timedelta(days=7)).strftime("%m/%d/%Y"),
                "postedTo": today.strftime("%m/%d/%Y")})
        else:
            return False, "Unknown platform."
    except httpx.HTTPError as exc:
        return False, f"Could not reach the platform ({type(exc).__name__})."
    return _judge(r)


def check_free(pid: str) -> tuple[bool, str]:
    urls = {
        "contracts_finder": "https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search?size=1",
        "find_a_tender": "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages?limit=1",
        "hacker_news": "https://hn.algolia.com/api/v1/search?query=test&hitsPerPage=1",
        "openstreetmap": "https://nominatim.openstreetmap.org/search?q=Leeds&format=json&limit=1",
    }
    try:
        r = _get(urls[pid])
    except httpx.HTTPError as exc:
        return False, f"Could not reach it ({type(exc).__name__})."
    return (True, "Reachable. No key needed.") if r.status_code == 200 else (False, f"It answered HTTP {r.status_code}.")


def check_custom(row: CustomSource) -> tuple[bool, str]:
    from app.services.discovery import custom

    secret = tenant.decrypt(row.secret_enc) if row.secret_enc else ""
    scraper = custom.CustomScraper(row, secret)
    try:
        return scraper.probe()
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:200]


def _store(db: Session, pid: str, ok: bool, msg: str) -> dict:
    row = db.get(AppState, STATUS_KEY)
    data = dict((row.value or {}) if row else {})
    data[pid] = {"ok": ok, "msg": msg[:240], "at": utcnow().isoformat()}
    if row is None:
        db.add(AppState(key=STATUS_KEY, value=data))
    else:
        row.value, row.updated_at = data, utcnow()
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(row, "value")
    db.flush()
    return data[pid]


def run_check(db: Session, pid: str) -> dict:
    if _builtin(pid):
        ok, msg = check_builtin(pid)
    elif any(f["id"] == pid for f in FREE):
        ok, msg = check_free(pid)
    else:
        row = db.execute(select(CustomSource).where(CustomSource.key == pid)).scalar_one_or_none()
        if row is None:
            return {"ok": False, "msg": "Unknown platform.", "at": utcnow().isoformat()}
        ok, msg = check_custom(row)
    return _store(db, pid, ok, msg)


# ---------------------------------------------------------------------------
# The list the page shows
# ---------------------------------------------------------------------------

def _bots_using(db: Session, source_keys: list[str]) -> list[str]:
    return [b.key for b in db.execute(select(Bot)).scalars() if set(source_keys) & set(b.sources or [])]


def overview(db: Session) -> list[dict]:
    from app.services.discovery import REGISTRY

    status = (db.get(AppState, STATUS_KEY).value or {}) if db.get(AppState, STATUS_KEY) else {}
    stored = {r.env_name for r in db.execute(select(PlatformKey)).scalars()}
    out = []

    def state(pid: str, has_key: bool) -> dict:
        st = status.get(pid)
        if not has_key:
            return {"state": "not_connected", "message": "Add the key to connect.", "checked_at": None}
        if not st:
            return {"state": "unchecked", "message": "Key saved. Press Check to confirm it works.", "checked_at": None}
        return {"state": "connected" if st["ok"] else "problem", "message": st["msg"], "checked_at": st["at"]}

    for p in BUILTIN:
        have = [bool(getattr(settings, attr, "")) for _, attr, _ in p["fields"]]
        missing = [label for (_, attr, label) in p["fields"] if not getattr(settings, attr, "")]
        from_panel = any(env in stored for env, _, _ in p["fields"])
        out.append({
            "id": p["id"], "kind": "builtin", "name": p["name"], "about": p["about"], "signup": p["signup"],
            "fields": [{"env": env, "label": label, "has_value": bool(getattr(settings, attr, "")),
                        "masked": _mask(getattr(settings, attr, ""))} for env, attr, label in p["fields"]],
            "key_from": "panel" if from_panel else ("server" if all(have) else "none"),
            "sources": [{"key": k, "label": getattr(REGISTRY.get(k), "label", k)} for k in p["sources"]],
            "bots": _bots_using(db, p["sources"]), **state(p["id"], all(have)),
            **({"message": f"Still needed: {', '.join(missing)}."} if any(have) and not all(have) else {}),
        })
    for p in FREE:
        out.append({"id": p["id"], "kind": "free", "name": p["name"], "about": p["about"], "fields": [],
                    "sources": [{"key": k, "label": getattr(REGISTRY.get(k), "label", k)} for k in p["sources"]],
                    "bots": _bots_using(db, p["sources"]), "key_from": "none",
                    **({"state": "connected" if status[p["id"]]["ok"] else "problem", "message": status[p["id"]]["msg"],
                        "checked_at": status[p["id"]]["at"]} if p["id"] in status else
                       {"state": "unchecked", "message": "No key needed. Press Check to confirm it is reachable.", "checked_at": None})})
    for r in db.execute(select(CustomSource).order_by(CustomSource.created_at)).scalars():
        tid = (r.config or {}).get("template")
        t = CATALOG.get(tid) if tid else None
        needs_key = bool((r.config or {}).get("auth_header") or "{key}" in (r.config or {}).get("url", ""))
        out.append({
            "id": r.key, "kind": "catalog" if t else "custom", "name": t["name"] if t else r.label,
            "about": (t or {}).get("about") or (r.config or {}).get("about", ""), "signup": (t or {}).get("signup", ""),
            "fields": [{"env": "KEY", "label": "API key", "has_value": bool(r.secret_enc), "masked": "•" * 6 + " saved"}] if needs_key else [],
            "key_from": "panel" if r.secret_enc else "none", "sources": [{"key": r.key, "label": r.label}],
            "bots": _bots_using(db, [r.key]), "active": r.active, "db_id": r.id,
            **state(r.key, bool(r.secret_enc) or not needs_key),
        })
    return out


# ---------------------------------------------------------------------------
# Adding a catalog platform
# ---------------------------------------------------------------------------

def add_from_catalog(db: Session, name: str, key: str) -> tuple[CustomSource | None, str]:
    """Create (or re-key) a ready-made platform. Returns (row, error)."""
    found = find_template(name)
    if found is None:
        return None, (f"I don't have a ready-made setup for “{name}” yet. "
                      f"Ready now: {', '.join(t['name'] for t in CATALOG.values())}. "
                      "For anything else use Scrapers → Add scraper.")
    tid, t = found
    row = db.execute(select(CustomSource).where(CustomSource.key == f"cat_{tid}")).scalar_one_or_none()
    cfg = {**t["config"], "template": tid, "about": t["about"], "services": t["services"]}
    if row is None:
        row = CustomSource(key=f"cat_{tid}", label=t["name"], kind=t["kind"], active=True, config=cfg)
        db.add(row)
    else:
        row.config, row.active = cfg, True
    row.secret_enc = tenant.encrypt(key.strip())
    db.flush()
    return row, ""


def attach_to_bots(db: Session, source_key: str, services: list[str]) -> int:
    """Let the bots this platform suits use it, and bring their agents into line."""
    from app.seed import apply_bot_limits
    from app.models import Campaign

    changed = 0
    for bot in db.execute(select(Bot)).scalars():
        if bot.key in services and source_key not in (bot.sources or []):
            bot.sources = [*(bot.sources or []), source_key]
            for c in db.execute(select(Campaign).where(Campaign.service_category == bot.key)).scalars():
                changed += apply_bot_limits(c, bot)
    db.flush()
    return changed
