import csv
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from app.services import bot_messages
from test_bot_analytics import analytics_tables


PAGE = "/cabinet/superadmin/stats/telegram"
WORKER = "/internal/telegram-messages"
AUTH = {"Authorization": "Bearer test-key"}
UID = 1_234_123


def event(client, kind, value="", *, uid=UID, at=None, key=None):
    response = client.post("/internal/telegram-analytics", headers=AUTH, json={
        "uid": uid, "kind": kind, "value": value, "event_key": key or uuid4().hex,
        "at": (at or datetime.now(timezone.utc)).isoformat(),
    })
    assert response.status_code == 200


def claim(client):
    response = client.post(f"{WORKER}/claim", headers=AUTH)
    assert response.status_code == 200
    return response.json()["job"]


def finish(client, job, **kwargs):
    response = client.post(f"{WORKER}/{job['id']}/result", headers=AUTH, json={
        "claim": job["claim"], "at": datetime.now(timezone.utc).isoformat(), **kwargs,
    })
    assert response.status_code == 200


def test_marketer_queues_messages_and_reads_history(client, db, monkeypatch, user_factory,
                                                    session_factory, analytics_tables):
    from app.models.section_access import SectionAccessRule

    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    user = user_factory(vk_id=56781, role_name="модератор", name="Тестовый маркетолог")
    client.cookies.set("session_id", session_factory(user).id)
    event(client, "start")
    event(client, "outbound", "greeting|html")
    target = f"{PAGE}?tab=subscribers&subscriber={UID}"
    assert "Написать вручную" not in client.get(target).text
    post_data = dict(uid=UID, job_id=uuid4().hex, body="Проверь свой эскиз", material="lesson")
    assert client.post(f"{PAGE}/messages", data=post_data).status_code == 403
    db.add(SectionAccessRule(section_key="statistics:bot_links", user_id=user.id, level="edit"))
    db.commit()
    assert "Написать вручную" in client.get(target).text
    assert client.post(f"{PAGE}/messages", data=dict(post_data, uid=UID + 1)).status_code == 404
    assert client.post(f"{PAGE}/messages", data=dict(post_data, body="😀" * 513)).status_code == 422
    assert client.post(f"{PAGE}/messages", data=dict(post_data, material="invalid")).status_code == 422
    for _ in range(2):
        response = client.post(f"{PAGE}/messages", data=post_data, follow_redirects=False)
        assert response.status_code == 303
    assert client.post(f"{WORKER}/claim", headers={"Accept": "application/json"}).status_code == 401
    job = claim(client)
    assert job["material"] == "lesson" and job["body"] == post_data["body"]
    assert claim(client) is None
    finish(client, job, status="sent", message_id=183)
    finish(client, job, status="failed", reason="rejected")
    event(client, "situation", "Готовлюсь самостоятельно")
    event(client, "contact", "subscribed")
    event(client, "contact", "blocked")
    event(client, "contact", "unsubscribed")
    card = client.get(target).text
    for label in ("Тестовый маркетолог", "Проверь свой эскиз", "Отправлено", "Отписан", "Приветствие",
                  "Готовлюсь самостоятельно", "Бот заблокирован"):
        assert label in card
    export = client.get(PAGE, params={"export": "subscribers", "since": "", "until": "", "uid": UID})
    row, = csv.DictReader(export.text.lstrip("\ufeff").splitlines())
    assert row["Последняя выбранная ситуация"] == "Готовлюсь самостоятельно"
    assert row["Рассылка"] == "Отписан"
    assert row["Доступ к боту"] == "Бот заблокирован"
    assert "payment_click" not in client.get(PAGE, params={"export": "events"}).text

    scheduled = dict(post_data, job_id=uuid4().hex, run_at="2099-12-19T13:05")
    assert client.post(f"{PAGE}/messages", data=scheduled, follow_redirects=False).status_code == 303
    assert claim(client) is None
    assert "19.12.2099 13:05:00" in client.get(target).text
    assert client.post(f"{PAGE}/messages/cancel", data={"uid": UID, "job_id": scheduled["job_id"]},
                       follow_redirects=False).status_code == 303
    assert "Отменено" in client.get(target).text


