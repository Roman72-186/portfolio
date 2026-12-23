"""Build subscriber views from the Telegram events already stored by the platform."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import text


STEPS = {
    "": "Первый вход",
    "greeting": "Приветствие",
    "welcome-photo": "Знакомство с проектом",
    "preparation-options": "Выбор ситуации",
    "checklist": "Чек-лист",
    "invite": "Приглашение на урок",
    "lesson": "Система уровней",
    "audio": "Голосовое «Что дальше?»",
    "sketch_lesson": "Урок про эскизы",
    "sketch_trial": "Тест-драйв подготовки",
    "webinar": "Вебинар о графике",
    "graphics": "Самооценка графики",
    "program": "Программа пробной недели",
    "lab": "3Dlab",
    "cabinet": "Личный кабинет",
    "community": "Чат-комьюнити",
    "offer": "Хочу к вам",
    "reviews": "Отзывы учеников",
}
STEP_ALIASES = {"jan_offer": "offer", "welcome": "welcome-photo", "trial": "sketch_trial", "trial-photo": "sketch_trial"}
BUTTONS = {
    "webinar": "Получить видео", "program": "Посмотреть программу", "reviews": "Посмотреть отзывы",
    "graphics:0": "Скорее соответствует", "graphics:1": "Есть над чем работать",
    "graphics:2": "Сложно оценить",
}


def event_label(kind, value):
    if kind == "button" and value in BUTTONS:
        return BUTTONS[value]
    if value and kind in ("step", "material", "button"):
        return STEPS.get(STEP_ALIASES.get(value, value), value)
    return value


MAILING_STATUSES = {"subscribed": "Подписан", "unsubscribed": "Отписан"}
CHAT_STATUSES = {"blocked": "Бот заблокирован", "unblocked": "Бот разблокирован"}

SUBSCRIBERS = """
WITH activity AS (
    SELECT uid, MAX(CASE WHEN kind <> 'step' THEN at END) AS event_activity
    FROM bot_events
    WHERE uid IS NOT NULL AND kind IN ('start', 'button', 'situation', 'step')
    GROUP BY uid
),
subscriber_ids AS (
    SELECT uid FROM activity UNION SELECT uid FROM bot_subscriber_profiles
),
starts AS (
    SELECT uid, at, code, MAX(at) OVER (PARTITION BY uid) AS latest_start,
           ROW_NUMBER() OVER (PARTITION BY uid ORDER BY at, id) AS position
    FROM bot_events WHERE uid IS NOT NULL AND kind = 'start'
),
steps AS (
    SELECT uid, at, value,
           MAX(CASE WHEN value IN ('offer', 'jan_offer') THEN at END) OVER (PARTITION BY uid) AS offer_at,
           ROW_NUMBER() OVER (PARTITION BY uid ORDER BY at DESC, id DESC) AS position
    FROM bot_events WHERE uid IS NOT NULL AND kind = 'step'
),
subscribers AS (
    SELECT u.uid, p.username, p.first_name, p.last_name, s.at AS first_at, s.code,
           l.title AS link_title, l.utm_source, l.utm_medium, l.utm_campaign, l.utm_content, l.utm_term,
           (SELECT e.value FROM bot_events e WHERE e.uid=u.uid AND e.kind='situation'
            ORDER BY e.at DESC, e.id DESC LIMIT 1) AS situation,
           (SELECT e.value FROM bot_events e WHERE e.uid=u.uid AND e.kind='contact'
            AND e.value IN ('subscribed', 'unsubscribed') ORDER BY e.at DESC, e.id DESC LIMIT 1) AS mailing,
           (SELECT e.value FROM bot_events e WHERE e.uid=u.uid AND e.kind='contact'
            AND e.value IN ('blocked', 'unblocked') ORDER BY e.at DESC, e.id DESC LIMIT 1) AS chat,
           CASE WHEN t.value IN ('trial', 'trial-photo') THEN 'sketch_trial'
                WHEN t.value = 'jan_offer' THEN 'offer'
                WHEN t.value = 'welcome' THEN 'welcome-photo' ELSE COALESCE(t.value, '') END AS step,
           t.at AS step_at, t.offer_at, s.latest_start,
           CASE WHEN a.event_activity IS NULL OR p.observed_at > a.event_activity THEN p.observed_at
                ELSE a.event_activity END AS last_activity
    FROM subscriber_ids u
    LEFT JOIN activity a ON a.uid = u.uid
    LEFT JOIN starts s ON s.uid = u.uid AND s.position = 1
    LEFT JOIN steps t ON t.uid = u.uid AND t.position = 1 AND (s.latest_start IS NULL OR t.at >= s.latest_start)
    LEFT JOIN bot_links l ON l.code = s.code
    LEFT JOIN bot_subscriber_profiles p ON p.uid = u.uid
)
"""

STATUS_SQL = """
CASE WHEN offer_at IS NOT NULL AND (latest_start IS NULL OR offer_at >= latest_start) THEN 'completed'
     WHEN (step_at IS NULL OR step_at <= :cutoff)
          AND COALESCE(last_activity, step_at) <= :cutoff THEN 'stopped'
     ELSE 'active' END
