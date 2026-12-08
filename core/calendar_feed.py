"""Calendar subscription feed (migration 017): GET /schedule/feed/{token}.ics.

Calendar clients (Google / Apple calendar, the owner's desktop widget) subscribe to a plain URL and cannot send
an Authorization header, so the feed is authorised by a secret in the path:
- POST /schedule/feed (admin) issues a random token (32 bytes, url-safe), stores ONLY its SHA-256 and revokes the
  user's previous token; the token is shown once. DELETE /schedule/feed revokes it.
- The feed answers only for a live token of a user who is still active and still admin (roles are read from the
  database on every request). Anything else — malformed, unknown, revoked, foreign — gets one and the same 404.
- Requests per client IP are limited. The token never reaches our logs: the uvicorn access log line is redacted
  (redact_feed_path). The hosting proxy may still log URLs — the link is revocable for that reason.

The feed: lessons and events from FEED_PAST_DAYS ago to FEED_FUTURE_DAYS ahead, without cancelled ones (the same
selection as GET /schedule/upcoming). Teacher notes are never exported. RFC 5545: CRLF, escaped text, lines
folded at 75 octets, times in UTC; the event colour as X-COLOR (#rrggbb)."""
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.access import is_admin
from core.rate_limit import SlidingWindowLimiter
from models.calendar_feed import CalendarFeedToken

TOKEN_BYTES = 32
# secrets.token_urlsafe(32) gives 43 characters; anything else is refused before touching the database.
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,64}$")
FEED_PAST_DAYS = 7
FEED_FUTURE_DAYS = 60
MAX_EVENTS = 2000
CALENDAR_NAME = "ITdeti — расписание"
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# last_used_at is written at most this often (calendar clients poll every few minutes).
LAST_USED_EVERY = timedelta(hours=1)

feed_limiter = SlidingWindowLimiter(max_calls=30, period_seconds=60)
issue_limiter = SlidingWindowLimiter(max_calls=10, period_seconds=60)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


