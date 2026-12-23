import csv
import hmac
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from app.models.section_access import SectionAccessRule


@pytest.fixture
def analytics_tables(db):
    versions = Path(__file__).resolve().parents[1] / "alembic/versions"
    migrations = []
    for name in ("b239f86d57ca_bot_analytics", "4db761e2cf38_bot_link_utm_term",
                 "f1c242c92bd0_bot_subscriber_profiles", "f74c11d3b5a2_bot_messages"):
        spec = importlib.util.spec_from_file_location(name, versions / f"{name}.py")
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        migration.op = Operations(MigrationContext.configure(db.connection()))
        migration.upgrade()
        migrations.append(migration)
    db.commit()
    yield
    for migration in reversed(migrations):
        migration.op = Operations(MigrationContext.configure(db.connection()))
        migration.downgrade()
    db.commit()


def test_link_report_and_event_retry(db, admin_client, monkeypatch, user_factory, session_factory, analytics_tables):
    monkeypatch.setenv("FUNNEL_BOT_USERNAME", "test_funnel_bot")
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    page = "/cabinet/superadmin/stats/telegram"
    form = client.get(page).text
    assert '<summary class="ss-export-btn">Создать ссылку</summary>' in form
    assert 'name="utm_term"' in form and 'placeholder="tiktok"' not in form
    for title in ("TikTok profile", "TikTok video"):
        response = client.post(page, data={
            "title": title, "utm_source": "tiktok", "utm_medium": "social",
            "utm_campaign": "trial" if title == "TikTok profile" else "trial-video",
            "utm_term": "drawing",
        }, follow_redirects=False)
        assert response.status_code == 303
    first, second = db.execute(text("SELECT code FROM bot_links ORDER BY title")).scalars().all()
    for code in (first, first, second):
        response = client.get(f"/go/telegram/{code}", follow_redirects=False)
        assert response.headers["location"].endswith(f"?start={code}")

    def event(kind, value):
        return dict(uid=1234, kind=kind, value=value, event_key=uuid4().hex,
                    at=datetime.now(timezone.utc).isoformat())

    original = event("start", first)
    for payload in (original, original, event("start", second), event("button", "lesson"),
                    event("button", "lesson"), event("material", "invite")):
        response = client.post("/internal/telegram-analytics", json=payload,
                               headers={"Authorization": "Bearer test-key"})
        assert response.status_code == 200
    summary = client.get(page, params={"export": "summary"}).text
    assert f"{first},TikTok profile,click,2" in summary
    assert f"{first},TikTok profile,button/lesson,1" in summary
    assert f"{second},TikTok video,tagged_start,1" in summary
    history = client.get(page, params={"export": "events", "code": first}).text
    assert history.count(",button,lesson,") == 2
    assert db.execute(text("SELECT COUNT(*) FROM bot_events WHERE kind='start'")).scalar() == 2
    ref = hmac.digest(b"test-key", b"funnel-payment:1234", "sha256").hex()
    payment = client.get("/go/telegram-payment", params={"ref": ref}, follow_redirects=False)
    assert payment.headers["location"] == (
        "/testpodgotovki?utm_source=tiktok&utm_medium=social&utm_campaign=trial&utm_term=drawing"
    )
    from urllib.parse import urlsplit, parse_qs
    from app.services.trial_orders import campaign_from
    dest = client.get("/go/telegram-payment", params={"ref": ref, "intake": "jan-4"},
                      follow_redirects=False).headers["location"]
    assert dest.startswith("/join/jan-4?utm_source=tiktok&")
    source = parse_qs(urlsplit(dest).query)["source"][0]
    assert campaign_from(source, "jan-4") == first
    assert campaign_from(source, "jan-5") is None
    assert client.get("/go/telegram-payment", params={"intake": "../other"}).status_code == 404
    assert client.get(page, params={"since": "0001-01-01"}).status_code == 400
    now = datetime.now(timezone.utc)
    late_arrivals = [
        {**event("start", second), "uid": 1235, "at": now.isoformat()},
        {**event("start", first), "uid": 1235, "at": (now - timedelta(minutes=2)).isoformat()},
        {**event("button", "delayed-attribution"), "uid": 1235, "at": now.isoformat()},
    ]
    for payload in late_arrivals:
        assert client.post("/internal/telegram-analytics", json=payload,
                           headers={"Authorization": "Bearer test-key"}).status_code == 200
    summary = client.get(page, params={"export": "summary"}).text
    assert f"{first},TikTok profile,button/delayed-attribution,1" in summary
    ref = hmac.digest(b"test-key", b"funnel-payment:1235", "sha256").hex()
    payment = client.get("/go/telegram-payment", params={"ref": ref}, follow_redirects=False)
    assert "utm_campaign=trial&" in payment.headers["location"]
    assert client.post("/internal/telegram-analytics", json=event("step", "offer")).status_code == 401
    assert client.get(page, params={"uid": 1234}).status_code == 200
    assert client.get(page, params={"code": first, "uid": ""}).status_code == 200
    assert client.get(page, params={"uid": 0}).status_code == 422
    assert client.post(f"{page}/{first}/archive", follow_redirects=False).status_code == 303
    assert client.get(f"/go/telegram/{first}", follow_redirects=False).status_code == 307

    for index, (role, can_view, can_edit) in enumerate((
        ("модератор", True, False),
        ("админ", True, True),
        ("куратор", False, False),
        ("ученик", False, False),
    )):
        user = user_factory(vk_id=840_100 + index, role_name=role)
        client.cookies.set("session_id", session_factory(user).id)
        view = client.get(page)
        assert view.status_code == (200 if can_view else 403), role
        assert client.get(page, params={"export": "events"}).status_code == (200 if can_view else 403), role
        assert client.post(f"{page}/{first}/archive", follow_redirects=False).status_code == (
            303 if can_edit else 403
        ), role
        if can_view:
            assert (f'<form method="post" action="{page}"' in view.text) == can_edit
            assert 'href="/cabinet/staff/statistics"' not in view.text
            entry = "/cabinet/admin-panel" if can_edit else "/cabinet/superadmin/activity"
            assert f'href="{page}"' in client.get(entry).text
            home = client.get("/cabinet/staff/statistics")
            assert home.status_code == 200 and f'href="{page}"' in home.text
        if role == "модератор":
            assert 'aria-label="Статистика по Telegram-боту"' not in view.text
            assert "payment_click" not in client.get(page, params={"export": "events"}).text
            db.add(SectionAccessRule(section_key="statistics:bot_links", user_id=user.id, level="edit"))
            db.commit()
            marketer_view = client.get(page).text
            assert f'<form method="post" action="{page}"' in marketer_view
            assert 'aria-label="Статистика по Telegram-боту"' in marketer_view
            activity = client.get("/cabinet/superadmin/activity").text
            assert f'<a href="{page}" class="ss-export-btn">' not in activity
            assert client.post(page, data={
                "title": "Кампания", "utm_source": "source", "utm_medium": "channel",
                "utm_campaign": "campaign",
            }, follow_redirects=False).status_code == 303
            assert client.post(f"{page}/{first}/archive", follow_redirects=False).status_code == 303


