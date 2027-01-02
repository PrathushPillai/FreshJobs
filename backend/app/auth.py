"""Accounts: sign-up, login, sessions, email confirmation and password reset.

- Passwords are hashed with scrypt (Python's hashlib, no extra library); only the hash is stored.
- A login sets an HTTP-only cookie holding a random token; the database keeps only its SHA-256, so a leaked
  database can't be used to log in. The same goes for the one-time links in emails (AuthToken).
- Every /api route needs a login (`require_login`, installed app-wide in main.py) except PUBLIC_PATHS.
  Routes that change what the whole portal collects (sources, "Check now") need the admin (`admin_user`).
- The admin is the account whose email is settings.admin_email, or with that unset, the first account. It
  takes over the data from before accounts existed: roles, resume, tracker and match scores
  (`claim_legacy_data`).
- Repeated failed logins for one email or from one address are refused for a while (`_too_many_failures`).
"""

import hashlib
import hmac
import logging
import re
import secrets
import socket
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from app.activity import record
from app.config import settings
from app.db import get_session
from app import totp
from app.models import AuthSession, AuthToken, User, UserPrefs

log = logging.getLogger(__name__)
router = APIRouter()

COOKIE = "fj_session"
PUBLIC_PATHS = {"/api/auth/signup", "/api/auth/login", "/api/auth/logout", "/api/auth/me", "/api/auth/verify",
                "/api/auth/forgot", "/api/auth/reset", "/api/alerts/unsubscribe", "/api/status",
                "/api/support"}  # support: also from the login screen (rate limited)
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
MIN_PASSWORD = 8
VERIFY_HOURS, RESET_HOURS = 48, 1
FAIL_LIMIT, FAIL_WINDOW = 5, 15 * 60  # 5 failed logins in 15 minutes, per email and per client address
_failures: dict[str, list[float]] = defaultdict(list)


# --------------------------------------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2**14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


def _check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise HTTPException(400, f"Use at least {MIN_PASSWORD} characters for the password.")
    if len(password) > 200:
        raise HTTPException(400, "That password is too long.")


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --------------------------------------------------------------------------------------------- sessions

def _start_session(db: Session, user: User, response: Response) -> None:
    token = secrets.token_urlsafe(32)
    db.add(AuthSession(token_hash=_sha(token), user_id=user.id,
                       expires_at=datetime.now(timezone.utc) + timedelta(days=settings.session_days)))
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    response.set_cookie(COOKIE, token, max_age=settings.session_days * 86400, httponly=True, samesite="lax",
                        secure=settings.secure_cookies, path="/")


def _session_row(request: Request, db: Session) -> AuthSession | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    row = db.get(AuthSession, _sha(token))
    if row is None or row.expires_at < datetime.now(timezone.utc):
        return None
    return row


RENEW_AFTER = timedelta(days=1)


def _renew(request: Request, response: Response, db: Session) -> None:
    """Keep a login alive while it's used: once a day, the page load's /api/auth/me pushes its end
    `session_days` past now, so people are logged out only after `session_days` without a visit
    (a fixed 30 days logged the admin out mid-use on 2026-12-11). A view-as session keeps its hour."""
    row = _session_row(request, db)
    if row is None or row.view_as_user_id is not None:
        return
    full = datetime.now(timezone.utc) + timedelta(days=settings.session_days)
    if full - row.expires_at < RENEW_AFTER:
        return
    row.expires_at = full
    db.commit()
    response.set_cookie(COOKIE, request.cookies[COOKIE], max_age=settings.session_days * 86400, httponly=True,
                        samesite="lax", secure=settings.secure_cookies, path="/")


def user_from_request(request: Request, db: Session) -> User | None:
    """The user the portal shows: the logged-in user, or while the admin views as someone, that someone."""
    row = _session_row(request, db)
    if row is None:
        return None
    if row.view_as_user_id is not None:
        admin = db.get(User, row.user_id)
        viewed = db.get(User, row.view_as_user_id)
        if admin is None or not admin.is_admin or viewed is None:
            return None
        request.state.viewing_as = viewed
        request.state.real_user = admin
        return viewed
    return db.get(User, row.user_id)


def viewing_as(request: Request) -> bool:
    return getattr(request.state, "viewing_as", None) is not None


def current_user(request: Request, db: Session = Depends(get_session)) -> User:
    """The logged-in user, or 401. FastAPI caches it per request, so routes can ask for it again for free."""
    if hasattr(request.state, "user"):
        return request.state.user
    user = user_from_request(request, db)
    if user is None or (user.disabled and not viewing_as(request)):  # the admin may view a switched-off account
        raise HTTPException(401, "Please log in.")
    request.state.user = user
    return user


