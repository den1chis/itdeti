"""Calendar subscription feed (migration 017): GET /schedule/feed/{token}.ics and admin link management.

The ICS format part is pure (no database). The rest is an integration test against the DEV database (.env), like the
night tests: every run creates its own uniquely named rows and deletes them at the end."""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from core import calendar_feed as cf
from core.config import settings
from scripts.devguard import is_dev_database

ROOT = Path(__file__).resolve().parent.parent


# ================================================================ ICS format (pure)
def _item(**kw):
    base = dict(uid="event-1@itdeti", title="Урок", start=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc),
                end=datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc), kind="event")
    base.update(kw)
    return cf.FeedItem(**base)


def test_escape_and_utc():
    assert cf.escape_text("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    almaty = timezone(timedelta(hours=5))
    assert cf.utc(datetime(2026, 12, 8, 15, 30, tzinfo=almaty)) == "20261208T103000Z"


def test_fold_keeps_octet_limit_and_utf8():
    line = "SUMMARY:" + "Ж" * 100
    folded = cf.fold(line)
    parts = folded.split("\r\n")
    assert len(parts) > 1
    assert all(len(p.encode("utf-8")) <= 75 for p in parts)
    assert all(p.startswith(" ") for p in parts[1:])
    assert "".join(p[1:] if i else p for i, p in enumerate(parts)) == line
    assert cf.fold("SHORT:1") == "SHORT:1"


def test_render_calendar():
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    text = cf.render([_item(title="Иванов Иван — Урок, группа; A", color="#1E90FF", location="Каб. 2"),
                      _item(uid="event-2@itdeti", color="red; X-EVIL:1", kind="masterclass")], now=now)
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")
    assert "\n" not in text.replace("\r\n", "")
    lines = text.split("\r\n")
    assert all(len(l.encode("utf-8")) <= 75 for l in lines)
    unfolded = text.replace("\r\n ", "")
    assert "SUMMARY:Иванов Иван — Урок\\, группа\\; A" in unfolded
    assert "DTSTART:20261208T100000Z" in unfolded and "DTEND:20261208T110000Z" in unfolded
    assert "DTSTAMP:20261208T090000Z" in unfolded
    assert "X-COLOR:#1e90ff" in unfolded
    assert "X-EVIL" not in unfolded  # a colour that is not #rrggbb is dropped, not injected
    assert "LOCATION:Каб. 2" in unfolded
    assert "CATEGORIES:Мастер-класс" in unfolded
    assert unfolded.count("BEGIN:VEVENT") == 2 and unfolded.count("END:VEVENT") == 2


def test_log_redaction():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/schedule/feed/AbC_def-123.ics", "1.1", 200), None)
    cf.RedactFeedTokenFilter().filter(record)
    message = record.getMessage()
    assert "AbC_def-123" not in message and "/schedule/feed/<redacted>" in message


def test_token_shape():
    token = cf.new_token()
    assert cf.TOKEN_RE.match(token) and len(cf.token_hash(token)) == 64
    assert not cf.TOKEN_RE.match("short") and not cf.TOKEN_RE.match("x" * 43 + "/")


def test_migration_017_is_additive_with_rls():
    from scripts import apply_migration, prod_ops

    sql = (ROOT / "supabase" / "migrations" / "017_calendar_feed.sql").read_text(encoding="utf-8")
    assert prod_ops.migration_problems(sql) == []
    assert apply_migration.static_problems(sql) == []
    assert sql.count("ENABLE ROW LEVEL SECURITY") == 1


def test_routes_access_doc_lists_feed_routes():
    doc = (ROOT / "docs" / "ROUTES_ACCESS.md").read_text(encoding="utf-8")
    assert "`/schedule/feed/{token}.ics`" in doc and "`/schedule/feed`" in doc


# ================================================================ integration (dev database)
dev = pytest.mark.skipif(not is_dev_database(settings.DATABASE_URL), reason="integration tests run only against the dev database")
RUN = uuid.uuid4().hex[:6]


@pytest.fixture(scope="module")
def client():
    import main
    from fastapi.testclient import TestClient

    with TestClient(main.app) as c:
        yield c


def run(client, fn, *args):
    return client.portal.call(fn, *args)


async def _create_world():
    from core.database import AsyncSessionLocal
    from core.security import hash_password
    from models.lesson import Lesson
    from models.schedule import Event
    from models.student import Student
    from models.user import User

    now = datetime.now(timezone.utc).replace(microsecond=0)
    w = {}
    async with AsyncSessionLocal() as db:
        pw = hash_password("pwcf-" + RUN)
        w["admin"] = User(email=f"tcf-admin-{RUN}@example.com", full_name=f"tcf admin {RUN}", role="admin", roles=["admin"],
                          is_active=True, password_hash=pw)
        w["admin2"] = User(email=f"tcf-admin2-{RUN}@example.com", full_name=f"tcf admin2 {RUN}", role="admin", roles=["admin"],
                           is_active=True, password_hash=pw)
        w["T"] = User(email=f"tcf-t-{RUN}@example.com", full_name=f"tcf T {RUN}", role="teacher", roles=["teacher"],
                      is_active=True, password_hash=pw)
        w["S"] = Student(full_name=f"ТCF {RUN}", lesson_price=Decimal("1000"), balance=Decimal("0"), is_active=True)
        db.add_all([w["admin"], w["admin2"], w["T"], w["S"]])
        await db.flush()

        def event(title, days, cancelled=False, color="#22aa66"):
            e = Event(title=f"{title} {RUN}", event_type="personal", start_time=now + timedelta(days=days),
                      end_time=now + timedelta(days=days, hours=1), color=color, is_cancelled=cancelled,
                      notes=f"секретная заметка {RUN}")
            db.add(e)
            return e

        w["ev_live"] = event("cf-live", 1)
        w["ev_cancelled"] = event("cf-cancelled", 2, cancelled=True)
        w["ev_old"] = event("cf-old", -30)
        w["ev_far"] = event("cf-far", 90)
        w["ev_lesson"] = event("cf-lesson", 3, color="#aa2266")
        w["ev_lesson_cancelled"] = event("cf-lesson-cancelled", 4)
        await db.flush()
        db.add(Lesson(student_id=w["S"].id, event_id=w["ev_lesson"].id, status="scheduled"))
        db.add(Lesson(student_id=w["S"].id, event_id=w["ev_lesson_cancelled"].id, status="cancelled"))
        await db.commit()
    return w


async def _cleanup(w):
    from sqlalchemy import delete, or_

    from core.database import AsyncSessionLocal
    from models.calendar_feed import CalendarFeedToken
    from models.lesson import Lesson
    from models.schedule import Event
    from models.security import AuditLog
    from models.student import Student
    from models.user import User

    users = [w[k].id for k in ("admin", "admin2", "T")]
    events = [w[k].id for k in w if k.startswith("ev_")]
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Lesson).where(Lesson.student_id == w["S"].id))
        await db.execute(delete(Event).where(Event.id.in_(events)))
        await db.execute(delete(Student).where(Student.id == w["S"].id))
        await db.execute(delete(CalendarFeedToken).where(CalendarFeedToken.user_id.in_(users)))
        await db.execute(delete(AuditLog).where(or_(AuditLog.actor_user_id.in_(users))))
        await db.execute(delete(User).where(User.id.in_(users)))
        await db.commit()