def test_subscribers_filter_export_and_timeline(db, admin_client, monkeypatch, user_factory, session_factory,
                                                analytics_tables):
    monkeypatch.setenv("FUNNEL_ANALYTICS_KEY", "test-key")
    client, _ = admin_client
    page = "/cabinet/superadmin/stats/telegram"
    auth = {"Authorization": "Bearer test-key"}
    now = datetime.now(timezone.utc)
    db.execute(text("""
        INSERT INTO bot_links (code, title, utm_source, utm_medium, utm_campaign, utm_content, utm_term)
        VALUES ('source-code', 'Publication', 'youtube', 'video', 'december', '', '')
    """))
    db.commit()

    def event(uid, kind, value="", *, hours=0, **extra):
        body = dict(uid=uid, kind=kind, event_key=uuid4().hex,
                    at=(now - timedelta(hours=hours)).isoformat(), **extra)
        if kind != "profile":
            body["value"] = value
        assert client.post("/internal/telegram-analytics", headers=auth, json=body).status_code == 200

    event(1234, "start", "source-code", hours=50)
    event(1234, "step", "checklist", hours=49)
    event(1234, "button", "lesson", hours=48)
    event(1234, "step", "checklist", hours=47)
    event(1234, "button", "lesson", hours=46)
    event(1234, "profile", hours=46, profile={"username": "drawing_student", "first_name": "=Formula"})
    event(1234, "profile", hours=47, profile={"username": "outdated"})
    event(5678, "start", hours=40)
    event(5678, "step", "offer", hours=39)
    event(9012, "step", "lesson", hours=1)
    view = client.get(page, params={"tab": "subscribers", "step": "all"})
    assert view.status_code == 200
    assert all(value in view.text for value in ("drawing_student", "Остановился", "Открыл «Хочу к вам»", "В процессе"))
    filters = {"tab": "subscribers", "since": "", "until": "", "uid": "", "source": "youtube",
               "campaign": "december", "step": "checklist", "username": "@drawing_"}
    found = client.get(page, params=filters)
    assert "drawing_student" in found.text and "5678" not in found.text
    exported = client.get(page, params={**filters, "export": "subscribers"})
    rows = list(csv.DictReader(exported.text.lstrip("\ufeff").splitlines()))
    assert len(rows) == 1
    assert rows[0]["Telegram ID"] == "1234" and rows[0]["Имя"] == "'=Formula"
    assert rows[0]["Статус"] == "Остановился"
    card = client.get(page, params={**filters, "subscriber": 1234})
    assert "История шагов (МСК)" in card.text
    assert card.text.count("<td>Чек-лист</td>") == 2
    assert "outdated" not in card.text
    assert client.get(page, params={"tab": "subscribers", "subscriber": 5555}).status_code == 404
    assert "drawing_student" not in client.get(page, params={**filters, "since": "2099-01-01"}).text
    wider_window = client.get(page, params={**filters, "inactive_hours": 72, "export": "subscribers"})
    assert "В процессе" in wider_window.text

    db.execute(text("INSERT INTO bot_events (uid, kind, value, at) VALUES (:uid, 'start', '', :at)"),
               [{"uid": i, "at": now} for i in range(10_000, 10_026)])
    db.commit()
    page_two = client.get(page, params={"tab": "subscribers", "code": "unknown", "page_number": 2})
    assert "Страница 2 из 2" in page_two.text
    all_unknown = client.get(page, params={"tab": "subscribers", "code": "unknown", "export": "subscribers"})
    assert len(list(csv.DictReader(all_unknown.text.lstrip("\ufeff").splitlines()))) == 28

    student = user_factory(vk_id=840_190, role_name="ученик")
    client.cookies.set("session_id", session_factory(student).id)
    for params in (filters, {**filters, "subscriber": 1234}, {**filters, "export": "subscribers"}):
        assert client.get(page, params=params).status_code == 403