VIEW_AS_ALLOWED = {"/api/admin/view-as/stop", "/api/auth/logout"}
# What an account that hasn't confirmed its email may still do: ask for the link again, fix the address, leave.
UNCONFIRMED_ALLOWED = {"/api/auth/resend-verification", "/api/auth/change-email", "/api/auth/logout",
                       "/api/auth/account"}
EMAIL_NOT_CONFIRMED = "email_not_confirmed"


def require_login(request: Request, db: Session = Depends(get_session)) -> None:
    """App-wide: every /api route needs a login, except the public ones. While the admin views the portal as a
    user it's read-only: only GET requests (and ending the view) go through, and nothing that spends credits."""
    if request.url.path in PUBLIC_PATHS or not request.url.path.startswith("/api/"):
        return
    if request.url.path.startswith("/api/ext/"):
        return  # the browser extension: its own key (apply_api.ext_user), never the cookie
    user = current_user(request, db)
    if not viewing_as(request) and request.url.path not in UNCONFIRMED_ALLOWED and confirm_required(user):
        raise HTTPException(403, EMAIL_NOT_CONFIRMED)
    if viewing_as(request):
        if request.url.path in VIEW_AS_ALLOWED:
            return
        spends = request.url.path.endswith("/recruiters") and request.query_params.get("lookup") in ("true", "1")
        if request.method not in ("GET", "HEAD") or spends:
            raise HTTPException(403, "You're viewing the portal as this user: it's read-only. Exit the view to make changes.")


def admin_user(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "Only the portal's admin can do that.")
    return user


# --------------------------------------------------------------------------------------------- one-time links

def make_token(db: Session, user: User, purpose: str, hours: int) -> str:
    token = secrets.token_urlsafe(32)
    db.add(AuthToken(token_hash=_sha(token), user_id=user.id, purpose=purpose,
                     expires_at=datetime.now(timezone.utc) + timedelta(hours=hours)))
    db.commit()
    return token


def use_token(db: Session, token: str, purpose: str) -> User | None:
    row = db.get(AuthToken, _sha(token or ""))
    now = datetime.now(timezone.utc)
    if row is None or row.purpose != purpose or row.used_at is not None or row.expires_at < now:
        return None
    row.used_at = now
    return db.get(User, row.user_id)


# --------------------------------------------------------------------------------------------- brute force

def _too_many_failures(*keys: str, limit: int = FAIL_LIMIT) -> bool:
    now = time.monotonic()
    for key in keys:
        _failures[key] = [t for t in _failures[key] if now - t < FAIL_WINDOW]
        if not _failures[key]:
            del _failures[key]  # made-up emails must not pile up in memory
        elif len(_failures[key]) >= limit:
            return True
    return False


ADDRESS_FAIL_LIMIT = 40  # failed logins from one network address, any emails
EMAIL_FAIL_LIMIT = 30  # failed logins for one email from any number of addresses (a guessing script spread wide)
# Checked for unknown emails too, so a login answers in the same time whether or not the account exists.
_DUMMY_HASH = "scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 32


def _record_failure(*keys: str) -> None:
    for key in keys:
        _failures[key].append(time.monotonic())


# --------------------------------------------------------------------------------------------- data from before accounts

def claim_legacy_data(db: Session, user: User) -> None:
    """Give the admin the single-user data from before accounts: roles and settings, resume, tracker, scores."""
    db.execute(update(UserPrefs).where(UserPrefs.user_id.is_(None)).values(user_id=user.id, email_alerts=False))
    db.execute(text("UPDATE user_profile SET user_id = :u WHERE user_id IS NULL"), {"u": user.id})
    db.execute(text("UPDATE applications SET user_id = :u WHERE user_id IS NULL"), {"u": user.id})
    has_old = db.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_matches'")).first() \
        if db.bind.dialect.name == "sqlite" else None
    if has_old:
        db.execute(text("INSERT OR IGNORE INTO user_job_matches (user_id, job_id, profile_version, score, detail) "
                        "SELECT :u, job_id, profile_version, score, detail FROM job_matches"), {"u": user.id})
    db.commit()


# --------------------------------------------------------------------------------------------- routes

class SignupIn(BaseModel):
    name: str = ""
    email: str
    password: str


class LoginIn(BaseModel):
    email: str
    password: str
    code: str = ""  # the authenticator code (or a recovery code) when the account has the second step on


class TokenIn(BaseModel):
    token: str


class ResetIn(BaseModel):
    token: str
    password: str
    code: str = ""


class EmailIn(BaseModel):
    email: str


class PasswordIn(BaseModel):
    current: str
    new: str


