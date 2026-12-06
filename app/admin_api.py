"""Admin panel API: customers, bots and prices, payments, platform numbers.

Every route here requires the admin role. Customers never see each other's
data; the admin sees accounts, subscriptions and payments, plus usage counts,
but customers' leads and emails stay in their own workspaces.
"""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api import Me, _unlock, admin_only
from app.config import settings
from app.db import get_db
from app.models import (
    Bot, Campaign, CampaignRun, EmailMessage, Lead, Payment, Subscription, User, as_aware, utcnow,
)
from app.services import auth, billing, platform_mail, tenant, workspace

router = APIRouter(prefix="/api/admin", dependencies=[Depends(admin_only)])


def _iso(v):
    return as_aware(v).isoformat() if v else None


def _money(rows) -> dict:
    """{currency: whole units} from (currency, smallest-unit sum) rows."""
    return {cur: round((amount or 0) / 100, 2) for cur, amount in rows if cur}


def _mail_status() -> dict:
    base = settings.public_base_url
    return {"ready": platform_mail.ready(), "from": platform_mail.sender_address(),
            "provider": platform_mail.provider(), "host": settings.smtp_host, "last": platform_mail.last_result, "base_url": base,
            "recent": platform_mail.recent[:8],
            "base_url_local": any(h in base for h in ("127.0.0.1", "localhost")),
            "enforced": platform_mail.verification_enforced()}


@router.get("/mail-status")
def mail_status():
    return _mail_status()


@router.get("/overview")
def overview(db: Session = Depends(get_db)):
    now = utcnow()
    d30, d7 = now - dt.timedelta(days=30), now - dt.timedelta(days=7)
    customers = select(func.count(User.id)).where(User.role == "customer")
    live = (Subscription.revoked_at.is_(None)) & (Subscription.expires_at > now)

    paid_live = db.execute(select(Subscription).where(live, Subscription.kind == "paid")).scalars().all()
    mrr: dict[str, float] = {}
    for s in paid_live:
        monthly = s.amount / 100 / (12 if s.period == "year" else 1)
        mrr[s.currency] = round(mrr.get(s.currency, 0) + monthly, 2)

    signups = dict(db.execute(
        select(func.date(User.created_at), func.count(User.id))
        .where(User.role == "customer", User.created_at >= d30)
        .group_by(func.date(User.created_at))).all())
    revenue_days = db.execute(
        select(func.date(Payment.paid_at), Payment.currency, func.sum(Payment.amount))
        .where(Payment.status == "paid", Payment.paid_at >= d30)
        .group_by(func.date(Payment.paid_at), Payment.currency)).all()
    rev_map: dict[str, dict] = {}
    for day, cur, amount in revenue_days:
        rev_map.setdefault(str(day), {})[cur] = round((amount or 0) / 100, 2)
    series = []
    for i in range(29, -1, -1):
        day = (now - dt.timedelta(days=i)).date().isoformat()
        series.append({"day": day, "signups": signups.get(day, 0) or signups.get(dt.date.fromisoformat(day), 0),
                       "revenue": rev_map.get(day, {})})

    by_bot = dict(db.execute(
        select(Subscription.bot_key, func.count(func.distinct(Subscription.user_id)))
        .where(live, Subscription.kind.in_(("paid", "grant"))).group_by(Subscription.bot_key)).all())
    trials_by_bot = dict(db.execute(
        select(Subscription.bot_key, func.count(Subscription.id))
        .where(live, Subscription.kind == "trial").group_by(Subscription.bot_key)).all())
    names = {b.key: b.name for b in billing.catalog(db, include_inactive=True)}

    recent_pay = db.execute(
        select(Payment, User.email, User.name).join(User, User.id == Payment.user_id)
        .order_by(Payment.created_at.desc()).limit(8)).all()
    recent_users = db.execute(
        select(User).where(User.role == "customer").order_by(User.created_at.desc()).limit(8)).scalars().all()

    return {
        "customers": db.execute(customers).scalar_one(),
        "new_7d": db.execute(customers.where(User.created_at >= d7)).scalar_one(),
        "new_30d": db.execute(customers.where(User.created_at >= d30)).scalar_one(),
        "suspended": db.execute(customers.where(User.status == "suspended")).scalar_one(),
        "paying_customers": db.execute(select(func.count(func.distinct(Subscription.user_id)))
                                       .where(live, Subscription.kind == "paid")).scalar_one(),
        "active_subscriptions": len(paid_live),
        "live_trials": db.execute(select(func.count(Subscription.id))
                                  .where(live, Subscription.kind == "trial")).scalar_one(),
        "trials_started": db.execute(select(func.count(User.id))
                                     .where(User.trial_started_at.isnot(None))).scalar_one(),
        "mrr": mrr,
        "revenue_total": _money(db.execute(select(Payment.currency, func.sum(Payment.amount))
                                           .where(Payment.status == "paid").group_by(Payment.currency)).all()),
        "revenue_30d": _money(db.execute(select(Payment.currency, func.sum(Payment.amount))
                                         .where(Payment.status == "paid", Payment.paid_at >= d30)
                                         .group_by(Payment.currency)).all()),
        "series": series,
        "bots": [{"key": k, "name": names.get(k, k), "subscribers": by_bot.get(k, 0),
                  "trials": trials_by_bot.get(k, 0)} for k in names],
        "recent_payments": [{
            "id": p.id, "email": email, "name": name, "bot": names.get(p.bot_key, p.bot_key),
            "period": p.period, "currency": p.currency, "amount": p.amount, "status": p.status,
            "created_at": _iso(p.created_at),
        } for p, email, name in recent_pay],
        "recent_signups": [{"id": u.id, "name": u.name, "email": u.email, "company": u.company,
                            "created_at": _iso(u.created_at)} for u in recent_users],
        "razorpay_ready": billing.razorpay_ready(),
        "webhook_ready": bool(settings.razorpay_webhook_secret),
        "account_mail_ready": platform_mail.ready(),
        "account_mail": _mail_status(),
        # Agents, leads and emails still owned by the admin account, from
        # before the app had customers. The panel offers to move them.
        "admin_workspace": workspace.counts(db, tenant.admin_id(db)),
    }