def test_january_steps_and_previous_offer(db, admin_client, analytics_tables):
    client, _ = admin_client
    page = "/cabinet/superadmin/stats/telegram"
    now = datetime.now(timezone.utc)
    def add(uid, value, minutes, kind="step"):
        db.execute(text("INSERT INTO bot_events (uid, kind, value, at) VALUES (:u,:k,:v,:t)"),
                   dict(u=uid, k=kind, v=value, t=now-timedelta(minutes=minutes)))
    add(51, "offer", 10)
    add(52, "offer", 9)
    add(52, "", 8, "start")
    add(52, "webinar", 7)
    add(52, "graphics:1", 6, "button")
    add(52, "graphics", 5)
    add(52, "program", 4)
    add(52, "jan_offer", 3)
    add(52, "jan_offer|album", 2, "outbound")
    add(52, "reviews", 1)
    db.commit()
    params = dict(tab="subscribers", subscriber=52, step="reviews")
    card = client.get(page, params=params)
    for label in ("Вебинар о графике", "Самооценка графики", "Программа пробной недели",
                  "Хочу к вам", "Отзывы учеников"):
        assert f"<td>{label}</td>" in card.text
    assert "jan_offer" not in card.text
    assert "Открыл «Хочу к вам»" in client.get(page, params={**params, "export":"subscribers"}).text
    assert "Есть над чем работать" in client.get(page).text
    assert "step/offer,2" in client.get(page, params={"export":"summary"}).text
    assert "jan_offer" in client.get(page, params={"export":"events"}).text