"""
STATUSES = {"completed": "Открыл «Хочу к вам»", "stopped": "Остановился", "active": "В процессе"}


def save_profile(db, uid, profile, observed_at):
    db.execute(text("""
        INSERT INTO bot_subscriber_profiles (uid, username, first_name, last_name, observed_at)
        VALUES (:uid, :username, :first_name, :last_name, :observed_at)
        ON CONFLICT (uid) DO UPDATE SET username = excluded.username,
            first_name = excluded.first_name, last_name = excluded.last_name,
            observed_at = excluded.observed_at
        WHERE bot_subscriber_profiles.observed_at < excluded.observed_at
    """), dict(uid=uid, observed_at=observed_at, **profile))
    db.commit()


def subscriber_filter(*, start, end, code, source, campaign, step, username, uid):
    conditions = []
    params = {}
    for sql, name, value in (
        ("first_at >= :start", "start", start),
        ("first_at < :end", "end", end),
        ("code = :code", "code", code if code != "unknown" else None),
        ("LOWER(utm_source) = LOWER(:source)", "source", source),
        ("LOWER(utm_campaign) = LOWER(:campaign)", "campaign", campaign),
        ("step = :step", "step", step),
        ("LOWER(username) LIKE :username ESCAPE '!'", "username", username),
        ("uid = :uid", "uid", uid),
    ):
        if value is not None and (value != "" or name == "step"):
            conditions.append(sql)
            params[name] = value
    if "username" in params:
        escaped = params["username"].lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
        params["username"] = f"%{escaped}%"
    if code == "unknown":
        conditions.append("code IS NULL")
    return (" WHERE " + " AND ".join(conditions) if conditions else ""), params


def subscriber_report(db, filters, *, inactive_hours, page, page_size=None):
    where, params = filters
    params = dict(params, cutoff=datetime.now(timezone.utc) - timedelta(hours=inactive_hours))
    select = SUBSCRIBERS + f"SELECT *, {STATUS_SQL} AS status FROM subscribers" + where
    if page_size is None:
        return db.execute(text(select + " ORDER BY COALESCE(last_activity, step_at) DESC, uid"), params).mappings()

    distribution = db.execute(text(
        f"SELECT step, status, COUNT(*) AS count FROM ({select}) AS filtered GROUP BY step, status"
    ), params).mappings().all()
    total = sum(row["count"] for row in distribution)
    page_count = max(1, (total + page_size - 1) // page_size)
    page = min(page, page_count)
    subscribers = db.execute(text(select + " ORDER BY COALESCE(last_activity, step_at) DESC, uid LIMIT :limit OFFSET :offset"),
                             dict(params, limit=page_size, offset=(page - 1) * page_size)).mappings().all()
    return subscribers, distribution, total, page, page_count


def subscriber_history(db, uid):
    events = db.execute(text("""
        SELECT kind, value, at FROM bot_events
        WHERE uid=:uid AND kind IN ('start', 'step', 'button', 'situation')
        ORDER BY at, id
    """), {"uid": uid}).mappings()
    visits = []
    for event in events:
        if event["kind"] in ("step", "start"):
            step = event["value"] if event["kind"] == "step" else ""
            step = STEP_ALIASES.get(step, step)
            visits.append(dict(step=step,
                               entered_at=event["at"],
                               last_action_at=event["at"] if event["kind"] == "start" else None))
        elif visits:
            visits[-1]["last_action_at"] = event["at"]
    return visits[::-1]