@pytest.fixture(scope="module")
def world(client):
    w = run(client, _create_world)
    yield w
    run(client, _cleanup, w)


def tok(w, key):
    from core.security import create_access_token

    role = "teacher" if key == "T" else "admin"
    return {"Authorization": f"Bearer {create_access_token(str(w[key].id), role)}"}


@pytest.fixture(autouse=True)
def _no_limits():
    cf.feed_limiter.reset()
    cf.issue_limiter.reset()


@dev
def test_management_is_admin_only(client, world):
    for method in ("GET", "POST", "DELETE"):
        assert client.request(method, "/schedule/feed").status_code in (401, 403)
        assert client.request(method, "/schedule/feed", headers=tok(world, "T")).status_code == 403
    assert client.get("/schedule/feed", headers=tok(world, "admin")).json() == {"active": False, "created_at": None,
                                                                                "last_used_at": None}


@dev
def test_feed_content_and_selection(client, world):
    r = client.post("/schedule/feed", headers=tok(world, "admin"))
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["path"] == f"/schedule/feed/{body['token']}.ics" and body["url"].endswith(body["path"])
    feed = client.get(body["path"])
    assert feed.status_code == 200
    assert feed.headers["content-type"].startswith("text/calendar")
    text = feed.content.decode("utf-8")
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    unfolded = text.replace("\r\n ", "")
    assert f"cf-live {RUN}" in unfolded and f"cf-lesson {RUN}" in unfolded
    assert f"cf-cancelled {RUN}" not in unfolded and f"cf-lesson-cancelled {RUN}" not in unfolded
    assert f"cf-old {RUN}" not in unfolded and f"cf-far {RUN}" not in unfolded
    assert f"UID:lesson-" in unfolded and f"event-{world['ev_live'].id}@itdeti" in unfolded
    assert "X-COLOR:#aa2266" in unfolded and "X-COLOR:#22aa66" in unfolded
    assert "секретная заметка" not in unfolded  # notes are never exported
    status = client.get("/schedule/feed", headers=tok(world, "admin")).json()
    assert status["active"] is True and status["last_used_at"] is not None
    # the token is never returned again and is not stored
    assert body["token"] not in str(status)