def confirm_required(user: User) -> bool:
    """True while an account must confirm its email before using the portal: only once email really goes out
    (a test or unset mail server could never deliver the link). A made-up address ("sid@gmail.com", 2026-12-20)
    then never gets past the confirm screen."""
    from app.notify.email import email_mode

    return (settings.require_confirmed_email and user.email_verified_at is None and not user.is_admin
            and email_mode() == "on")


def _me(user: User) -> dict:
    return {"id": user.id, "email": user.email, "name": user.name, "is_admin": user.is_admin,
            "email_verified": user.email_verified_at is not None, "two_factor": bool(user.totp_enabled),
            "confirm_required": confirm_required(user)}


# ------------------------------------------------------------------------------------- email addresses

def _nameservers() -> list[str]:
    try:
        with open("/etc/resolv.conf") as f:
            return [ln.split()[1] for ln in f if ln.startswith("nameserver") and len(ln.split()) > 1][:2]
    except OSError:
        return []


def _dns_query(name: str, qtype: int, server: str, timeout: float = 3.0) -> tuple[int, int] | None:
    """(response code, answer count) for one DNS question, asked of the machine's own resolver. None if no answer."""
    qid = secrets.randbelow(65536)
    labels = b"".join(bytes([len(p)]) + p.encode("idna") for p in name.strip(".").split(".") if p)
    packet = qid.to_bytes(2, "big") + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + labels + b"\x00" \
        + qtype.to_bytes(2, "big") + b"\x00\x01"
    with socket.socket(socket.AF_INET6 if ":" in server else socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        try:
            s.sendto(packet, (server, 53))
            data = s.recv(4096)
        except OSError:
            return None
    if len(data) < 12 or int.from_bytes(data[:2], "big") != qid:
        return None
    return data[3] & 0x0F, int.from_bytes(data[6:8], "big")


def domain_takes_mail(email: str) -> bool:
    """False only when DNS says plainly that the address's domain can't receive mail: the domain doesn't exist
    (gmial.con), or it has neither a mail server (MX) nor an address (A). Any doubt (no resolver, a timeout) is a
    yes: a real person must never be turned away by a DNS hiccup."""
    domain = email.rsplit("@", 1)[-1].lower()
    for server in _nameservers():
        mx = _dns_query(domain, 15, server)
        if mx is None:
            continue
        rcode, answers = mx
        if rcode == 3:  # NXDOMAIN: no such domain
            return False
        if rcode != 0 or answers:
            return True
        a = _dns_query(domain, 1, server)
        return a is None or a[0] != 0 or a[1] > 0
    return True


def _log_link(kind: str, email: str, link: str) -> None:
    """An email that didn't go out. Without a real mail server (the laptop copy, a first setup) the link is
    written to the log so the account can still be confirmed; with one, never: a link in the log would let anyone
    who can read it confirm an address they don't own, or reset someone's password."""
    from app.notify.email import email_mode

    if email_mode() == "on":
        log.warning("%s email to %s could not be sent; the link was not logged", kind, email)
    else:
        log.info("%s email not sent (email not set up); link for %s: %s", kind, email, link)


_NO_MAIL = "That email address can't receive mail (its domain doesn't exist). Check it for typos."


# --------------------------------------------------------------------------------------------- second step

# The answer that tells the login screen to ask for the authenticator code (the password was right).
TWO_FACTOR = "two_factor_required"


def second_step_ok(db: Session, user: User, code: str) -> bool:
    """True when `code` is the account's current authenticator code (never one already used) or one of its
    unused recovery codes (used up here). The caller commits."""
    code = (code or "").strip()
    if not code or not user.totp_secret:
        return False
    step = totp.match(user.totp_secret, code, after=user.totp_last_step)
    if step is not None:
        user.totp_last_step = step
        return True
    hashes = (user.totp_recovery or "").split()
    h = totp.hash_recovery(code)
    if h in hashes:
        hashes.remove(h)
        user.totp_recovery = " ".join(hashes)
        record("two_factor_recovery_used", user.id, f"{len(hashes)} left")
        return True
    return False


def _require_second_step(db: Session, user: User, code: str, keys: tuple[str, ...], request: Request | None) -> None:
    """Raise unless the account has no second step or `code` passes it. A wrong code counts as a failed login."""
    if not user.totp_enabled:
        return
    if not (code or "").strip():
        raise HTTPException(401, TWO_FACTOR)
    if not second_step_ok(db, user, code):
        _record_failure(*keys)
        record("login_failed", user.id, "wrong authenticator code", request)
        raise HTTPException(401, "That code isn't right. Use the current code from your authenticator app, or a "
                                 "recovery code.")


def _client(request: Request) -> str:
    return "ip:" + (request.client.host if request.client else "?")


@router.post("/api/auth/signup")
def signup(body: SignupIn, request: Request, response: Response, db: Session = Depends(get_session)):
    from app.notify.email import send_welcome
    from app.prefs import get_prefs

    from app.ratelimit import limits

    email = body.email.strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(400, "That doesn't look like an email address.")
    _check_password(body.password)
    if not domain_takes_mail(email):
        record("signup_refused", None, f"no mail domain: {email.rsplit('@', 1)[-1]}", request)
        raise HTTPException(400, _NO_MAIL)
    # Every sign-up sends a welcome email from the site's mail account: a script signing up in a loop would
    # get that account flagged for spam. Per client address, then all sign-ups together. Counted once the form is
    # well formed: typos used to count, so a few mistakes locked a person, or a whole campus network behind one
    # address, out for an hour. The taken-email check stays behind the limit, so a script can't use it to learn
    # which addresses have accounts.
    if not (limits.allow("signup:" + _client(request), settings.signups_per_hour_per_client, 3600)
            and limits.allow("signup:all", settings.signups_per_hour, 3600)):
        record("signup_limited", None, _client(request), request)
        raise HTTPException(429, "Too many sign-ups right now. Please try again in an hour.")
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "There's already an account with that email. Log in instead.")
    first = db.scalar(select(func.count()).select_from(User)) == 0
    admin = email == settings.admin_email.strip().lower() if settings.admin_email else first
    user = User(email=email, name=body.name.strip()[:120], password_hash=hash_password(body.password), is_admin=admin,
                unsubscribe_token=secrets.token_urlsafe(32))
    db.add(user)
    db.commit()
    if admin:
        claim_legacy_data(db, user)
    get_prefs(db, user.id)  # their own roles and alert settings (alerts off until they switch them on)
    record("signup", user.id, "admin" if admin else "", request)
    link = f"{settings.public_url.rstrip('/')}/?verify={make_token(db, user, 'verify', VERIFY_HOURS)}"
    if not send_welcome(user, link):
        _log_link("Welcome", email, link)
    _start_session(db, user, response)
    return _me(user)


