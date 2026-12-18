"""Campaign links and funnel reporting for the Telegram bot."""
import csv
import io
import hmac
import os
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.dependencies import get_current_user, require_csrf
from app.services import bot_subscribers
from app.services.section_access import can
from app.tmpl import templates

router = APIRouter()
PAGE = "/cabinet/superadmin/stats/telegram"
STATISTICS_HOME = "/cabinet/staff/statistics"
DB = Annotated[Session, Depends(get_db)]
CSRF = Annotated[None, Depends(require_csrf)]
UTM = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
MSK = timezone(timedelta(hours=3))


def require_report_user(user: Annotated[dict, Depends(get_current_user)]) -> dict:
    if user["nav_rank"] < 3 and not can_edit_links(user):
        raise HTTPException(403)
    return user


def can_edit_links(user: dict) -> bool:
    return can(user, "statistics:bot_links")


def require_link_editor(user: Annotated[dict, Depends(require_report_user)]) -> dict:
    if not can_edit_links(user):
        raise HTTPException(403)
    return user


ReportUser = Annotated[dict, Depends(require_report_user)]
Admin = Annotated[dict, Depends(require_link_editor)]
ReportUserId = Annotated[
    int | None, Query(gt=0, lt=2**63), BeforeValidator(lambda value: None if value == "" else value),
]
ReportDate = Annotated[date | None, Query(), BeforeValidator(lambda value: None if value == "" else value)]


@router.get(STATISTICS_HOME)
def statistics_home(request: Request, user: ReportUser):
    return templates.TemplateResponse(request, "staff_statistics.html", {"user": user, "page": PAGE})


def record(db, kind, code=None, uid=None, value="", event_key=None, payment_ref=None, at=None):
    db.execute(text("""
        INSERT INTO bot_events (uid, code, kind, value, event_key, payment_ref, at)
        VALUES (:uid, :code, :kind, :value, :event_key, :payment_ref, :at)
        ON CONFLICT (event_key) DO NOTHING
    """), dict(uid=uid, code=code, kind=kind, value=value, event_key=event_key,
              payment_ref=payment_ref, at=at.astimezone(timezone.utc) if at else datetime.now(timezone.utc)))
    db.commit()


def find_link(db, code):
    return db.execute(text("SELECT * FROM bot_links WHERE code=:code"), {"code": code}).mappings().first()


@router.get("/go/telegram/{code}")
def open_link(code: str, db: DB):
    username = os.getenv("FUNNEL_BOT_USERNAME", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) or not find_link(db, code):
        raise HTTPException(404)
    record(db, "click", code)
    return RedirectResponse(f"https://t.me/{username}?start={code}", headers={"Cache-Control": "no-store"})


class Event(BaseModel):
    uid: int = Field(gt=0, lt=2**63)
    kind: Literal["start", "button", "material", "step", "situation"]
    value: str = Field(default="", max_length=150)
    event_key: str = Field(pattern=r"^[a-f0-9]{32}$")
    at: AwareDatetime


class SubscriberProfile(BaseModel):
    username: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_]+$")
    first_name: str | None = Field(default=None, max_length=128, pattern=r"^[^\x00]*$")
    last_name: str | None = Field(default=None, max_length=128, pattern=r"^[^\x00]*$")


class ProfileEvent(BaseModel):
    uid: int = Field(gt=0, lt=2**63)
    kind: Literal["profile"]
    event_key: str = Field(pattern=r"^[a-f0-9]{32}$")
    at: AwareDatetime
    profile: SubscriberProfile


@router.post("/internal/telegram-analytics")
def ingest(event: Annotated[Event | ProfileEvent, Field(discriminator="kind")], db: DB,
           authorization: Annotated[str, Header()] = ""):
    key = os.getenv("FUNNEL_ANALYTICS_KEY", "")
    if not key or not secrets.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
        raise HTTPException(401)
    if isinstance(event, ProfileEvent):
        bot_subscribers.save_profile(db, event.uid, event.profile.model_dump(), event.at.astimezone(timezone.utc))
        return {"ok": True}
    link = find_link(db, event.value) if event.kind == "start" else None
    ref = hmac.digest(key.encode(), f"funnel-payment:{event.uid}".encode(), "sha256").hex()
    record(db, event.kind, link["code"] if link else None, event.uid, event.value,
           event.event_key, ref, event.at)
    return {"ok": True}


@router.get("/go/telegram-payment")
def open_payment(request: Request, db: DB):
    token = request.query_params.get("ref", "")
    uid = db.execute(text("SELECT uid FROM bot_events WHERE payment_ref=:ref LIMIT 1"),
                     {"ref": token}).scalar()
    if uid is not None:
        record(db, "payment_click", uid=uid)
    utm = db.execute(text("""
        SELECT l.* FROM bot_events e LEFT JOIN bot_links l ON l.code=e.code
        WHERE e.uid=:uid AND e.kind='start' ORDER BY e.at, e.id LIMIT 1
    """), {"uid": uid}).mappings().first()
    query = urlencode({name: utm[name] for name in UTM if utm and utm[name]})
    return RedirectResponse("/testpodgotovki" + ("?" + query if query else ""),
                            headers={"Cache-Control": "no-store"})