@dev
def test_bad_tokens_get_the_same_404(client, world):
    r = client.post("/schedule/feed", headers=tok(world, "admin2"))
    good = r.json()["token"]
    for token in ("short", "x" * 43, good[:-1] + ("A" if good[-1] != "A" else "B")):
        resp = client.get(f"/schedule/feed/{token}.ics")
        assert resp.status_code == 404 and resp.json() == {"detail": "Not found"}
    assert client.get(f"/schedule/feed/{good}.ics").status_code == 200


@dev
def test_reissue_and_revoke_invalidate(client, world):
    first = client.post("/schedule/feed", headers=tok(world, "admin")).json()["token"]
    second = client.post("/schedule/feed", headers=tok(world, "admin")).json()["token"]
    assert first != second
    assert client.get(f"/schedule/feed/{first}.ics").status_code == 404
    assert client.get(f"/schedule/feed/{second}.ics").status_code == 200
    assert client.delete("/schedule/feed", headers=tok(world, "admin")).status_code == 204
    assert client.get(f"/schedule/feed/{second}.ics").status_code == 404
    assert client.get("/schedule/feed", headers=tok(world, "admin")).json()["active"] is False


async def _set_user(user_id, values):
    from sqlalchemy import update

    from core.database import AsyncSessionLocal
    from models.user import User

    async with AsyncSessionLocal() as db:
        await db.execute(update(User).where(User.id == user_id).values(**values))
        await db.commit()


@dev
def test_feed_stops_for_inactive_or_demoted_admin(client, world):
    token = client.post("/schedule/feed", headers=tok(world, "admin2")).json()["token"]
    url = f"/schedule/feed/{token}.ics"
    assert client.get(url).status_code == 200
    run(client, _set_user, world["admin2"].id, {"roles": ["teacher"], "role": "teacher"})
    assert client.get(url).status_code == 404
    run(client, _set_user, world["admin2"].id, {"roles": ["admin"], "role": "admin", "is_active": False})
    assert client.get(url).status_code == 404
    run(client, _set_user, world["admin2"].id, {"is_active": True})
    assert client.get(url).status_code == 200


@dev
def test_feed_is_rate_limited(client, world, monkeypatch):
    # A long window: on a slow link to the dev database the 30 lookups may take longer than the real minute.
    monkeypatch.setattr(cf.feed_limiter, "period", 3600)
    for _ in range(cf.feed_limiter.max_calls):
        client.get("/schedule/feed/" + "y" * 43 + ".ics")
    r = client.get("/schedule/feed/" + "y" * 43 + ".ics")
    assert r.status_code == 429 and "retry-after" in r.headers


async def _token_rows(user_id):
    from sqlalchemy import select

    from core.database import AsyncSessionLocal
    from models.calendar_feed import CalendarFeedToken

    async with AsyncSessionLocal() as db:
        return [r.token_hash for r in (await db.execute(select(CalendarFeedToken).where(CalendarFeedToken.user_id == user_id))).scalars()]


@dev
def test_only_hash_is_stored_and_audited(client, world):
    from sqlalchemy import select

    token = client.post("/schedule/feed", headers=tok(world, "admin")).json()["token"]
    hashes = run(client, _token_rows, world["admin"].id)
    assert cf.token_hash(token) in hashes and token not in hashes

    async def actions():
        from core.database import AsyncSessionLocal
        from models.security import AuditLog

        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(AuditLog).where(AuditLog.actor_user_id == world["admin"].id))).scalars().all()
            return [(r.action, r.details) for r in rows]

    found = run(client, actions)
    assert any(a == "calendar_feed_issued" for a, _ in found)
    assert all(token not in str(d) for _, d in found)