@router.post("/api/auth/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_session)):
    email = body.email.strip().lower()
    # Locked per email *and address* (5 tries), per address, and per email at EMAIL_FAIL_LIMIT: locking per email
    # alone let anyone lock a known user out by typing 5 wrong passwords for them.
    keys = ("email:" + email + "|" + _client(request), _client(request))
    user = db.scalar(select(User).where(User.email == email))
    # One address is many people on a campus or office network: 5 typos there must not lock everyone out, so the
    # address alone allows ADDRESS_FAIL_LIMIT (2026-12-21, before a group of new users).
    if _too_many_failures(keys[0]) or _too_many_failures(keys[1], limit=ADDRESS_FAIL_LIMIT) \
            or _too_many_failures("email:" + email, limit=EMAIL_FAIL_LIMIT):
        record("login_locked", user.id if user else None, email, request)
        raise HTTPException(429, "Too many attempts. Wait 15 minutes, or reset your password.")
    good = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if user is None or not good:
        _record_failure(*keys, "email:" + email)
        record("login_failed", user.id if user else None, "" if user else f"no account: {email}", request)
        raise HTTPException(401, "That email and password don't match.")
    if user.disabled:
        record("login_failed", user.id, "account switched off", request)
        raise HTTPException(403, "This account has been switched off. Contact the portal's admin.")
    _require_second_step(db, user, body.code, keys + ("email:" + email,), request)
    _start_session(db, user, response)
    record("login", user.id, "", request)
    return _me(user)


@router.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_session)):
    token = request.cookies.get(COOKIE)
    if token:
        row = db.get(AuthSession, _sha(token))
        if row:
            record("logout", row.user_id, "", request)
        db.execute(delete(AuthSession).where(AuthSession.token_hash == _sha(token)))
        db.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def me(request: Request, response: Response, db: Session = Depends(get_session)):
    user = user_from_request(request, db)
    if user is None:
        raise HTTPException(401, "Not logged in.")
    _renew(request, response, db)
    out = _me(user)
    if viewing_as(request):
        row = _session_row(request, db)
        out["viewing_as"] = {"admin_email": request.state.real_user.email, "until": row.expires_at if row else None}
    return out


VIEW_AS_MINUTES = 60