def test_step_rule_replay_queue_and_conversion(db, admin_client, analytics_tables, monkeypatch):
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    event(client, "start")
    event(client, "step", "checklist")
    rule_id = uuid4().hex
    rule = dict(job_id=rule_id, title="После чек-листа", step="checklist", delay=0, body="Открой урок")
    assert client.post(f"{PAGE}/rules", data=rule, follow_redirects=False).status_code == 303
    assert claim(client) is None
    key = uuid4().hex
    for replay_key in (key, key, None):
        event(client, "step", "checklist", key=replay_key)
    job = claim(client)
    assert job["uid"] == UID and claim(client) is None
    finish(client, job, status="sent", message_id=77)
    event(client, "step", "checklist")
    event(client, "step", "preparation-options")
    start = datetime.now(timezone.utc) - timedelta(days=1)
    end = start + timedelta(days=2)
    assert bot_messages.metrics(db, start, end).progressed == 0
    event(client, "step", "invite")
    assert bot_messages.metrics(db, start, end).progressed == 0
    event(client, "button", "lesson")
    event(client, "step", "lesson")
    assert bot_messages.metrics(db, start, end).progressed == 1
    report = client.get(PAGE, params={"tab": "messages", "since": "", "until": ""})
    assert report.status_code == 200 and "После чек-листа" in report.text

    event(client, "step", "checklist", uid=UID + 1)
    assert client.post(f"{PAGE}/rules/disable", data={"job_id": rule_id}, follow_redirects=False).status_code == 303
    event(client, "step", "checklist", uid=UID + 2)
    assert claim(client) is None
    assert db.execute(text("SELECT status FROM bot_message_jobs WHERE uid=:uid"),
                      {"uid": UID + 1}).scalar() == "cancelled"


def test_expired_claim_is_not_resent_and_can_receive_late_result(db, admin_client, analytics_tables, monkeypatch):
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    event(client, "start")
    client.post(f"{PAGE}/messages", data=dict(uid=UID, job_id=uuid4().hex, body="Тест"))
    job = claim(client)
    future = datetime.now(timezone.utc) + timedelta(minutes=6)
    assert bot_messages.claim_job(db, future) is None
    assert db.execute(text("SELECT status FROM bot_message_jobs")).scalar() == "uncertain"
    finish(client, job, status="sent", message_id=33)
    assert db.execute(text("SELECT status FROM bot_message_jobs")).scalar() == "sent"


def test_conversion_uses_best_step_in_active_run(db, admin_client, analytics_tables, monkeypatch):
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    event(client, "start")
    event(client, "step", "lesson")
    event(client, "step", "checklist")
    now = datetime.now(timezone.utc)
    bot_messages.add_job(db, job_id=uuid4().hex, uid=UID, mode="scheduled", body="Тест",
                         material="", actor_id=1, actor_name="Тест", now=now, due=now)
    db.commit()
    finish(client, claim(client), status="sent", message_id=808)
    event(client, "button", "lesson")
    event(client, "step", "lesson")
    period = (now - timedelta(hours=1), now + timedelta(hours=1))
    assert bot_messages.metrics(db, *period).progressed == 0
    event(client, "button", "level:1")
    event(client, "step", "audio")
    assert bot_messages.metrics(db, *period).progressed == 1


def test_retry_after_disabling_rule_keeps_delivery_cancelled(db, admin_client, analytics_tables, monkeypatch):
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    rule = dict(job_id=uuid4().hex, title="Тест", step="checklist", delay=0, body="Тест")
    assert client.post(f"{PAGE}/rules", data=rule, follow_redirects=False).status_code == 303
    event(client, "step", "checklist")
    job = claim(client)
    assert client.post(f"{PAGE}/rules/disable", data={"job_id": rule["job_id"]},
                       follow_redirects=False).status_code == 303
    finish(client, job, status="retry", retry_after=1)
    row = db.execute(text("SELECT status, finished_at FROM bot_message_jobs")).one()
    assert row.status == "cancelled" and row.finished_at is not None
    assert bot_messages.claim_job(db, datetime.now(timezone.utc) + timedelta(seconds=2)) is None