@router.get("/customers")
def customers(q: str = "", status: str = "", db: Session = Depends(get_db)):
    stmt = select(User).where(User.role == "customer")
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(User.email).like(like), func.lower(User.name).like(like),
                              func.lower(User.company).like(like), User.phone.like(f"%{q.strip()}%")))
    if status:
        stmt = stmt.where(User.status == status)
    users = db.execute(stmt.order_by(User.created_at.desc()).limit(500)).scalars().all()
    ids = [u.id for u in users]
    leads = dict(db.execute(select(Lead.owner_id, func.count(Lead.id))
                            .where(Lead.owner_id.in_(ids)).group_by(Lead.owner_id)).all()) if ids else {}
    sent = dict(db.execute(select(EmailMessage.owner_id, func.count(EmailMessage.id))
                           .where(EmailMessage.owner_id.in_(ids), EmailMessage.status == "sent")
                           .group_by(EmailMessage.owner_id)).all()) if ids else {}
    paid = {}
    for uid, cur, amount in db.execute(
            select(Payment.user_id, Payment.currency, func.sum(Payment.amount))
            .where(Payment.user_id.in_(ids), Payment.status == "paid")
            .group_by(Payment.user_id, Payment.currency)).all() if ids else []:
        paid.setdefault(uid, {})[cur] = round((amount or 0) / 100, 2)
    out = []
    for u in users:
        access = billing.access_map(db, u.id)
        out.append({
            "id": u.id, "name": u.name, "email": u.email, "company": u.company, "phone": u.phone,
            "status": u.status, "created_at": _iso(u.created_at), "last_login_at": _iso(u.last_login_at),
            "access": access, "trial_bot": u.trial_bot, "trial_started_at": _iso(u.trial_started_at),
            "leads": leads.get(u.id, 0), "emails_sent": sent.get(u.id, 0), "paid": paid.get(u.id, {}),
        })
    return out