def _swap_session(db: Session, request: Request, response: Response, admin: User, view_as: User | None) -> None:
    """Replace the current login with a new one (viewing as someone, or the admin's own). A new cookie, so the
    60-second page cache, keyed by cookie, never serves one user's pages to the other."""
    old = request.cookies.get(COOKIE)
    if old:
        db.execute(delete(AuthSession).where(AuthSession.token_hash == _sha(old)))
    token = secrets.token_urlsafe(32)
    minutes = VIEW_AS_MINUTES if view_as else settings.session_days * 24 * 60
    db.add(AuthSession(token_hash=_sha(token), user_id=admin.id, view_as_user_id=view_as.id if view_as else None,
                       expires_at=datetime.now(timezone.utc) + timedelta(minutes=minutes)))
    db.commit()
    response.set_cookie(COOKIE, token, max_age=settings.session_days * 86400, httponly=True, samesite="lax",
                        secure=settings.secure_cookies, path="/")


@router.post("/api/admin/users/{user_id}/view-as")
def start_view_as(user_id: int, request: Request, response: Response, db: Session = Depends(get_session)):
    """The admin sees the portal exactly as this user does, read-only, for up to an hour. Logged."""
    admin = current_user(request, db)
    if viewing_as(request) or not admin.is_admin:
        raise HTTPException(403, "Only the portal's admin can do that.")
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, "No such user.")
    if target.id == admin.id:
        raise HTTPException(400, "That's you.")
    _swap_session(db, request, response, admin, target)
    record("admin_viewed_user", target.id, "started viewing the portal as them (read-only)", request, actor_id=admin.id)
    return _me(target) | {"viewing_as": {"admin_email": admin.email}}


@router.post("/api/admin/view-as/stop")
def stop_view_as(request: Request, response: Response, db: Session = Depends(get_session)):
    row = _session_row(request, db)
    if row is not None and row.view_as_user_id is None:
        user = db.get(User, row.user_id)  # already back (a second click): nothing to undo
        if user is not None and user.is_admin:
            return _me(user)
    if row is None or row.view_as_user_id is None:
        raise HTTPException(400, "You're not viewing as anyone.")
    admin = db.get(User, row.user_id)
    viewed = row.view_as_user_id
    _swap_session(db, request, response, admin, None)
    record("admin_viewed_user", viewed, "stopped viewing as them", request, actor_id=admin.id)
    return _me(admin)


@router.post("/api/auth/verify")
def verify_email(body: TokenIn, db: Session = Depends(get_session)):
    user = use_token(db, body.token, "verify")
    if user is None:
        raise HTTPException(400, "That confirmation link is invalid or has expired. Ask for a new one in My profile.")
    user.email_verified_at = user.email_verified_at or datetime.now(timezone.utc)
    db.commit()
    record("email_verified", user.id)
    return _me(user)


@router.post("/api/auth/resend-verification")
def resend_verification(user: User = Depends(current_user), db: Session = Depends(get_session)):
    from app.notify.email import send_welcome

    from app.ratelimit import limits

    if user.email_verified_at:
        return {"sent": False, "already_verified": True}
    if not limits.allow(f"verify:{user.id}", settings.verification_emails_per_hour, 3600):
        raise HTTPException(429, "We've sent a few confirmation emails already. Check your inbox and spam folder, "
                                 "or try again in an hour.")
    link = f"{settings.public_url.rstrip('/')}/?verify={make_token(db, user, 'verify', VERIFY_HOURS)}"
    sent = send_welcome(user, link)
    if not sent:
        _log_link("Confirmation", user.email, link)
    record("verification_resent", user.id, "sent" if sent else "not sent")
    return {"sent": sent}


@router.post("/api/auth/change-email")
def change_email(body: EmailIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_session)):
    """Fix the address of an account that hasn't confirmed it yet (a typo, or an address that doesn't exist), and
    send the confirmation link there. A confirmed address isn't changed here."""
    from app.notify.email import send_welcome

    from app.ratelimit import limits

    if viewing_as(request):
        raise HTTPException(403, "You're viewing the portal as this user: it's read-only.")
    if user.email_verified_at:
        raise HTTPException(400, "Your email is already confirmed.")
    email = body.email.strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(400, "That doesn't look like an email address.")
    if not domain_takes_mail(email):
        raise HTTPException(400, _NO_MAIL)
    if not limits.allow(f"verify:{user.id}", settings.verification_emails_per_hour, 3600):
        raise HTTPException(429, "We've sent a few confirmation emails already. Try again in an hour.")
    if email != user.email:
        if db.scalar(select(User).where(User.email == email)):
            raise HTTPException(409, "There's already an account with that email. Log in to it instead.")
        old = user.email
        user.email = email
        db.execute(delete(AuthToken).where(AuthToken.user_id == user.id, AuthToken.purpose == "verify"))
        db.commit()
        record("email_changed", user.id, f"{old} -> {email} (not confirmed yet)", request)
    link = f"{settings.public_url.rstrip('/')}/?verify={make_token(db, user, 'verify', VERIFY_HOURS)}"
    sent = send_welcome(user, link)
    if not sent:
        _log_link("Confirmation", user.email, link)
    return _me(user) | {"sent": sent}


