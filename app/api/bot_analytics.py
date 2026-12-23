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
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.dependencies import get_current_user, require_csrf
from app.models.user import User
from app.services import bot_messages, bot_subscribers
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
    timestamp = at.astimezone(timezone.utc) if at else datetime.now(timezone.utc)
    result = db.execute(text("""
        INSERT INTO bot_events (uid, code, kind, value, event_key, payment_ref, at)
        VALUES (:uid, :code, :kind, :value, :event_key, :payment_ref, :at)
        ON CONFLICT (event_key) DO NOTHING
    """), dict(uid=uid, code=code, kind=kind, value=value, event_key=event_key,
              payment_ref=payment_ref, at=timestamp))
    if kind == "step" and result.rowcount == 1:
        bot_messages.enqueue_step(db, uid, value, timestamp)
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
    kind: Literal["start", "button", "material", "step", "situation", "outbound", "contact"]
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


def require_bot_key(authorization: Annotated[str, Header()] = "") -> str:
    key = os.getenv("FUNNEL_ANALYTICS_KEY", "")
    if not key or not secrets.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
        raise HTTPException(401)
    return key


BotKey = Annotated[str, Depends(require_bot_key)]
JobId = Annotated[str, Form(pattern=r"^[a-f0-9]{32}$")]
MessageText = Annotated[str, Form(max_length=4000)]
MaterialKey = Annotated[str, Form(max_length=40)]


class MessageResult(BaseModel):
    claim: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Literal["sent", "failed", "skipped", "uncertain", "retry"]
    reason: Literal["consent", "unreachable", "material", "rejected", "connection"] | None = None
    at: AwareDatetime
    message_id: int | None = Field(default=None, gt=0, lt=2**63)
    retry_after: int | None = Field(default=None, ge=1, le=86400)

    @model_validator(mode="after")
    def check_result(self):
        if (self.status == "sent") != (self.message_id is not None):
            raise ValueError("message_id is required for a sent message only")
        if (self.status == "retry") != (self.retry_after is not None):
            raise ValueError("retry_after is required for a retry only")
        if not 2000 <= self.at.year < 9999:
            raise ValueError("invalid delivery date")
        return self


@router.post("/internal/telegram-analytics")
def ingest(event: Annotated[Event | ProfileEvent, Field(discriminator="kind")], db: DB, key: BotKey):
    if isinstance(event, ProfileEvent):
        bot_subscribers.save_profile(db, event.uid, event.profile.model_dump(), event.at.astimezone(timezone.utc))
        return {"ok": True}
    link = find_link(db, event.value) if event.kind == "start" else None
    ref = hmac.digest(key.encode(), f"funnel-payment:{event.uid}".encode(), "sha256").hex()
    record(db, event.kind, link["code"] if link else None, event.uid, event.value,
           event.event_key, ref, event.at)
    return {"ok": True}


@router.post("/internal/telegram-messages/claim")
def claim_message(response: Response, db: DB, key: BotKey):
    response.headers["Cache-Control"] = "no-store"
    return {"job": bot_messages.claim_job(db, datetime.now(timezone.utc))}


@router.post("/internal/telegram-messages/{job_id}/result")
def finish_message(job_id: str, result: MessageResult, db: DB, key: BotKey):
    bot_messages.finish_job(db, job_id, result, datetime.now(timezone.utc))
    return {"ok": True}


def validate_message(body, material):
    body = body.strip()
    if material and material not in bot_messages.MATERIALS:
        raise HTTPException(422, "Выберите материал из списка.")
    if not (body or material) or "\x00" in body:
        raise HTTPException(422, "Введите текст или выберите материал.")
    if len(body.encode("utf-16-le")) // 2 > (1024 if material else 4000):
        raise HTTPException(422, "Сократите текст до 1024 символов с материалом или до 4000 без него.")
    return body


def message_actor(db, user):
    actor_id = user.get("impersonated_by_id") or user["user_id"]
    actor = db.get(User, actor_id)
    return {"actor_id": actor_id, "actor_name": ((actor.name if actor else "") or f"Сотрудник {actor_id}")[:200]}


def redirect_to_subscriber_messages(request, uid):
    filter_names = {"since", "until", "page_number", "code", "source", "campaign", "uid",
                    "step", "username", "inactive_hours"}
    filters = [(name, value) for name, value in request.query_params.items() if name in filter_names]
    query = urlencode([("tab", "subscribers"), ("subscriber", uid), *filters])
    return RedirectResponse(f"{PAGE}?{query}#subscriber-messages", status_code=303)


