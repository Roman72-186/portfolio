"""Message scheduling and reporting for the separate Telegram funnel bot."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from app.services.bot_subscribers import STEP_ALIASES


MATERIALS = {
    "lesson": "Система уровней",
    "audio": "Голосовое «Что дальше?»",
    "lab": "Видео 3Dlab",
    "cabinet": "Видео «Личный кабинет»",
    "community": "Видео «Чат-комьюнити»",
    "results": "Карточка «5 фактов о нашей подготовке»",
    "sketch_trial": "Карточка тест-драйва",
    **{f"checklist_{i}": f"Чек-лист · карточка {i}" for i in range(1, 10)},
    **{f"program_{i}": f"Программа тест-драйва · карточка {i}" for i in range(1, 8)},
}
MODES = {"manual": "Вручную", "scheduled": "По времени", "step": "По шагу", "flow": "Сценарий бота"}
JOB_STATUSES = {
    "pending": "В очереди", "sending": "Отправляется", "sent": "Отправлено",
    "failed": "Ошибка", "skipped": "Пропущено", "uncertain": "Исход неизвестен",
    "cancelled": "Отменено",
}
REASONS = {
    "consent": "Нет согласия на рассылку",
    "unreachable": "Чат недоступен",
    "material": "Материал недоступен",
    "rejected": "Telegram отклонил сообщение",
    "connection": "Ответ Telegram не получен",
    "timeout": "Бот не подтвердил результат",
}
MESSAGE_TYPES = {
    "text": "Текст", "html": "Текст", "rich": "Текст", "photo": "Фото", "album": "Альбом",
    "video": "Видео", "audio": "Аудио", "voice": "Голосовое", "document": "Документ", "media": "Материал",
}
FUNNEL_ORDER = (
    ("greeting",), ("welcome-photo",), ("preparation-options",), ("checklist",),
    ("invite",), ("lesson",), ("audio",), ("sketch_lesson", "webinar"), ("graphics",), ("sketch_trial", "program"),
    ("lab", "cabinet", "community"), ("offer",), ("reviews",),
)


def step_order_sql(column):
    # The SQL tokens come from the funnel constants and internal column names.
    cases = []
    for rank, names in enumerate(FUNNEL_ORDER, start=1):
        names = (*names, *(old for old, current in STEP_ALIASES.items() if current in names))
        cases.extend(f"WHEN '{name}' THEN {rank}" for name in names)
    return f"CASE {column} {' '.join(cases)} ELSE 0 END"


def subscriber_exists(db, uid):
    return db.execute(text("""
        SELECT 1 WHERE EXISTS (SELECT 1 FROM bot_subscriber_profiles WHERE uid=:uid)
          OR EXISTS (SELECT 1 FROM bot_events WHERE uid=:uid
                     AND kind IN ('start', 'button', 'situation', 'step'))
    """), {"uid": uid}).scalar() is not None


def add_job(db, *, job_id, uid, mode, body, material, actor_id, actor_name, now, due, rule_id=None):
    db.execute(text("""
        INSERT INTO bot_message_jobs (id, uid, rule_id, mode, body, material, actor_id,
                                      actor_name, created_at, due_at)
        VALUES (:id, :uid, :rule, :mode, :body, :material, :actor, :name, :now, :due)
        ON CONFLICT DO NOTHING
    """), dict(id=job_id, uid=uid, rule=rule_id, mode=mode, body=body, material=material,
              actor=actor_id, name=actor_name, now=now, due=due))


def add_rule(db, *, rule_id, title, step, delay, body, material, actor_id, actor_name, now):
    db.execute(text("""
        INSERT INTO bot_message_rules (id, title, step, delay_minutes, body, material,
                                        actor_id, actor_name, created_at)
        VALUES (:id, :title, :step, :delay, :body, :material, :actor, :name, :now)
        ON CONFLICT (id) DO NOTHING
    """), dict(id=rule_id, title=title, step=step, delay=delay, body=body,
              material=material, actor=actor_id, name=actor_name, now=now))
    db.commit()


def enqueue_step(db, uid, step, at):
    step = STEP_ALIASES.get(step, step)
    lock = " FOR UPDATE" if db.bind.dialect.name == "postgresql" else ""
    rules = db.execute(text("""
        SELECT * FROM bot_message_rules
        WHERE step=:step AND disabled_at IS NULL AND created_at<=:at
        ORDER BY id
    """ + lock), {"step": step, "at": at}).mappings().all()
    now = datetime.now(timezone.utc)
    for rule in rules:
        add_job(db, job_id=uuid4().hex, uid=uid, mode="step", body=rule.body,
                material=rule.material, actor_id=rule.actor_id, actor_name=rule.actor_name,
                now=now, due=at + timedelta(minutes=rule.delay_minutes), rule_id=rule.id)


def disable_rule(db, rule_id, now):
    db.execute(text("""
        UPDATE bot_message_rules SET disabled_at=:now WHERE id=:id AND disabled_at IS NULL
    """), {"id": rule_id, "now": now})
    db.execute(text("""
        UPDATE bot_message_jobs SET status='cancelled', finished_at=:now
        WHERE rule_id=:id AND status='pending'
    """), {"id": rule_id, "now": now})
    db.commit()


def cancel_job(db, uid, job_id, now):
    db.execute(text("""
        UPDATE bot_message_jobs SET status='cancelled', finished_at=:now
        WHERE id=:id AND uid=:uid AND status='pending'
    """), {"id": job_id, "uid": uid, "now": now})
    db.commit()


def claim_job(db, now):
    # A worker can disappear after Telegram accepted the request. Never re-send that claim blindly.
    db.execute(text("""
        UPDATE bot_message_jobs SET status='uncertain', reason='timeout', finished_at=:now
        WHERE status='sending' AND claimed_at<=:expired
    """), {"now": now, "expired": now - timedelta(minutes=5)})
    lock = " FOR UPDATE SKIP LOCKED" if db.bind.dialect.name == "postgresql" else ""
    job = db.execute(text("""
        UPDATE bot_message_jobs SET status='sending', claim=:claim, claimed_at=:now
        WHERE id=(SELECT id FROM bot_message_jobs j WHERE j.status='pending' AND j.due_at<=:now
                    AND NOT EXISTS (SELECT 1 FROM bot_message_rules r
                                    WHERE r.id=j.rule_id AND r.disabled_at IS NOT NULL)
                  ORDER BY due_at, id LIMIT 1
    """ + lock + """) AND status='pending'
        RETURNING id, uid, body, material, claim
    """), {"claim": uuid4().hex, "now": now}).mappings().first()
    db.commit()
    return dict(job) if job else None


def finish_job(db, job_id, result, now):
    params = dict(id=job_id, claim=result.claim, now=now, reason=result.reason)
    if result.status == "retry":
        # Serialize with disable_rule before moving a claimed delivery back to the queue.
        if db.bind.dialect.name == "postgresql":
            db.execute(text("""
                SELECT r.id FROM bot_message_rules r
                JOIN bot_message_jobs j ON j.rule_id=r.id
                WHERE j.id=:id AND j.claim=:claim
                FOR UPDATE OF r
            """), params).first()
        db.execute(text("""
            WITH retry AS (
                SELECT j.id, r.disabled_at FROM bot_message_jobs j
                LEFT JOIN bot_message_rules r ON r.id=j.rule_id
                WHERE j.id=:id AND j.claim=:claim AND
                      (j.status='sending' OR (j.status='uncertain' AND j.reason='timeout'))
            )
            UPDATE bot_message_jobs
            SET status=CASE WHEN retry.disabled_at IS NULL THEN 'pending' ELSE 'cancelled' END,
                due_at=:due, claim=NULL, claimed_at=NULL, reason=NULL,
                finished_at=retry.disabled_at
            FROM retry WHERE bot_message_jobs.id=retry.id AND bot_message_jobs.claim=:claim
                AND (bot_message_jobs.status='sending'
                     OR (bot_message_jobs.status='uncertain' AND bot_message_jobs.reason='timeout'))
        """), dict(params, due=now + timedelta(seconds=result.retry_after)))
    else:
        sent_at = result.at.astimezone(timezone.utc) if result.status == "sent" else None
        db.execute(text("""
            UPDATE bot_message_jobs
            SET status=:status, reason=:reason, finished_at=:now, sent_at=:sent_at,
                follow_until=:follow_until, telegram_message_id=:message_id
            WHERE id=:id AND claim=:claim AND
                  (status='sending' OR (status='uncertain' AND reason='timeout'))
        """), dict(params, status=result.status, sent_at=sent_at,
                  follow_until=sent_at + timedelta(hours=24) if sent_at else None,
                  message_id=result.message_id))
    db.commit()


def history(db, uid, offset):
    return db.execute(text("""
        SELECT * FROM (
            SELECT id, mode, body, material, actor_name, created_at, due_at, sent_at, finished_at,
                   status, reason, COALESCE(sent_at, finished_at, created_at) AS listed_at
            FROM bot_message_jobs WHERE uid=:uid
            UNION ALL
            SELECT NULL, 'flow', CASE WHEN e.kind='material' THEN e.value || '|media' ELSE e.value END,
                   '', '', e.at, NULL, e.at, NULL, 'sent', NULL, e.at
            FROM bot_events e WHERE e.uid=:uid AND (
                e.kind='outbound' OR (e.kind='material' AND NOT EXISTS (
                    SELECT 1 FROM bot_events newer WHERE newer.uid=e.uid AND newer.kind='outbound'
                      AND newer.at<=e.at
                ))
            )
        ) AS history ORDER BY listed_at DESC, id LIMIT 51 OFFSET :offset
    """), {"uid": uid, "offset": offset}).mappings().all()


def rules(db):
    return db.execute(text("""
        SELECT r.*, SUM(CASE WHEN j.status='sent' THEN 1 ELSE 0 END) AS sent
        FROM bot_message_rules r LEFT JOIN bot_message_jobs j ON j.rule_id=r.id
        GROUP BY r.id ORDER BY CASE WHEN r.disabled_at IS NULL THEN 0 ELSE 1 END, r.created_at DESC
    """)).mappings().all()


def metrics(db, start, end):
    # Compare against the highest step already reached in the current run.
    next_order = step_order_sql("next_step.value")
    previous_order = step_order_sql("previous.value")
    return db.execute(text(f"""
        SELECT
            (SELECT COUNT(*) FROM bot_events WHERE kind='outbound' AND at>=:start AND at<:end) AS flow,
            COUNT(CASE WHEN j.mode='manual' THEN 1 END) AS manual,
            COUNT(CASE WHEN j.mode<>'manual' THEN 1 END) AS automatic,
            COUNT(DISTINCT CASE WHEN j.mode<>'manual' AND EXISTS (
                SELECT 1 FROM bot_events next_step
                WHERE next_step.uid=j.uid AND next_step.kind='step' AND next_step.value<>'invite'
                  AND next_step.at>j.sent_at
                  AND next_step.at<=j.follow_until
                  AND {next_order}>COALESCE((
                    SELECT MAX({previous_order})
                    FROM bot_events previous
                    WHERE previous.uid=j.uid AND previous.kind='step' AND previous.at<=j.sent_at
                      AND NOT EXISTS (
                          SELECT 1 FROM bot_events restart
                          WHERE restart.uid=j.uid AND restart.kind='start' AND restart.at<=j.sent_at
                            AND (restart.at>previous.at OR (restart.at=previous.at AND restart.id>previous.id))
                      )
                  ), 0)
                  AND EXISTS (
                      SELECT 1 FROM bot_events action
                      WHERE action.uid=j.uid AND action.kind IN ('button', 'situation')
                        AND action.at>j.sent_at AND action.at<=next_step.at
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM bot_events restart WHERE restart.uid=j.uid AND restart.kind='start'
                      AND restart.at>j.sent_at AND restart.at<=next_step.at
                  )
            ) THEN j.uid END) AS progressed
        FROM bot_message_jobs j WHERE j.status='sent' AND j.sent_at>=:start AND j.sent_at<:end
    """), {"start": start, "end": end}).mappings().one()