@router.post("/api/auth/forgot")
def forgot_password(body: EmailIn, request: Request, db: Session = Depends(get_session)):
    """Always the same answer, so it can't be used to find out who has an account."""
    from app.notify.email import send_reset

    email = body.email.strip().lower()
    if not _too_many_failures("reset:" + email) and not _too_many_failures("reset:" + _client(request), limit=ADDRESS_FAIL_LIMIT):
        # at most a few reset emails per email address, and per client, per 15 minutes: one client asking for
        # every account's reset in turn would use up the daily email cap that alerts and confirmations need
        _record_failure("reset:" + email, "reset:" + _client(request))
        user = db.scalar(select(User).where(User.email == email))
        if user:
            record("password_reset_requested", user.id, "", request)
            link = f"{settings.public_url.rstrip('/')}/?reset={make_token(db, user, 'reset', RESET_HOURS)}"
            if not send_reset(user, link):
                _log_link("Reset", email, link)
    return {"ok": True}


@router.post("/api/auth/reset")
def reset_password(body: ResetIn, response: Response, db: Session = Depends(get_session)):
    _check_password(body.password)
    # The link alone mustn't get past the second step: check the code before the link is used up.
    row = db.get(AuthToken, _sha(body.token or ""))
    pending = db.get(User, row.user_id) if row is not None and row.purpose == "reset" and row.used_at is None else None
    if pending is not None and pending.totp_enabled:
        if _too_many_failures("reset2:" + str(pending.id)):
            raise HTTPException(429, "Too many attempts. Wait 15 minutes.")
        _require_second_step(db, pending, body.code, ("reset2:" + str(pending.id),), None)
    user = use_token(db, body.token, "reset")
    if user is None:
        raise HTTPException(400, "That reset link is invalid or has expired. Ask for a new one.")
    user.password_hash = hash_password(body.password)
    user.email_verified_at = user.email_verified_at or datetime.now(timezone.utc)  # they read the email
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))  # log out everywhere else
    db.commit()
    _failures.pop("email:" + user.email, None)
    _start_session(db, user, response)
    record("password_reset", user.id)
    return _me(user)


@router.post("/api/auth/password")
def change_password(body: PasswordIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_session)):
    if not verify_password(body.current, user.password_hash):
        raise HTTPException(400, "Your current password isn't right.")
    _check_password(body.new)
    user.password_hash = hash_password(body.new)
    keep = _sha(request.cookies.get(COOKIE, ""))
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.token_hash != keep))
    db.commit()
    record("password_changed", user.id, "", request)
    return {"ok": True}


class TwoFactorSetupIn(BaseModel):
    password: str


class TwoFactorCodeIn(BaseModel):
    code: str


class TwoFactorOffIn(BaseModel):
    password: str
    code: str


def _two_factor_guard(user: User, request: Request) -> tuple[str, ...]:
    keys = ("2fa:" + str(user.id), _client(request))
    if _too_many_failures(keys[0]) or _too_many_failures(keys[1], limit=ADDRESS_FAIL_LIMIT):
        raise HTTPException(429, "Too many attempts. Wait 15 minutes.")
    return keys


@router.post("/api/auth/2fa/setup")
def two_factor_setup(body: TwoFactorSetupIn, request: Request, user: User = Depends(current_user),
                     db: Session = Depends(get_session)):
    """Start turning the second step on: a new secret to add to an authenticator app. Nothing changes at login
    until /enable gets a code from that app."""
    keys = _two_factor_guard(user, request)
    if user.totp_enabled:
        raise HTTPException(400, "The second step is already on. Turn it off first to set up a new app.")
    if not verify_password(body.password, user.password_hash):
        _record_failure(*keys)
        raise HTTPException(400, "Your password isn't right.")
    user.totp_secret = totp.new_secret()
    db.commit()
    return {"secret": user.totp_secret, "uri": totp.otpauth_uri(user.totp_secret, user.email)}