# ---------------------------------------------------------------- tokens
async def issue(db: AsyncSession, user_id) -> Tuple[CalendarFeedToken, str]:
    """Revoke the user's live tokens and add a new row; returns (row, token). The caller commits."""
    now = datetime.now(timezone.utc)
    await db.execute(
        update(CalendarFeedToken)
        .where(CalendarFeedToken.user_id == user_id, CalendarFeedToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    token = new_token()
    row = CalendarFeedToken(user_id=user_id, token_hash=token_hash(token), created_at=now)
    db.add(row)
    return row, token


async def revoke(db: AsyncSession, user_id) -> int:
    """Revoke the user's live tokens; returns how many. The caller commits."""
    result = await db.execute(
        update(CalendarFeedToken)
        .where(CalendarFeedToken.user_id == user_id, CalendarFeedToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
    return result.rowcount or 0


async def live_token(db: AsyncSession, user_id) -> Optional[CalendarFeedToken]:
    return await db.scalar(
        select(CalendarFeedToken)
        .where(CalendarFeedToken.user_id == user_id, CalendarFeedToken.revoked_at.is_(None))
        .order_by(CalendarFeedToken.created_at.desc())
        .limit(1)
    )


async def owner_of(db: AsyncSession, token: str):
    """The user a feed token belongs to, if the token is well-formed, live, and its user active and admin."""
    from models.user import User

    if not TOKEN_RE.match(token or ""):
        return None
    row = await db.scalar(
        select(CalendarFeedToken).where(
            CalendarFeedToken.token_hash == token_hash(token), CalendarFeedToken.revoked_at.is_(None)
        )
    )
    if row is None:
        return None
    user = await db.get(User, row.user_id)
    if user is None or not user.is_active or not is_admin(user):
        return None
    now = datetime.now(timezone.utc)
    if row.last_used_at is None or now - row.last_used_at >= LAST_USED_EVERY:
        row.last_used_at = now
        await db.commit()
    return user


# ---------------------------------------------------------------- feed items
@dataclass(frozen=True)
class FeedItem:
    uid: str
    title: str
    start: datetime
    end: datetime
    kind: str  # "lesson", "masterclass", "event"
    color: Optional[str] = None
    location: Optional[str] = None


async def collect(db: AsyncSession, now: Optional[datetime] = None) -> List[FeedItem]:
    """Lessons and events of the feed window, cancelled ones excluded, sorted by start."""
    from models.lesson import Lesson
    from models.schedule import Event

    now = now or datetime.now(timezone.utc)
    since, until = now - timedelta(days=FEED_PAST_DAYS), now + timedelta(days=FEED_FUTURE_DAYS)
    window = (Event.end_time > since, Event.start_time < until, Event.is_cancelled.is_(False))
    items: List[FeedItem] = []
    lessons = await db.execute(
        select(Lesson, Event)
        .join(Event, Event.id == Lesson.event_id)
        .where(*window, Lesson.status != "cancelled")
        .order_by(Event.start_time)
        .limit(MAX_EVENTS)
    )
    for lesson, event in lessons.all():
        items.append(FeedItem(
            uid=f"lesson-{lesson.id}@itdeti",
            title=event.title,
            start=event.start_time,
            end=event.end_time,
            kind="masterclass" if lesson.lesson_kind == "masterclass" else "lesson",
            color=event.color,
            location=event.location,
        ))
    events = await db.execute(
        select(Event)
        .where(*window, ~Event.id.in_(select(Lesson.event_id).where(Lesson.event_id.is_not(None))))
        .order_by(Event.start_time)
        .limit(MAX_EVENTS)
    )
    for event in events.scalars().all():
        items.append(FeedItem(
            uid=f"event-{event.id}@itdeti",
            title=event.title,
            start=event.start_time,
            end=event.end_time,
            kind="masterclass" if event.event_type == "masterclass" else "event",
            color=event.color,
            location=event.location,
        ))
    items.sort(key=lambda i: i.start)
    return items[:MAX_EVENTS]


# ---------------------------------------------------------------- ICS (RFC 5545)
KIND_LABEL = {"lesson": "Урок", "masterclass": "Мастер-класс", "event": "Событие"}


def escape_text(value: str) -> str:
    value = (value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return value.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def fold(line: str) -> str:
    """Fold a content line at 75 octets (continuation lines start with a space), never inside a UTF-8 character."""
    out, current, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        limit = 75 if not out else 74  # a continuation line spends one octet on the leading space
        if size + n > limit:
            out.append(current)
            current, size = "", 0
        current += ch
        size += n
    out.append(current)
    return "\r\n ".join(out)


def utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def render(items: Iterable[FeedItem], now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ITdeti//CRM calendar feed//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:" + escape_text(CALENDAR_NAME),
        "X-WR-TIMEZONE:Asia/Almaty",
        "REFRESH-INTERVAL;VALUE=DURATION:PT15M",
        "X-PUBLISHED-TTL:PT15M",
    ]
    stamp = utc(now)
    for item in items:
        lines += [
            "BEGIN:VEVENT",
            "UID:" + item.uid,
            "DTSTAMP:" + stamp,
            "DTSTART:" + utc(item.start),
            "DTEND:" + utc(item.end),
            "SUMMARY:" + escape_text(item.title),
            "CATEGORIES:" + escape_text(KIND_LABEL.get(item.kind, "Событие")),
        ]
        if item.location:
            lines.append("LOCATION:" + escape_text(item.location))
        if item.color and COLOR_RE.match(item.color):
            lines.append("X-COLOR:" + item.color.lower())
        lines += ["STATUS:CONFIRMED", "TRANSP:OPAQUE", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)


# ---------------------------------------------------------------- logs
FEED_PATH_RE = re.compile(r"/schedule/feed/[^/?\s\"]+")


def redact(text: str) -> str:
    return FEED_PATH_RE.sub("/schedule/feed/<redacted>", text)


class RedactFeedTokenFilter(logging.Filter):
    """Removes feed tokens from log records (uvicorn access log: args = (client, method, path, version, status))."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(isinstance(a, str) and "/schedule/feed/" in a for a in record.args):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str) and "/schedule/feed/" in record.msg:
            record.msg = redact(record.msg)
        return True


def install_log_redaction() -> None:
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn", "fastapi"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactFeedTokenFilter) for f in logger.filters):
            logger.addFilter(RedactFeedTokenFilter())
