"""Calendar subscription feed (migration 017, core/calendar_feed.py).

GET    /schedule/feed/{token}.ics   public: the ICS feed, authorised by the secret token in the path
GET    /schedule/feed               admin: is a link issued, when, when last used (never the token)
POST   /schedule/feed               admin: issue a new link (the previous one stops working), shown once
DELETE /schedule/feed               admin: revoke the link"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from core import audit, calendar_feed
from core.access import require_admin
from core.client_ip import client_ip
from core.config import settings
from core.database import get_db
from models.user import User

router = APIRouter(tags=["schedule"])

FEED_PATH = "/schedule/feed/{token}.ics"


class FeedStatus(BaseModel):
    active: bool
    created_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None


class FeedIssued(BaseModel):
    token: str
    path: str
    url: str
    created_at: datetime


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _too_many(wait: int) -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests", headers={"Retry-After": str(wait)})


def _feed_url(request: Request, path: str) -> str:
    base = str(request.base_url).rstrip("/")
    # Behind the hosting proxy the app sees plain http; the public address is https.
    if settings.BEHIND_PROXY and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base + path


@router.get(FEED_PATH, include_in_schema=False)
async def calendar_feed_ics(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """ICS feed for calendar clients. Every refusal is the same 404 (malformed / unknown / revoked token,
    user inactive or no longer admin); requests are limited per client IP."""
    wait = calendar_feed.feed_limiter.hit(client_ip(request))
    if wait is not None:
        raise _too_many(wait)
    user = await calendar_feed.owner_of(db, token)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    body = calendar_feed.render(await calendar_feed.collect(db))
    return Response(
        content=body.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'inline; filename="itdeti.ics"',
            "Cache-Control": "private, max-age=300",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.get("/schedule/feed", response_model=FeedStatus)
async def calendar_feed_status(
    response: Response, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_admin)
):
    _no_store(response)
    row = await calendar_feed.live_token(db, current_user.id)
    if row is None:
        return FeedStatus(active=False)
    return FeedStatus(active=True, created_at=row.created_at, last_used_at=row.last_used_at)


@router.post("/schedule/feed", response_model=FeedIssued, status_code=201)
async def calendar_feed_issue(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """A new secret subscription link; the previous one of this admin stops working at once. Shown only here."""
    _no_store(response)
    wait = calendar_feed.issue_limiter.hit(str(current_user.id))
    if wait is not None:
        raise _too_many(wait)
    row, token = await calendar_feed.issue(db, current_user.id)
    await db.commit()
    await audit.record(audit.CALENDAR_FEED_ISSUED, actor=current_user, target_type="user", target_id=current_user.id,
                       ip=client_ip(request))
    path = FEED_PATH.replace("{token}", token)
    return FeedIssued(token=token, path=path, url=_feed_url(request, path), created_at=row.created_at)


@router.delete("/schedule/feed", status_code=204)
async def calendar_feed_revoke(
    request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(require_admin)
):
    revoked = await calendar_feed.revoke(db, current_user.id)
    await db.commit()
    if revoked:
        await audit.record(audit.CALENDAR_FEED_REVOKED, actor=current_user, target_type="user",
                           target_id=current_user.id, ip=client_ip(request))
    return Response(status_code=204)