@router.post("/api/auth/2fa/enable")
def two_factor_enable(body: TwoFactorCodeIn, request: Request, user: User = Depends(current_user),
                      db: Session = Depends(get_session)):
    keys = _two_factor_guard(user, request)
    if user.totp_enabled:
        raise HTTPException(400, "The second step is already on.")
    step = totp.match(user.totp_secret or "", body.code)
    if step is None:
        _record_failure(*keys)
        raise HTTPException(400, "That code doesn't match. Check the app shows FreshJobs and try the current code.")
    codes = totp.new_recovery_codes()
    user.totp_enabled, user.totp_last_step = True, step
    user.totp_recovery = " ".join(totp.hash_recovery(c) for c in codes)
    keep = _sha(request.cookies.get(COOKIE, ""))  # every other browser must log in again, with the code
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.token_hash != keep))
    db.commit()
    record("two_factor_on", user.id, "", request)
    return {"ok": True, "recovery_codes": codes}


@router.post("/api/auth/2fa/disable")
def two_factor_disable(body: TwoFactorOffIn, request: Request, user: User = Depends(current_user),
                       db: Session = Depends(get_session)):
    keys = _two_factor_guard(user, request)
    if not user.totp_enabled:
        return {"ok": True}
    if not verify_password(body.password, user.password_hash) or not second_step_ok(db, user, body.code):
        _record_failure(*keys)
        db.commit()
        raise HTTPException(400, "Your password or code isn't right.")
    user.totp_enabled, user.totp_secret, user.totp_last_step, user.totp_recovery = False, None, None, ""
    db.commit()
    record("two_factor_off", user.id, "", request)
    return {"ok": True}


@router.post("/api/auth/2fa/recovery-codes")
def two_factor_new_codes(body: TwoFactorOffIn, request: Request, user: User = Depends(current_user),
                         db: Session = Depends(get_session)):
    """Fresh recovery codes (the old ones stop working)."""
    keys = _two_factor_guard(user, request)
    if not user.totp_enabled:
        raise HTTPException(400, "The second step is off.")
    if not verify_password(body.password, user.password_hash) or not second_step_ok(db, user, body.code):
        _record_failure(*keys)
        db.commit()
        raise HTTPException(400, "Your password or code isn't right.")
    codes = totp.new_recovery_codes()
    user.totp_recovery = " ".join(totp.hash_recovery(c) for c in codes)
    db.commit()
    record("two_factor_codes", user.id, "", request)
    return {"ok": True, "recovery_codes": codes}


def two_factor_status(user: User) -> dict:
    return {"enabled": bool(user.totp_enabled), "recovery_left": len((user.totp_recovery or "").split())}


@router.get("/api/auth/2fa")
def two_factor_get(user: User = Depends(current_user)):
    return two_factor_status(user)


class DeleteAccountIn(BaseModel):
    password: str


def delete_account_data(db: Session, user_id: int) -> None:
    """Remove an account and everything that's theirs: sessions, links, settings, resume, tracker, scores."""
    for table in ("auth_sessions", "auth_tokens", "user_prefs", "user_profile", "applications", "user_job_matches", "resume_tailorings", "outreach_drafts",
                  "push_subscriptions", "push_notes", "apply_picks", "apply_answers", "extension_tokens", "hidden_jobs", "hidden_employers",
                  "watches"):
        db.execute(text(f"DELETE FROM {table} WHERE user_id = :u"), {"u": user_id})
    db.execute(delete(User).where(User.id == user_id))
    db.commit()


@router.delete("/api/auth/account")
def delete_my_account(body: DeleteAccountIn, request: Request, response: Response, user: User = Depends(current_user),
                      db: Session = Depends(get_session)):
    """Delete my account: my resume, roles, tracker, scores and alerts. Needs the password, as a confirmation."""
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(400, "That password isn't right.")
    if user.is_admin:
        raise HTTPException(400, "The admin account can't delete itself here.")
    uid, email = user.id, user.email
    delete_account_data(db, uid)
    record("account_deleted", uid, f"by the user ({email.split('@')[-1]})", request)
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


def _unsubscriber(db: Session, token: str) -> User | None:
    return db.scalar(select(User).where(User.unsubscribe_token == token)) if token else None


_BAD_LINK = ("That unsubscribe link isn't valid.", "Log in and switch alerts off in My profile.")