@router.post(PAGE + "/messages")
def queue_message(request: Request, db: DB, user: Admin, csrf: CSRF, job_id: JobId,
                  uid: Annotated[int, Form(gt=0, lt=2**63)], body: MessageText = "",
                  material: MaterialKey = "", run_at: Annotated[str, Form(max_length=16)] = ""):
    if not bot_messages.subscriber_exists(db, uid):
        raise HTTPException(404)
    body = validate_message(body, material)
    now = datetime.now(timezone.utc)
    due = now
    if run_at:
        try:
            due = datetime.strptime(run_at, "%Y-%m-%dT%H:%M").replace(tzinfo=MSK).astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, "Укажите дату и время по Москве.") from exc
        if due <= now:
            raise HTTPException(422, "Укажите время в будущем.")
    bot_messages.add_job(db, job_id=job_id, uid=uid, mode="scheduled" if run_at else "manual",
                         body=body, material=material, now=now, due=due, **message_actor(db, user))
    db.commit()
    return redirect_to_subscriber_messages(request, uid)


@router.post(PAGE + "/messages/cancel")
def cancel_message(request: Request, db: DB, user: Admin, csrf: CSRF, job_id: JobId,
                   uid: Annotated[int, Form(gt=0, lt=2**63)]):
    bot_messages.cancel_job(db, uid, job_id, datetime.now(timezone.utc))
    return redirect_to_subscriber_messages(request, uid)


@router.post(PAGE + "/rules")
def create_message_rule(db: DB, user: Admin, csrf: CSRF, job_id: JobId,
                        title: Annotated[str, Form(min_length=1, max_length=120)],
                        step: Annotated[str, Form(min_length=1, max_length=150)],
                        delay: Annotated[int, Form(ge=0, le=10080)],
                        body: MessageText = "", material: MaterialKey = ""):
    if not title.strip() or "\x00" in title or step not in bot_subscribers.STEPS:
        raise HTTPException(422, "Укажите название правила и шаг воронки.")
    bot_messages.add_rule(db, rule_id=job_id, title=title.strip(), step=step, delay=delay,
                          body=validate_message(body, material), material=material,
                          now=datetime.now(timezone.utc), **message_actor(db, user))
    return RedirectResponse(f"{PAGE}?tab=messages#message-rules", status_code=303)


@router.post(PAGE + "/rules/disable")
def disable_message_rule(db: DB, user: Admin, csrf: CSRF, job_id: JobId):
    bot_messages.disable_rule(db, job_id, datetime.now(timezone.utc))
    return RedirectResponse(f"{PAGE}?tab=messages#message-rules", status_code=303)


