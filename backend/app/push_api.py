"""Phone notification routes (pipeline/push.py does the sending). All need a login, like every /api route."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import webpush
from app.activity import record
from app.auth import current_user
from app.db import get_session
from app.models import PushNote, PushSubscription, User
from app.pipeline.push import send_to_user
from app.prefs import get_prefs

router = APIRouter()

# The server POSTs to a subscription's endpoint, so only the browsers' own push services are accepted (anything
# else would let a user make the server call any address).
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "push.services.mozilla.com",
              "web.push.apple.com", "notify.windows.com", "push.apple.com")


def push_host_ok(endpoint: str) -> bool:
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


class SubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=1000)
    keys: dict[str, str] = Field(default_factory=dict)
    device: str = Field(default="", max_length=120)


class EndpointIn(BaseModel):
    endpoint: str = Field(max_length=1000)


class PushSettingsIn(BaseModel):
    push_alerts: bool | None = None
    quiet_nights: bool | None = None


def _status(session: Session, user: User) -> dict:
    prefs = get_prefs(session, user.id)
    subs = session.scalars(select(PushSubscription).where(PushSubscription.user_id == user.id)
                           .order_by(PushSubscription.created_at)).all()
    return {"push_alerts": bool(prefs.push_alerts), "quiet_nights": bool(prefs.push_quiet_nights),
            "devices": [{"id": s.id, "device": s.device or "A browser", "created_at": s.created_at,
                         "last_ok_at": s.last_ok_at, "endpoint_host": urlsplit(s.endpoint).hostname,
                         # lets the page tell whether *this* browser is one of them (never the address itself)
                         "endpoint_key": hashlib.sha256(s.endpoint.encode()).hexdigest()[:16]} for s in subs]}


@router.get("/api/push/key")
def push_key():
    return {"public_key": webpush.keys()["public"]}


@router.get("/api/push/status")
def push_status(session: Session = Depends(get_session), user: User = Depends(current_user)):
    return _status(session, user)


@router.post("/api/push/subscribe")
def push_subscribe(body: SubscriptionIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    if not push_host_ok(body.endpoint):
        raise HTTPException(400, "That isn't a browser push address.")
    sub = session.scalar(select(PushSubscription).where(PushSubscription.endpoint == body.endpoint))
    if sub is None:
        sub = PushSubscription(endpoint=body.endpoint, user_id=user.id)
        session.add(sub)
    sub.user_id = user.id  # a shared phone that logs in as someone else notifies them, not the first account
    sub.p256dh, sub.auth = body.keys.get("p256dh", "")[:200], body.keys.get("auth", "")[:100]
    sub.device = body.device.strip()[:120]
    prefs = get_prefs(session, user.id)
    if not prefs.push_alerts or prefs.push_watermark is None:
        prefs.push_watermark = datetime.now(timezone.utc)  # from now on: no backlog
    prefs.push_alerts = True
    session.commit()
    record("push_subscribed", user.id, sub.device or "a browser")
    return _status(session, user)


@router.post("/api/push/unsubscribe")
def push_unsubscribe(body: EndpointIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    sub = session.scalar(select(PushSubscription).where(PushSubscription.endpoint == body.endpoint,
                                                        PushSubscription.user_id == user.id))
    if sub is not None:
        session.delete(sub)
        session.commit()
        record("push_unsubscribed", user.id, sub.device or "a browser")
    return _status(session, user)


@router.delete("/api/push/devices/{device_id}")
def push_forget_device(device_id: int, session: Session = Depends(get_session), user: User = Depends(current_user)):
    sub = session.get(PushSubscription, device_id)
    if sub is None or sub.user_id != user.id:
        raise HTTPException(404, "No such device.")
    session.delete(sub)
    session.commit()
    return _status(session, user)


@router.put("/api/push/settings")
def push_settings(body: PushSettingsIn, session: Session = Depends(get_session), user: User = Depends(current_user)):
    prefs = get_prefs(session, user.id)
    if body.push_alerts is not None:
        if body.push_alerts and not prefs.push_alerts:
            prefs.push_watermark = datetime.now(timezone.utc)  # switched back on: no backlog
        prefs.push_alerts = body.push_alerts
    if body.quiet_nights is not None:
        prefs.push_quiet_nights = body.quiet_nights
    session.commit()
    return _status(session, user)


@router.post("/api/push/test")
def push_test(session: Session = Depends(get_session), user: User = Depends(current_user)):
    now = datetime.now(timezone.utc)
    accepted = send_to_user(session, user.id, "FreshJobs notifications work",
                            "New jobs for your roles will show up here within minutes.", "/", now)
    session.commit()
    if not accepted:
        raise HTTPException(502, "No device accepted the test. Turn notifications on again on your phone.")
    return {"sent": accepted}


@router.get("/api/push/latest")
def push_latest(session: Session = Depends(get_session), user: User = Depends(current_user)):
    """What the phone shows when it's woken: the newest note of the last day."""
    note = session.scalar(select(PushNote).where(PushNote.user_id == user.id,
                                                 PushNote.created_at >= datetime.now(timezone.utc) - timedelta(days=1))
                          .order_by(PushNote.id.desc()).limit(1))
    if note is None:
        return {"title": "New jobs on FreshJobs", "body": "Open FreshJobs to see them.", "url": "/", "tag": "freshjobs"}
    return {"title": note.title, "body": note.body, "url": note.url, "tag": f"note-{note.id}",
            "posts_url": note.posts_url}