@router.post(PAGE)
def create_link(db: DB, user: Admin, csrf: CSRF,
                title: Annotated[str, Form(min_length=1, max_length=150)],
                utm_source: Annotated[str, Form(min_length=1, max_length=150)],
                utm_medium: Annotated[str, Form(min_length=1, max_length=150)],
                utm_campaign: Annotated[str, Form(min_length=1, max_length=150)],
                utm_content: Annotated[str, Form(max_length=150)] = "",
                utm_term: Annotated[str, Form(max_length=150)] = ""):
    if not all(field.strip() for field in (title, utm_source, utm_medium, utm_campaign)):
        raise HTTPException(422, "Заполните название, источник, канал и кампанию")
    db.execute(text("""
        INSERT INTO bot_links (code, title, utm_source, utm_medium, utm_campaign, utm_content, utm_term)
        VALUES (:code, :title, :utm_source, :utm_medium, :utm_campaign, :utm_content, :utm_term)
    """), dict(code=secrets.token_urlsafe(12), title=title.strip(), utm_source=utm_source.strip(),
               utm_medium=utm_medium.strip(), utm_campaign=utm_campaign.strip(),
               utm_content=utm_content.strip(), utm_term=utm_term.strip()))
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/{code}/archive")
def archive(code: str, db: DB, user: Admin, csrf: CSRF):
    db.execute(text("UPDATE bot_links SET archived=true WHERE code=:code"), {"code": code})
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


def csv_response(headers, rows, filename):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["'" + cell if isinstance(cell, str) and cell.lstrip().startswith(
            ("=", "+", "-", "@")) else cell for cell in row])
    return Response("\ufeff" + output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}.csv"',
                             "Cache-Control": "no-store"})


def moscow_time(value):
    if value is None:
        return ""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S")


def subscribers_view(request, db, user, *, since, until, code, source, campaign, uid, step,
                     username, inactive_hours, page_number, subscriber, export):
    if since == date.min or until == date.max or (since and until and since > until):
        raise HTTPException(400)
    if step == "all":
        step = None
    if step is not None and step not in bot_subscribers.STEPS:
        raise HTTPException(422)
    start = datetime.combine(since, time.min, MSK).astimezone(timezone.utc) if since else None
    end = datetime.combine(until + timedelta(days=1), time.min, MSK).astimezone(timezone.utc) if until else None
    username = username.strip().removeprefix("@")
    filters = bot_subscribers.subscriber_filter(
        start=start, end=end, code=code, source=source.strip(), campaign=campaign.strip(),
        step=step, username=username, uid=uid,
    )
    labels = bot_subscribers.STEPS
    statuses = bot_subscribers.STATUSES
    if export == "subscribers":
        rows = bot_subscribers.subscriber_report(db, filters, inactive_hours=inactive_hours, page=1)
        return csv_response(
            ("Telegram ID", "Имя", "Фамилия", "Username", "Первый запуск (МСК)",
             "Последняя активность (МСК)", "Ссылка", *UTM, "Текущий шаг",
             "Дата шага (МСК)", "Статус"),
            ((row["uid"], row["first_name"], row["last_name"], row["username"],
              moscow_time(row["first_at"]), moscow_time(row["last_activity"]), row["link_title"],
              *(row[name] for name in UTM), labels.get(row["step"], row["step"]),
              moscow_time(row["step_at"]), statuses[row["status"]]) for row in rows),
            "telegram-subscribers",
        )

    rows, counts, total, page_number, page_count = bot_subscribers.subscriber_report(
        db, filters, inactive_hours=inactive_hours, page=page_number, page_size=25,
    )
    distribution = {}
    for row in counts:
        step_label = labels.get(row["step"], row["step"])
        group = distribution.setdefault(step_label, dict.fromkeys(statuses, 0))
        group[row["status"]] += row["count"]
    card, visits = None, []
    if subscriber is not None:
        card_filter = bot_subscribers.subscriber_filter(
            start=None, end=None, code="", source="", campaign="", step=None, username="", uid=subscriber,
        )
        found = bot_subscribers.subscriber_report(db, card_filter, inactive_hours=inactive_hours, page=1)
        card = found.first()
        if card is None:
            raise HTTPException(404)
        visits = bot_subscribers.subscriber_history(db, subscriber)
    filter_values = dict(since=since, until=until, code=code, source=source, campaign=campaign,
                         uid=uid, step=step, username=username, inactive_hours=inactive_hours)
    query = urlencode({k: v for k, v in filter_values.items() if v is not None and (v != "" or k == "step")})
    links = db.execute(text("SELECT * FROM bot_links ORDER BY archived, title")).mappings().all()
    return templates.TemplateResponse(request, "bot_analytics.html", {
        "page": PAGE, "user": user, "subscriber_view": True, "links": links,
        "filters": filter_values, "query": "tab=subscribers&" + query, "subscribers": rows,
        "distribution": distribution, "total": total, "page_number": page_number, "page_count": page_count,
        "step_labels": labels, "statuses": statuses, "card": card, "visits": visits, "format_time": moscow_time,
    }, headers={"Cache-Control": "no-store"})