@router.get("/go/telegram-payment")
def open_payment(request: Request, db: DB):
    slug = request.query_params.get("intake", "")
    if slug and not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", slug):
        raise HTTPException(404)
    token = request.query_params.get("ref", "")
    uid = db.execute(text("SELECT uid FROM bot_events WHERE payment_ref=:ref LIMIT 1"),
                     {"ref": token}).scalar()
    if uid is not None:
        record(db, "payment_click", uid=uid)
    utm = db.execute(text("""
        SELECT l.* FROM bot_events e LEFT JOIN bot_links l ON l.code=e.code
        WHERE e.uid=:uid AND e.kind='start' ORDER BY e.at, e.id LIMIT 1
    """), {"uid": uid}).mappings().first()
    params = {name: utm[name] for name in UTM if utm and utm[name]}
    if slug and utm and utm["code"]:
        from app.services.trial_orders import campaign_source
        params["source"] = campaign_source(slug, utm["code"])
    query = urlencode(params)
    target = f"/join/{slug}" if slug else "/testpodgotovki"
    return RedirectResponse(target + ("?" + query if query else ""),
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
                     username, inactive_hours, page_number, subscriber, export, message_page):
    if since == date.min or until == date.max or (since and until and since > until):
        raise HTTPException(400)
    step = bot_subscribers.STEP_ALIASES.get(step, step)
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
             "Дата шага (МСК)", "Статус", "Последняя выбранная ситуация", "Рассылка", "Доступ к боту"),
            ((row["uid"], row["first_name"], row["last_name"], row["username"],
              moscow_time(row["first_at"]), moscow_time(row["last_activity"]), row["link_title"],
              *(row[name] for name in UTM), labels.get(row["step"], row["step"]),
              moscow_time(row["step_at"]), statuses[row["status"]], row["situation"],
              bot_subscribers.MAILING_STATUSES.get(row["mailing"], ""),
              bot_subscribers.CHAT_STATUSES.get(row["chat"], "")) for row in rows),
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
    card, visits, messages = None, [], []
    if subscriber is not None:
        card_filter = bot_subscribers.subscriber_filter(
            start=None, end=None, code="", source="", campaign="", step=None, username="", uid=subscriber,
        )
        found = bot_subscribers.subscriber_report(db, card_filter, inactive_hours=inactive_hours, page=1)
        card = found.first()
        if card is None:
            raise HTTPException(404)
        visits = bot_subscribers.subscriber_history(db, subscriber)
        messages = bot_messages.history(db, subscriber, (message_page - 1) * 50)
    filter_values = dict(since=since, until=until, code=code, source=source, campaign=campaign,
                         uid=uid, step=step, username=username, inactive_hours=inactive_hours)
    query = urlencode({k: v for k, v in filter_values.items() if v is not None and (v != "" or k == "step")})
    links = db.execute(text("SELECT * FROM bot_links ORDER BY archived, title")).mappings().all()
    return templates.TemplateResponse(request, "bot_analytics.html", {
        "page": PAGE, "user": user, "subscriber_view": True, "event_label": bot_subscribers.event_label, "links": links,
        "filters": filter_values, "query": "tab=subscribers&" + query, "subscribers": rows,
        "distribution": distribution, "total": total, "page_number": page_number, "page_count": page_count,
        "step_labels": labels, "statuses": statuses, "card": card, "visits": visits, "format_time": moscow_time,
        "message_rows": messages[:50], "message_page": message_page, "more_messages": len(messages) > 50,
        "mailing_statuses": bot_subscribers.MAILING_STATUSES, "chat_statuses": bot_subscribers.CHAT_STATUSES,
        "can_message": can_edit_links(user), "request_key": uuid4().hex,
        "materials": bot_messages.MATERIALS, "message_modes": bot_messages.MODES,
        "message_statuses": bot_messages.JOB_STATUSES, "message_reasons": bot_messages.REASONS,
        "message_types": bot_messages.MESSAGE_TYPES,
    }, headers={"Cache-Control": "no-store"})


@router.get(PAGE)
def report(request: Request, db: DB, user: ReportUser, since: ReportDate = None,
           until: ReportDate = None, code: str = "", source: str = "", campaign: str = "",
           uid: ReportUserId = None,
           export: Literal["summary", "events", "subscribers"] | None = None,
           tab: Literal["report", "subscribers", "messages"] = "report",
           subscriber: ReportUserId = None, page_number: Annotated[int, Query(ge=1)] = 1,
           step: Annotated[str | None, Query(max_length=150)] = None,
           username: Annotated[str, Query(max_length=65)] = "",
           inactive_hours: Annotated[int, Query(ge=1, le=720)] = 24,
           message_page: Annotated[int, Query(ge=1, le=1000000)] = 1):
    if tab == "subscribers" or export == "subscribers":
        return subscribers_view(request, db, user, since=since, until=until, code=code, source=source,
                                campaign=campaign, uid=uid, step=step, username=username,
                                inactive_hours=inactive_hours, page_number=page_number,
                                subscriber=subscriber, export=export, message_page=message_page)
    today = datetime.now(MSK).date()
    since, until = since or today - timedelta(days=29), until or today
    if since == date.min or until < since or until == date.max:
        raise HTTPException(400)
    start, end = (datetime.combine(day, time.min, MSK).astimezone(timezone.utc)
                  for day in (since, until + timedelta(days=1)))
    if tab == "messages":
        return templates.TemplateResponse(request, "bot_analytics.html", {
            "user": user, "page": PAGE, "messages_view": True, "can_message": can_edit_links(user),
            "since": since, "until": until, "metrics": bot_messages.metrics(db, start, end),
            "rules": bot_messages.rules(db), "step_labels": bot_subscribers.STEPS, "format_time": moscow_time,
            "materials": bot_messages.MATERIALS, "request_key": uuid4().hex,
        }, headers={"Cache-Control": "no-store"})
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
        WHERE e.at >= :start AND e.at < :end AND e.kind NOT IN ('outbound', 'contact')
        ORDER BY e.at DESC, e.id DESC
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
        value = event["value"]
        if kind in ("step", "material") and value == "jan_offer":
            value = "offer"
        metric = f"{kind}/{value}" if kind in ("step", "situation", "material", "button") else kind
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
        "event_label": bot_subscribers.event_label, "links": links, "summary": summary, "history": history,
        "filters": filters, "query": urlencode(filters), "profile": profile, "selected": selected,
    }, headers={"Cache-Control": "no-store"})