@router.get("/api/alerts/unsubscribe", response_class=HTMLResponse)
def unsubscribe_page(token: str = "", what: str = "alerts", db: Session = Depends(get_session)):
    """The link in an alert email asks first and changes nothing: mail scanners open every link in a message (Microsoft
    cloud addresses fetched it seconds after each alert, 2026-11-14), and a GET that unsubscribed would switch alerts
    off behind the reader's back. The button POSTs back here with confirm=1."""
    if _unsubscriber(db, token) is None:
        # _page is already a response: wrapping it in another HTMLResponse answered 500 (2026-11-14).
        return _page(*_BAD_LINK, status=400)
    from html import escape
    from urllib.parse import quote

    reminders = what == "reminders"
    watches = what == "watches"
    digest = what == "digest"
    action = escape(f"/api/alerts/unsubscribe?token={quote(token, safe='')}&confirm=1"
                    + ("&what=reminders" if reminders else "&what=watches" if watches else "&what=digest" if digest
                       else ""))
    button = (f"<form method='post' action='{action}' style='margin:20px 0 0'><button type='submit' "
              "style='background:#6d28d9;color:#fff;border:0;border-radius:10px;padding:10px 18px;font-size:15px;"
              "font-weight:700;cursor:pointer'>Unsubscribe</button></form>")
    if reminders:
        return _page("Stop follow-up reminders?", "You'll get no more emails about applications due a follow-up. "
                     "You can switch them back on in the Tracker.", extra_html=button.replace(">Unsubscribe<", ">Stop reminders<"))
    if digest:
        return _page("Stop the weekly digest?", "You'll get no more Sunday summary emails. Your alerts and reminders "
                     "don't change. You can switch it back on in My profile.",
                     extra_html=button.replace(">Unsubscribe<", ">Stop the digest<"))
    if watches:
        return _page("Stop emails about what you follow?", "You'll get no more emails about the employers and saved "
                     "searches you follow. Phone notifications and the list itself stay; change them in My profile.",
                     extra_html=button.replace(">Unsubscribe<", ">Stop these emails<"))
    return _page("Stop FreshJobs alerts?", "You'll get no more job alert emails. You can switch them back on in My profile.",
                 extra_html=button)


@router.post("/api/alerts/unsubscribe")
def unsubscribe(token: str = "", confirm: bool = False, what: str = "alerts", db: Session = Depends(get_session)):
    """Turns alerts off: the confirm page's button (confirm=1, answers with a page), or a mail app's RFC 8058 one-click
    POST to the List-Unsubscribe link (answers JSON)."""
    user = _unsubscriber(db, token)
    if user is None:
        return _page(*_BAD_LINK, status=400) if confirm else Response(status_code=400)
    if what == "reminders":
        db.execute(update(UserPrefs).where(UserPrefs.user_id == user.id).values(tracker_reminders=False))
        db.commit()
        record("reminders_off", user.id, "confirm button" if confirm else "one-click (mail app)")
        if not confirm:
            return {"ok": True}
        return _page("Reminders are off.", f"{user.email} won't get follow-up reminders any more. "
                     "You can switch them back on in the Tracker.")
    if what == "digest":
        db.execute(update(UserPrefs).where(UserPrefs.user_id == user.id).values(weekly_digest=False))
        db.commit()
        record("digest_off", user.id, "confirm button" if confirm else "one-click (mail app)")
        if not confirm:
            return {"ok": True}
        return _page("The weekly digest is off.", f"{user.email} won't get the Sunday summary any more. "
                     "You can switch it back on in My profile.")
    if what == "watches":
        from app.models import Watch

        db.execute(update(Watch).where(Watch.user_id == user.id).values(email=False))
        db.commit()
        record("watch_emails_off", user.id, "confirm button" if confirm else "one-click (mail app)")
        if not confirm:
            return {"ok": True}
        return _page("Those emails are off.", f"{user.email} won't get emails about what it follows any more. "
                     "You can switch them back on in My profile.")
    db.execute(update(UserPrefs).where(UserPrefs.user_id == user.id).values(email_alerts=False))
    db.commit()
    record("unsubscribed", user.id, "confirm button" if confirm else "one-click (mail app)")
    if not confirm:
        return {"ok": True}
    return _page("You're unsubscribed.", f"{user.email} won't get FreshJobs alerts any more. "
                 f"You can switch them back on in My profile.")


def _page(title: str, body: str, status: int = 200, extra_html: str = "") -> HTMLResponse:
    from html import escape

    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>FreshJobs</title><body style='font-family:system-ui,sans-serif;background:#f5f3ff;margin:0'>"
        "<div style='max-width:440px;margin:15vh auto;background:#fff;border-radius:16px;padding:32px;"
        "box-shadow:0 10px 30px rgba(76,29,149,.12)'><p style='margin:0 0 8px;font-weight:800;color:#5b21b6'>"
        f"⚡ FreshJobs</p><h1 style='margin:0 0 8px;font-size:22px;color:#0c0a1d'>{escape(title)}</h1>"
        f"<p style='margin:0;color:#475569;line-height:1.5'>{escape(body)}</p>"
        f"{extra_html}"
        f"<p style='margin:20px 0 0'><a href='{escape(settings.public_url)}' style='color:#6d28d9'>Open FreshJobs →</a></p>"
        "</div></body>", status)