def _customer(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None or user.role != "customer":
        raise HTTPException(404, "user not found")
    return user


@router.get("/customers/{user_id}")
def customer_detail(user_id: int, db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    subs = db.execute(select(Subscription).where(Subscription.user_id == u.id)
                      .order_by(Subscription.created_at.desc())).scalars().all()
    pays = db.execute(select(Payment).where(Payment.user_id == u.id)
                      .order_by(Payment.created_at.desc())).scalars().all()
    camps = db.execute(select(Campaign).where(Campaign.owner_id == u.id)).scalars().all()
    runs = db.execute(select(func.count(CampaignRun.id)).where(CampaignRun.owner_id == u.id)).scalar_one()
    return {
        "id": u.id, "name": u.name, "email": u.email, "company": u.company, "phone": u.phone,
        "status": u.status,
        "email_verified": u.email_verified_at is not None, "terms_accepted_at": _iso(u.terms_accepted_at),
        "created_at": _iso(u.created_at), "last_login_at": _iso(u.last_login_at),
        "trial_bot": u.trial_bot, "trial_started_at": _iso(u.trial_started_at),
        "access": billing.access_map(db, u.id),
        "usage": {
            "campaigns": len(camps), "runs": runs,
            "leads": db.execute(select(func.count(Lead.id)).where(Lead.owner_id == u.id)).scalar_one(),
            "emails_sent": db.execute(select(func.count(EmailMessage.id)).where(
                EmailMessage.owner_id == u.id, EmailMessage.status == "sent")).scalar_one(),
        },
        "campaigns": [{"id": c.id, "name": c.name, "bot": c.service_category, "enabled": c.enabled}
                      for c in camps],
        "subscriptions": [{
            "id": s.id, "bot": s.bot_key, "kind": s.kind, "period": s.period,
            "currency": s.currency, "amount": s.amount, "starts_at": _iso(s.starts_at),
            "expires_at": _iso(s.expires_at), "revoked": s.revoked_at is not None, "note": s.note,
        } for s in subs],
        "payments": [{
            "id": p.id, "bot": p.bot_key, "period": p.period, "currency": p.currency,
            "amount": p.amount, "status": p.status, "order_id": p.order_id,
            "payment_id": p.provider_payment_id, "error": p.error,
            "created_at": _iso(p.created_at), "paid_at": _iso(p.paid_at),
        } for p in pays],
    }


class CustomerPatch(BaseModel):
    # "suspended" is what the panel calls Blocked: the account and all its data
    # are kept, but nobody can sign in and its agents and sending are paused.
    status: str | None = None
    email_verified: bool | None = None  # lets you confirm an address by hand
    name: str | None = Field(None, max_length=160)
    company: str | None = Field(None, max_length=160)


@router.patch("/customers/{user_id}")
def update_customer(user_id: int, payload: CustomerPatch, db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    if payload.status is not None:
        if payload.status not in ("active", "suspended"):
            raise HTTPException(400, "status must be active or suspended")
        u.status = payload.status
        if payload.status == "suspended":
            auth.destroy_all_sessions(db, u.id)  # signed out everywhere at once
    if payload.email_verified is not None:
        u.email_verified_at = utcnow() if payload.email_verified else None
    if payload.name is not None:
        u.name = payload.name.strip() or u.name
    if payload.company is not None:
        u.company = payload.company.strip() or None
    db.commit()
    auth._forget_sessions()  # so a block takes effect now, not after the 60 s cache
    return {"ok": True}


class GrantIn(BaseModel):
    bot: str
    days: int = Field(30, ge=1, le=3650)
    note: str = ""


@router.post("/customers/{user_id}/grant")
def grant_access(user_id: int, payload: GrantIn, me: Me = Depends(admin_only),
                 db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    if not db.execute(select(Bot).where(Bot.key == payload.bot)).scalar_one_or_none():
        raise HTTPException(404, "bot not found")
    sub = billing.grant(db, u.id, payload.bot, payload.days, payload.note)
    db.commit()
    _unlock(db, u.id, payload.bot)
    return {"ok": True, "expires_at": _iso(sub.expires_at)}


class RevokeIn(BaseModel):
    bot: str


@router.post("/customers/{user_id}/clear-leads")
def clear_user_leads(user_id: int, db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    return {"ok": True, **workspace.clear_leads(db, u.id)}


@router.delete("/customers/{user_id}")
def delete_customer(user_id: int, db: Session = Depends(get_db)):
    """Delete the account and everything it owns. This cannot be undone."""
    from app.scheduler import reschedule

    u = _customer(db, user_id)
    gone = workspace.delete_account(db, u)
    reschedule()
    return {"ok": True, "deleted": gone}


@router.post("/customers/{user_id}/revoke")
def revoke_access(user_id: int, payload: RevokeIn, db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    n = billing.revoke(db, u.id, payload.bot)
    db.commit()
    return {"ok": True, "revoked": n}


class ResetIn(BaseModel):
    password: str = Field(min_length=8, max_length=200)


@router.post("/customers/{user_id}/password")
def reset_password(user_id: int, payload: ResetIn, db: Session = Depends(get_db)):
    u = _customer(db, user_id)
    u.password_hash = auth.hash_password(payload.password)
    auth.destroy_all_sessions(db, u.id)
    db.commit()
    return {"ok": True}


class TestMailIn(BaseModel):
    to: str = Field(min_length=3, max_length=255)


@router.post("/test-email")
def test_email(payload: TestMailIn):
    """Send a real message now and say exactly what went wrong if it fails."""
    if "@" not in payload.to:
        raise HTTPException(422, "Enter a valid email address.")
    error = platform_mail.send_checked(
        payload.to.strip(), f"Test email from {settings.platform_name}",
        f"This is a test from {settings.platform_name}. If you can read this, sign-up confirmations "
        f"and password resets can be delivered.\n")
    return {"ok": error is None, "error": error, "from": platform_mail.sender_address()}


class TransferIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field("", max_length=200)
    name: str = Field("", max_length=160)


@router.post("/transfer-workspace")
def transfer_workspace(payload: TransferIn, db: Session = Depends(get_db)):
    """Hand the admin's own agents, leads and emails to a customer account."""
    if "@" not in payload.email:
        raise HTTPException(422, "Enter a valid email address.")
    try:
        return {"ok": True, **workspace.transfer_admin_workspace(
            db, email=payload.email, password=payload.password, name=payload.name)}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc))


# --- bots & prices -------------------------------------------------------------------

@router.get("/bots")
def list_bots(db: Session = Depends(get_db)):
    now = utcnow()
    live = (Subscription.revoked_at.is_(None)) & (Subscription.expires_at > now)
    subs = dict(db.execute(select(Subscription.bot_key, func.count(func.distinct(Subscription.user_id)))
                           .where(live, Subscription.kind == "paid").group_by(Subscription.bot_key)).all())
    revenue: dict[str, dict] = {}
    for key, cur, amount in db.execute(select(Payment.bot_key, Payment.currency, func.sum(Payment.amount))
                                       .where(Payment.status == "paid")
                                       .group_by(Payment.bot_key, Payment.currency)).all():
        revenue.setdefault(key, {})[cur] = round((amount or 0) / 100, 2)
    return [{**billing.bot_json(b), "subscribers": subs.get(b.key, 0), "revenue": revenue.get(b.key, {})}
            for b in billing.catalog(db, include_inactive=True)]


class BotIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    tagline: str = Field("", max_length=200)
    description: str = Field("", max_length=2000)
    features: list[str] = []
    active: bool = True
    sort_order: int = Field(100, ge=0, le=10000)
    price_inr_month: int = Field(ge=0, le=10_000_000)
    price_inr_year: int = Field(ge=0, le=100_000_000)
    price_usd_month: int = Field(ge=0, le=1_000_000)
    price_usd_year: int = Field(ge=0, le=10_000_000)
    # What the bot's agent does, and how long plans last. Optional so an older
    # page that doesn't send them leaves the current values alone.
    countries: list[str] | None = None
    sources: list[str] | None = None
    schedule_days: str | None = None
    schedule_time: str | None = None
    leads_per_run: int | None = Field(None, ge=1, le=500)
    min_score: int | None = Field(None, ge=0, le=100)
    trial_hours: int | None = Field(None, ge=1, le=24 * 60)
    month_days: int | None = Field(None, ge=1, le=366)
    year_days: int | None = Field(None, ge=1, le=3660)
    target: str | None = None


_DAYS = ("mon-fri", "daily", "weekends")


@router.put("/bots/{key}")
def update_bot(key: str, payload: BotIn, db: Session = Depends(get_db)):
    from app.scheduler import reschedule
    from app.seed import apply_bot_limits
    from app.services.compliance import COUNTRY_POLICY
    from app.services.discovery import available_sources

    bot = db.execute(select(Bot).where(Bot.key == key)).scalar_one_or_none()
    if bot is None:
        raise HTTPException(404, "bot not found")
    data = payload.model_dump(exclude_unset=True)
    if "features" in data:
        data["features"] = [f.strip()[:120] for f in data["features"] if f.strip()][:8]
    if "countries" in data:
        data["countries"] = [c for c in dict.fromkeys(data["countries"] or []) if c in COUNTRY_POLICY]
        if not data["countries"]:
            raise HTTPException(400, "Pick at least one country for this bot.")
    if "sources" in data:
        known = {s["key"] for s in available_sources()}
        data["sources"] = [s for s in dict.fromkeys(data["sources"] or []) if s in known]
    if data.get("target") not in (None, "no_website", "all"):
        raise HTTPException(400, "Target must be no_website or all.")
    if data.get("schedule_days") not in (None, *_DAYS):
        raise HTTPException(400, "Run days must be Mon-Fri, every day or weekends.")
    if data.get("schedule_time"):
        try:
            h, m = (int(p) for p in data["schedule_time"].split(":")[:2])
            assert 0 <= h < 24 and 0 <= m < 60
        except (ValueError, AssertionError):
            raise HTTPException(400, "Start time must be HH:MM.")
        data["schedule_time"] = f"{h:02d}:{m:02d}"
    for k, v in data.items():
        if k in ("trial_hours",) or v is not None:  # trial_hours may be cleared back to the default
            setattr(bot, k, v)
    # Every customer's agent for this bot follows the new limits straight away.
    changed = 0
    for c in db.execute(select(Campaign).where(Campaign.service_category == key,
                                               Campaign.owner_id != tenant.admin_id(db))).scalars():
        changed += apply_bot_limits(c, bot)
    db.commit()
    if changed:
        reschedule()
    return {**billing.bot_json(bot), "agents_updated": changed}


# --- payments ----------------------------------------------------------------------

@router.get("/payments")
def payments(status: str = "", db: Session = Depends(get_db)):
    stmt = select(Payment, User.email, User.name).join(User, User.id == Payment.user_id)
    if status:
        stmt = stmt.where(Payment.status == status)
    names = {b.key: b.name for b in billing.catalog(db, include_inactive=True)}
    rows = db.execute(stmt.order_by(Payment.created_at.desc()).limit(500)).all()
    return [{
        "id": p.id, "user_id": p.user_id, "email": email, "name": name,
        "bot": names.get(p.bot_key, p.bot_key), "period": p.period, "currency": p.currency,
        "amount": p.amount, "status": p.status, "order_id": p.order_id,
        "payment_id": p.provider_payment_id, "error": p.error,
        "created_at": _iso(p.created_at), "paid_at": _iso(p.paid_at),
    } for p, email, name in rows]


# --- scrapers the admin builds ------------------------------------------------------

import re as _re

from app.models import CustomSource
from app.services import tenant as _tenant
from app.services.discovery import custom as custom_scrapers


class ScraperIn(BaseModel):
    label: str = Field(min_length=2, max_length=120)
    kind: str
    url: str = Field(min_length=8, max_length=800)
    active: bool = True
    list_path: str = Field("", max_length=200)
    item_selector: str = Field("", max_length=300)
    fields: dict[str, str] = {}
    signal: str = "public_post"
    evidence: str = Field("", max_length=400)
    country: str = Field("", max_length=2)
    countries: list[str] = []
    services: list[str] = []
    link_is_website: bool = False
    filter_keywords: bool = False
    respect_robots: bool = True
    auth_header: str = Field("", max_length=60)
    auth_value: str = Field("", max_length=600)  # blank on edit keeps the saved key
    about: str = Field("", max_length=400)
    name_regex: str = Field("", max_length=80)
    bots: list[str] = []  # bots that should use it


def _scraper_json(r: CustomSource) -> dict:
    c = dict(r.config or {})
    return {"id": r.id, "key": r.key, "label": r.label, "kind": r.kind, "active": r.active,
            "config": c, "has_secret": bool(r.secret_enc), "last_test": r.last_test,
            "created_at": _iso(r.created_at)}


def _validate_scraper(p: ScraperIn) -> dict:
    if p.kind not in custom_scrapers.KINDS:
        raise HTTPException(400, "Type must be a JSON API, an RSS feed or a web page.")
    if not _re.match(r"^https?://", p.url.strip(), _re.I):
        raise HTTPException(400, "The address must start with http:// or https://")
    if p.kind == "json" and not p.fields.get("name"):
        raise HTTPException(400, "Say which field holds the business name.")
    if p.kind == "html" and not (p.item_selector.strip() and p.fields.get("name")):
        raise HTTPException(400, "A web page needs the CSS selector for one result and for the business name.")
    if p.name_regex.strip():
        try:
            _re.compile(p.name_regex)
        except _re.error:
            raise HTTPException(400, "The name pattern is not a valid regular expression.")
    if p.signal not in custom_scrapers.SIGNALS:
        raise HTTPException(400, "Choose what kind of evidence this scraper finds.")
    return {
        "url": p.url.strip(), "list_path": p.list_path.strip(), "item_selector": p.item_selector.strip(),
        "fields": {k: v.strip() for k, v in p.fields.items() if v and v.strip()},
        "signal": p.signal, "evidence": p.evidence.strip(), "country": p.country.strip().upper(),
        "countries": [c.upper() for c in p.countries], "services": p.services,
        "link_is_website": p.link_is_website, "filter_keywords": p.filter_keywords,
        "respect_robots": p.respect_robots, "auth_header": p.auth_header.strip(), "about": p.about.strip(),
        "name_regex": p.name_regex.strip(),
    }


def _sync_bots(db: Session, key: str, bots: list[str] | None) -> None:
    """Make exactly these bots use the scraper; agents already running follow."""
    from app.scheduler import reschedule
    from app.seed import apply_bot_limits

    if bots is None:
        return
    changed = 0
    for bot in db.execute(select(Bot)).scalars():
        has = key in (bot.sources or [])
        want = bot.key in bots
        if want and not has:
            bot.sources = [*(bot.sources or []), key]
        elif has and not want:
            bot.sources = [s for s in bot.sources if s != key]
        else:
            continue
        for c in db.execute(select(Campaign).where(Campaign.service_category == bot.key)).scalars():
            changed += apply_bot_limits(c, bot)
    db.flush()
    if changed:
        reschedule()


@router.get("/scrapers")
def list_scrapers(db: Session = Depends(get_db)):
    bots = db.execute(select(Bot)).scalars().all()
    rows = [r for r in db.execute(select(CustomSource).order_by(CustomSource.created_at.desc())).scalars()
            if not (r.config or {}).get("template")]  # ready-made platforms live under Settings
    return {"scrapers": [{**_scraper_json(r), "bots": [b.key for b in bots if r.key in (b.sources or [])]} for r in rows],
            "kinds": custom_scrapers.KINDS,
            "signals": {k: v[0] for k, v in custom_scrapers.SIGNALS.items()},
            "bots": [{"key": b.key, "name": b.name} for b in billing.catalog(db, include_inactive=True)]}


@router.post("/scrapers")
def create_scraper(payload: ScraperIn, db: Session = Depends(get_db)):
    cfg = _validate_scraper(payload)
    slug = _re.sub(r"[^a-z0-9]+", "_", payload.label.lower()).strip("_")[:30] or "scraper"
    key, n = f"custom_{slug}", 1
    while db.execute(select(CustomSource).where(CustomSource.key == key)).scalar_one_or_none():
        n += 1
        key = f"custom_{slug}_{n}"
    row = CustomSource(key=key, label=payload.label.strip(), kind=payload.kind, active=payload.active,
                       config=cfg, secret_enc=_tenant.encrypt(payload.auth_value) if payload.auth_value else None)
    db.add(row)
    db.flush()
    _sync_bots(db, key, payload.bots)
    db.commit()
    custom_scrapers.register_row(row)
    return {"ok": True, "id": row.id, "key": row.key}


@router.put("/scrapers/{scraper_id}")
def update_scraper(scraper_id: int, payload: ScraperIn, db: Session = Depends(get_db)):
    row = db.get(CustomSource, scraper_id)
    if row is None:
        raise HTTPException(404, "scraper not found")
    row.label, row.kind, row.active = payload.label.strip(), payload.kind, payload.active
    row.config = _validate_scraper(payload)
    if payload.auth_value:
        row.secret_enc = _tenant.encrypt(payload.auth_value)
    elif not payload.auth_header:
        row.secret_enc = None
    _sync_bots(db, row.key, payload.bots)
    db.commit()
    custom_scrapers.register_row(row)
    return {"ok": True}


@router.delete("/scrapers/{scraper_id}")
def delete_scraper(scraper_id: int, db: Session = Depends(get_db)):
    row = db.get(CustomSource, scraper_id)
    if row is None:
        raise HTTPException(404, "scraper not found")
    _sync_bots(db, row.key, [])
    db.delete(row)
    db.commit()
    custom_scrapers.unregister(row.key)
    return {"ok": True}


class TestIn(ScraperIn):
    id: int | None = None
    keyword: str = Field("", max_length=80)
    location: str = Field("", max_length=80)


@router.post("/scrapers/test")
def test_scraper(payload: TestIn, db: Session = Depends(get_db)):
    """Run it once now, without saving, and show what it would bring back."""
    cfg = _validate_scraper(payload)
    secret = payload.auth_value
    if not secret and payload.id:
        row = db.get(CustomSource, payload.id)
        secret = _tenant.decrypt(row.secret_enc) if row and row.secret_enc else ""
    scraper = custom_scrapers.CustomScraper(
        {"key": "test", "label": payload.label, "kind": payload.kind, "config": cfg, "active": True}, secret)
    result = scraper.discover(
        service_category=(payload.services or ["web_development"])[0],
        keywords=[payload.keyword] if payload.keyword else [], countries=[cfg["country"]] if cfg["country"] else [],
        locations=[payload.location] if payload.location else [], limit=15)
    report = {"found": len(result.prospects), "errors": result.errors[:5], "requests": result.queries[:5],
              "sample": [{"name": p.name, "website": p.website, "email": p.email, "phone": p.phone, "city": p.city,
                          "evidence": p.signals[0].quote if p.signals else "", "link": p.source_url}
                         for p in result.prospects[:10]]}
    if payload.id:
        row = db.get(CustomSource, payload.id)
        if row:
            row.last_test = {"at": utcnow().isoformat(), "found": report["found"], "errors": len(result.errors)}
            db.commit()
    return report


# --- lead platforms: paste a key, see whether it is connected ---------------------------

from app.services import platforms as plat


class ConnectIn(BaseModel):
    values: dict[str, str] = {}


class AddPlatformIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    key: str = Field(min_length=4, max_length=600)


@router.get("/platforms")
def list_platforms(db: Session = Depends(get_db)):
    return {"platforms": plat.overview(db),
            "ready_made": [{"name": t["name"], "about": t["about"], "signup": t["signup"]} for t in plat.CATALOG.values()]}


def _one(db: Session, pid: str) -> dict:
    return next(p for p in plat.overview(db) if p["id"] == pid)


@router.post("/platforms/add")
def add_platform(payload: AddPlatformIn, db: Session = Depends(get_db)):
    """Name + key is all it takes: the rest comes from the ready-made setup."""
    built = plat.find_builtin(payload.name)
    if built is not None:  # a platform the app already ships with: just connect its key
        if len(built["fields"]) > 1:
            raise HTTPException(400, f"{built['name']} needs {len(built['fields'])} values "
                                     f"({', '.join(f[2] for f in built['fields'])}). Use its row below.")
        plat.set_builtin_keys(db, built["id"], {built["fields"][0][0]: payload.key})
        db.commit()
        res = plat.run_check(db, built["id"])
        if res["ok"]:
            for src, services in plat.AUTO_USE.get(built["id"], {}).items():
                plat.attach_to_bots(db, src, services)
        db.commit()
        return {"ok": True, "platform": _one(db, built["id"]), "connected": res["ok"]}
    row, error = plat.add_from_catalog(db, payload.name, payload.key)
    if row is None:
        raise HTTPException(404, error)
    db.commit()
    custom_scrapers.register_row(row)
    res = plat.run_check(db, row.key)
    attached = 0
    if res["ok"]:
        attached = plat.attach_to_bots(db, row.key, row.config.get("services", []))
    db.commit()
    if attached:
        from app.scheduler import reschedule
        reschedule()
    return {"ok": True, "platform": _one(db, row.key), "connected": res["ok"]}


@router.post("/platforms/{pid}/connect")
def connect_platform(pid: str, payload: ConnectIn, db: Session = Depends(get_db)):
    if any(p["id"] == pid for p in plat.BUILTIN):
        if not any((v or "").strip() for v in payload.values.values()):
            raise HTTPException(400, "Paste the key first.")
        plat.set_builtin_keys(db, pid, payload.values)
    else:
        row = db.execute(select(CustomSource).where(CustomSource.key == pid)).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "platform not found")
        key = (payload.values.get("KEY") or "").strip()
        if not key:
            raise HTTPException(400, "Paste the key first.")
        row.secret_enc = _tenant.encrypt(key)
        db.flush()
        custom_scrapers.register_row(row)
    db.commit()
    res = plat.run_check(db, pid)
    if res["ok"]:
        changed = sum(plat.attach_to_bots(db, src, services) for src, services in plat.AUTO_USE.get(pid, {}).items())
        if changed:
            db.commit()
            from app.scheduler import reschedule
            reschedule()
    db.commit()
    return {"ok": True, "connected": res["ok"], "platform": _one(db, pid)}


@router.post("/platforms/{pid}/check")
def check_platform(pid: str, db: Session = Depends(get_db)):
    res = plat.run_check(db, pid)
    db.commit()
    return {"ok": res["ok"], "platform": _one(db, pid)}


@router.post("/platforms/check-all")
def check_all_platforms(db: Session = Depends(get_db)):
    for p in plat.overview(db):
        if p["state"] != "not_connected":
            plat.run_check(db, p["id"])
    db.commit()
    return {"platforms": plat.overview(db)}


@router.post("/platforms/{pid}/disconnect")
def disconnect_platform(pid: str, db: Session = Depends(get_db)):
    if any(p["id"] == pid for p in plat.BUILTIN):
        plat.clear_builtin_keys(db, pid)
    else:
        row = db.execute(select(CustomSource).where(CustomSource.key == pid)).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "platform not found")
        if (row.config or {}).get("template"):  # a ready-made platform: remove it and its bot links
            _sync_bots(db, row.key, [])
            db.delete(row)
            custom_scrapers.unregister(row.key)
        else:
            row.secret_enc = None
            custom_scrapers.register_row(row)
    db.commit()
    return {"ok": True, "platforms": plat.overview(db)}