@router.get(PAGE)
def report(request: Request, db: DB, user: ReportUser, since: ReportDate = None,
           until: ReportDate = None, code: str = "", source: str = "", campaign: str = "",
           uid: ReportUserId = None,
           export: Literal["summary", "events", "subscribers"] | None = None,
           tab: Literal["report", "subscribers"] = "report",
           subscriber: ReportUserId = None, page_number: Annotated[int, Query(ge=1)] = 1,
           step: Annotated[str | None, Query(max_length=150)] = None,
           username: Annotated[str, Query(max_length=65)] = "",
           inactive_hours: Annotated[int, Query(ge=1, le=720)] = 24):
    if tab == "subscribers" or export == "subscribers":
        return subscribers_view(request, db, user, since=since, until=until, code=code, source=source,
                                campaign=campaign, uid=uid, step=step, username=username,
                                inactive_hours=inactive_hours, page_number=page_number,
                                subscriber=subscriber, export=export)
    today = datetime.now(MSK).date()
    since, until = since or today - timedelta(days=29), until or today
    if since == date.min or until < since or until == date.max:
        raise HTTPException(400)
    start, end = (datetime.combine(day, time.min, MSK).astimezone(timezone.utc)
                  for day in (since, until + timedelta(days=1)))
    links = db.execute(text("SELECT * FROM bot_links ORDER BY archived, title")).mappings().all()
    selected = {link["code"]: link for link in links if
                (not code or link["code"] == code) and (not source or link["utm_source"] == source)
                and (not campaign or link["utm_campaign"] == campaign)}
    if not (source or campaign) and code in ("", "unknown"):
        selected[None] = {"title": "Источник неизвестен"}
    events = db.execute(text("""
        SELECT e.*, first.at AS first_at, first.code AS first_code
        FROM bot_events e LEFT JOIN bot_events first ON first.id=(
            SELECT s.id FROM bot_events s WHERE s.uid=e.uid AND s.kind='start'
            ORDER BY s.at, s.id LIMIT 1
        )
        WHERE e.at >= :start AND e.at < :end ORDER BY e.at DESC, e.id DESC
    """), dict(start=start, end=end)).mappings()
    counters = {key: {} for key in selected}
    history = []
    for event in events:
        kind = event["kind"]
        if user["role_name"] == "модератор" and kind == "payment_click":
            continue
        key = event["code"] if kind == "click" else event["first_code"]
        person = event["uid"]
        if kind == "start" and event["code"] is not None and event["code"] in selected:
            counters[event["code"]].setdefault("tagged_start", set()).add(person)
        if key not in selected:
            if kind == "start" and event["code"] is not None and event["code"] in selected:
                if (uid is None or person == uid) and (export == "events" or len(history) < 200):
                    history.append(event)
            continue
        metric = f"{kind}/{event['value']}" if kind in ("step", "situation", "material", "button") else kind
        group = counters[key]
        if kind == "click":
            group[metric] = group.get(metric, 0) + 1
        else:
            group.setdefault(metric, set()).add(person)
        if (uid is None or person == uid) and (export == "events" or len(history) < 200):
            history.append(event)
    summary = [(key, selected[key]["title"], metric, count if isinstance(count, int) else len(count))
               for key, metrics in counters.items() for metric, count in sorted(metrics.items())]
    if export == "summary":
        return csv_response(("code", "link", "metric", "count"), summary, "telegram-summary")
    if export == "events":
        columns = ("uid", "at", "kind", "value", "code", "first_at", "first_code")
        return csv_response(columns, ([event[name] for name in columns] for event in history), "telegram-events")
    filters = {k: v for k, v in dict(since=since, until=until, code=code, source=source,
                                    campaign=campaign, uid=uid).items() if v}
    profile = {}
    if uid is not None:
        rows = db.execute(text("""
            SELECT kind, value, at, code FROM bot_events
            WHERE uid=:uid AND kind IN ('start', 'situation', 'step') ORDER BY at, id
        """), {"uid": uid}).mappings()
        for row in rows:
            if row["kind"] != "start" or "start" not in profile:
                profile[row["kind"]] = row
    return templates.TemplateResponse(request, "bot_analytics.html", {
        "user": user, "can_edit_links": can_edit_links(user), "page": PAGE,
        "links": links, "summary": summary, "history": history,
        "filters": filters, "query": urlencode(filters), "profile": profile, "selected": selected,
    }, headers={"Cache-Control": "no-store"})
