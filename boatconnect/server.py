"""The web service: accounts, boats, join requests, bookings and sign-ons, all under /api, and the built frontend for every other address.

Who may do what:
  * anyone may read the list of approved boats;
  * a registered user may add a boat (it waits for the administrator) and ask to join an approved one, as owner or as crew;
  * the administrator (ADMIN_EMAILS) approves boats and owner requests; the owners of a boat approve its crew requests (the administrator may too);
  * a member of a boat sees its calendar; only an owner makes a booking; any member signs on to one.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import auth, emails, ical, ledger, photos, workspace
from .config import Settings
from .mail import Mail, Mailer, NoMailer, SmtpMailer
from .store import BOAT_NAME_CHARS, NAME_CHARS, TEXT_CHARS, Store, StoreError

logger = logging.getLogger(__name__)

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
COOKIE = "boatconnect_session"
MAX_BODY_BYTES = 100_000
MAX_PHOTO_BYTES = 900_000                        # the browser scales a photo down before sending it; the web server in front allows 1 MB
MAX_CALENDAR_SPAN_SECONDS = 100 * 24 * 3600

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


class WebFiles(StaticFiles):
    """The built frontend. A page that is not a file (/boats/abc, /login) is the app's own route, so it gets index.html; the hashed files under /assets are kept for a
    year, everything else is re-checked on every load so a deploy shows up on a plain reload."""

    async def get_response(self, path: str, scope):
        try:
            response = await super().get_response(path, scope)
        except Exception:
            response = None
        if response is None or response.status_code == 404:
            if path.startswith("assets/") or "." in path.rsplit("/", 1)[-1]:
                raise HTTPException(status_code=404)
            response = FileResponse(WEB_DIST / "index.html")
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if path.startswith("assets/") else "no-cache"
        return response


class Credentials(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=500)


def _clean_name(value: str) -> str:
    value = " ".join(value.split())
    if not value:
        raise ValueError("enter your name")
    return value


PHONE_CHARS = set("0123456789 +-().")


def _clean_phone(value: str) -> str:
    """A telephone number as people write it: digits with spaces, dots, dashes, parentheses and a leading +; seven to fifteen digits."""
    value = " ".join(value.split())
    digits = sum(c.isdigit() for c in value)
    if not set(value) <= PHONE_CHARS or "+" in value[1:] or not 7 <= digits <= 15:
        raise ValueError("enter a telephone number, for example +1 310 555 0123")
    return value


class Registration(Credentials):
    name: str = Field(min_length=1, max_length=NAME_CHARS)
    phone: str = Field(max_length=40)

    _name = field_validator("name")(lambda cls, v: _clean_name(v))
    _phone = field_validator("phone")(lambda cls, v: _clean_phone(v))


class ProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=NAME_CHARS)
    phone: str = Field(max_length=40)

    _name = field_validator("name")(lambda cls, v: _clean_name(v))
    _phone = field_validator("phone")(lambda cls, v: _clean_phone(v))


class UserEdit(ProfileIn):
    email: str = Field(max_length=320)


class PasswordChange(BaseModel):
    current: str = Field(max_length=500)
    password: str = Field(max_length=500)


class PasswordOnly(BaseModel):
    password: str = Field(max_length=500)


def _zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("that is not a time zone name such as America/Los_Angeles")
    return value


class BoatEdit(BaseModel):
    name: str = Field(min_length=1, max_length=BOAT_NAME_CHARS)
    home_port: str = Field(min_length=1, max_length=BOAT_NAME_CHARS)
    description: str = Field(default="", max_length=TEXT_CHARS)
    timezone: str = Field(max_length=64)
    legal_owner: str = Field(default="", max_length=120)     # whoever holds title: a company (SV Scooter, LLC) or a person

    _tz = field_validator("timezone")(lambda cls, v: _zone(v))

    @field_validator("name", "home_port")
    @classmethod
    def _squash(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("this cannot be blank")
        return value


class BoatIn(BoatEdit):
    share_percent: float = Field(gt=0, le=100)


class ShareIn(BaseModel):
    share_percent: float = Field(gt=0, le=100)


class ForgotIn(BaseModel):
    email: str = Field(max_length=320)


class ResetIn(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=500)


class MessageIn(BaseModel):
    subject: str = Field(default="", max_length=100)
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("subject")
    @classmethod
    def _subject(cls, value: str) -> str:
        return " ".join(value.split())

    @field_validator("body")
    @classmethod
    def _body(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("write a message")
        return value


class PreferencesIn(BaseModel):
    email_trips: bool


class JoinIn(BaseModel):
    role: str = Field(pattern="^(owner|crew)$")
    share_percent: Optional[float] = Field(default=None, gt=0, le=100)
    message: str = Field(default="", max_length=500)


class Decision(BaseModel):
    approve: bool


class InventoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(default="", max_length=60)
    location: str = Field(default="", max_length=120)
    quantity: int = Field(default=1, ge=0, le=100000)
    condition: str = Field(default="", max_length=60)
    serial: str = Field(default="", max_length=120)
    value_cents: Optional[int] = Field(default=None, ge=0, le=10_000_000_00)
    notes: str = Field(default="", max_length=1000)


class LinkIn(BaseModel):
    label: str = Field(default="", max_length=120)
    url: str = Field(min_length=1, max_length=500)


class ChecklistTemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    items: List[str] = Field(max_length=200)


class ChecklistRunIn(BaseModel):
    name: str = Field(default="", max_length=120)
    items: List[str] = Field(default_factory=list, max_length=200)
    template_id: Optional[str] = Field(default=None, max_length=64)
    booking_id: Optional[str] = Field(default=None, max_length=64)


class TickIn(BaseModel):
    checked: bool


class HoursIn(BaseModel):
    date: str = Field(max_length=10)
    hours: float = Field(ge=0, le=1_000_000)


class MaintenanceIn(BaseModel):
    date: str = Field(max_length=10)
    description: str = Field(min_length=1, max_length=500)
    engine_hours: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    cost_cents: Optional[int] = Field(default=None, ge=0, le=10_000_000_00)


class ScheduleIn(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    every_days: Optional[int] = Field(default=None, ge=1, le=3650)
    every_hours: Optional[float] = Field(default=None, gt=0, le=100_000)


class CompleteIn(BaseModel):
    date: str = Field(max_length=10)
    engine_hours: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    cost_cents: Optional[int] = Field(default=None, ge=0, le=10_000_000_00)


class CaptionIn(BaseModel):
    caption: str = Field(default="", max_length=300)


class CostIn(BaseModel):
    date: str = Field(max_length=10)
    description: str = Field(min_length=1, max_length=200)
    category: str = Field(default="", max_length=60)
    amount_cents: int = Field(gt=0, le=10_000_000_00)
    paid_by: Optional[str] = Field(default=None, max_length=64)
    paid_by_company: bool = False


class ReversalIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


class CompanyAccountIn(BaseModel):
    label: str = Field(min_length=1, max_length=120)


class BoatValueIn(BaseModel):
    date: str = Field(max_length=10)
    memo: str = Field(default="", max_length=200)
    amount_cents: int = Field(gt=0, le=10_000_000_00)
    member: str = Field(max_length=64)


class ContributionIn(BaseModel):
    date: str = Field(max_length=10)
    memo: str = Field(default="", max_length=200)
    amount_cents: int = Field(gt=0, le=10_000_000_00)
    member: str = Field(max_length=64)


class SettlementIn(BaseModel):
    date: str = Field(max_length=10)
    memo: str = Field(default="", max_length=200)
    amount_cents: int = Field(gt=0, le=10_000_000_00)
    from_user: str = Field(max_length=64)
    to_user: str = Field(max_length=64)


class BookingIn(BaseModel):
    title: str = Field(min_length=1, max_length=BOAT_NAME_CHARS)
    start: float
    end: float
    capacity: Optional[int] = Field(default=None, ge=1, le=100)
    notes: str = Field(default="", max_length=1000)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("give the trip a title")
        return value


def create_app(store: Optional[Store] = None, cookie_secure: bool = False, admin_emails: Tuple[str, ...] = (), mailer: Optional[Mailer] = None,
               public_url: str = "https://boatconnect.org") -> FastAPI:
    login_failures = auth.Throttle(limit=5, window_seconds=15 * 60)         # per email
    address_failures = auth.Throttle(limit=30, window_seconds=15 * 60)      # per address
    registrations = auth.Throttle(limit=20, window_seconds=3600)            # per address
    boats_added = auth.Throttle(limit=5, window_seconds=24 * 3600)          # per user
    requests_made = auth.Throttle(limit=20, window_seconds=24 * 3600)       # per user
    bookings_made = auth.Throttle(limit=60, window_seconds=24 * 3600)       # per user
    photos_sent = auth.Throttle(limit=30, window_seconds=24 * 3600)         # per user
    feed_misses = auth.Throttle(limit=30, window_seconds=15 * 60)           # wrong feed addresses, per address
    forgot_by_address = auth.Throttle(limit=8, window_seconds=3600)         # password-reset requests, per address
    forgot_by_email = auth.Throttle(limit=3, window_seconds=3600)           # ... and per account, so one person cannot be flooded with reset mail
    reset_misses = auth.Throttle(limit=10, window_seconds=15 * 60)          # wrong or used reset links, per address
    messages_sent = auth.Throttle(limit=20, window_seconds=24 * 3600)       # messages to a boat's crew, per user
    unsubscribe_misses = auth.Throttle(limit=30, window_seconds=15 * 60)    # wrong unsubscribe links, per address

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if app.state.store is None:
            settings = Settings.from_env()
            app.state.store = Store(str(settings.data_dir / "boatconnect.db"))
            app.state.cookie_secure = settings.cookie_secure
            app.state.admin_emails = settings.admin_emails
            app.state.public_url = settings.public_url
            app.state.mailer = SmtpMailer(settings.mail_host, settings.mail_port, settings.mail_from, settings.mail_reply_to or None, starttls=settings.mail_starttls, username=settings.mail_user, password=settings.mail_password) if settings.mail_host else NoMailer()
        yield

    app = FastAPI(title="boatconnect", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.cookie_secure = cookie_secure
    app.state.admin_emails = tuple(e.lower() for e in admin_emails)
    app.state.mailer = mailer or NoMailer()
    app.state.public_url = public_url.rstrip("/")

    @app.middleware("http")
    async def protect(request: Request, call_next):
        declared = request.headers.get("content-length")
        path = request.url.path
        is_photo = (request.method == "PUT" and path.endswith("/photo")) or (request.method == "POST" and path.endswith("/gallery"))
        allowed = MAX_PHOTO_BYTES if is_photo else MAX_BODY_BYTES
        if declared and declared.isdigit() and int(declared) > allowed:
            response: Response = Response(status_code=413, content='{"detail":"request too large"}', media_type="application/json")
        else:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if app.state.cookie_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    # ---- guards ------------------------------------------------------------------------------------------------------------------------------------------------

    def same_origin(request: Request) -> None:
        """A browser sends Origin on a cross-site request; it must be this server's own address."""
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            raise HTTPException(status_code=403, detail="cross-origin request refused")

    async def optional_user(request: Request) -> Optional[Dict[str, Any]]:
        token = request.cookies.get(COOKIE)
        return await app.state.store.run(app.state.store.user_for_login, auth.hash_token(token)) if token else None

    async def current_user(user: Optional[Dict[str, Any]] = Depends(optional_user)) -> Dict[str, Any]:
        if user is None:
            raise HTTPException(status_code=401, detail="log in first")
        return user

    def is_admin(user: Optional[Dict[str, Any]]) -> bool:
        return bool(user) and user["email"] in app.state.admin_emails

    def address(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def limit(throttle: auth.Throttle, key: str, what: str) -> None:
        if throttle.blocked(key):
            raise HTTPException(status_code=429, detail=f"you have made too many {what} today; try again tomorrow", headers={"Retry-After": str(throttle.retry_after(key))})

    async def db(function, *args, **kwargs):
        """Run a store call; what the store refuses becomes a 409 whose message the user may read."""
        try:
            return await app.state.store.run(function, *args, **kwargs)
        except StoreError as error:
            raise HTTPException(status_code=409, detail=str(error))

    def start_login(response: Response, token: str) -> None:
        response.set_cookie(COOKIE, token, max_age=int(auth.LOGIN_LIFETIME_SECONDS), httponly=True, samesite="strict", secure=app.state.cookie_secure, path="/")

    def person(user: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": user["id"], "email": user["email"], "name": user["name"], "phone": user.get("phone", ""), "is_admin": is_admin(user), "email_trips": bool(user.get("email_trips", 1))}

    def queue(background: BackgroundTasks, addresses: Any, mail: Mail) -> None:
        """Send after the response has gone, so a slow mail server never holds a request up; nothing happens when no relay is configured."""
        if app.state.mailer.enabled and addresses:
            background.add_task(app.state.mailer.send, list(addresses), mail)

    # ---- accounts ----------------------------------------------------------------------------------------------------------------------------------------------

    @app.post("/api/auth/register", status_code=201, dependencies=[Depends(same_origin)])
    async def register(body: Registration, request: Request, response: Response) -> Dict[str, Any]:
        where = address(request)
        limit(registrations, where, "registrations from here")
        try:
            email = auth.normalize_email(body.email)
            auth.check_password(body.password)
        except auth.AuthError as error:
            raise HTTPException(status_code=422, detail=str(error))
        password_hash = await asyncio.to_thread(auth.hash_password, body.password)
        user_id = await db(app.state.store.create_user, email, body.name, password_hash, body.phone)
        registrations.add(where)
        token, hashed = auth.new_token()
        await app.state.store.run(app.state.store.create_login, user_id, hashed, auth.LOGIN_LIFETIME_SECONDS)
        start_login(response, token)
        return person({"id": user_id, "email": email, "name": body.name, "phone": body.phone})

    @app.post("/api/auth/login", dependencies=[Depends(same_origin)])
    async def login(body: Credentials, request: Request, response: Response) -> Dict[str, Any]:
        where = address(request)
        try:
            email = auth.normalize_email(body.email)
        except auth.AuthError:
            raise HTTPException(status_code=401, detail="wrong email or password")
        for throttle, key in ((login_failures, email), (address_failures, where)):
            if throttle.blocked(key):
                raise HTTPException(status_code=429, detail="too many failed attempts; try again later", headers={"Retry-After": str(throttle.retry_after(key))})
        user = await app.state.store.run(app.state.store.user_by_email, email)
        ok = await asyncio.to_thread(auth.verify_password, body.password, user["password_hash"] if user else None)
        if not (ok and user):
            login_failures.add(email)
            address_failures.add(where)
            raise HTTPException(status_code=401, detail="wrong email or password")
        login_failures.clear(email)
        token, hashed = auth.new_token()
        await app.state.store.run(app.state.store.create_login, user["id"], hashed, auth.LOGIN_LIFETIME_SECONDS)
        start_login(response, token)
        return person(user)

    @app.post("/api/auth/logout", dependencies=[Depends(same_origin)])
    async def logout(request: Request, response: Response) -> Dict[str, bool]:
        token = request.cookies.get(COOKIE)
        if token:
            await app.state.store.run(app.state.store.end_login, auth.hash_token(token))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        return person(user)

    @app.patch("/api/auth/preferences", dependencies=[Depends(same_origin)])
    async def preferences(body: PreferencesIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        await app.state.store.run(app.state.store.set_email_trips, user["id"], body.email_trips)
        return {**person(user), "email_trips": body.email_trips}

    @app.patch("/api/auth/profile", dependencies=[Depends(same_origin)])
    async def profile(body: ProfileIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        await db(app.state.store.update_profile, user["id"], body.name, body.phone)
        return person({**user, "name": body.name, "phone": body.phone})

    async def confirm_password(user: Dict[str, Any], password: str, request: Request) -> None:
        """Changing the password or deleting the account asks for the current password, with the same limit on wrong guesses as logging in."""
        where = address(request)
        for throttle, key in ((login_failures, user["email"]), (address_failures, where)):
            if throttle.blocked(key):
                raise HTTPException(status_code=429, detail="too many failed attempts; try again later", headers={"Retry-After": str(throttle.retry_after(key))})
        row = await app.state.store.run(app.state.store.user_by_email, user["email"])
        if not (row and await asyncio.to_thread(auth.verify_password, password, row["password_hash"])):
            login_failures.add(user["email"])
            address_failures.add(where)
            raise HTTPException(status_code=403, detail="that is not your current password")
        login_failures.clear(user["email"])

    @app.post("/api/auth/password", dependencies=[Depends(same_origin)])
    async def change_password(body: PasswordChange, request: Request, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await confirm_password(user, body.current, request)
        try:
            auth.check_password(body.password)
        except auth.AuthError as error:
            raise HTTPException(status_code=422, detail=str(error))
        new_hash = await asyncio.to_thread(auth.hash_password, body.password)
        await app.state.store.run(app.state.store.change_password, user["id"], new_hash, auth.hash_token(request.cookies.get(COOKIE, "")))
        return {"ok": True}

    @app.post("/api/auth/delete-account", dependencies=[Depends(same_origin)])
    async def delete_account(body: PasswordOnly, request: Request, response: Response, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        """A person deletes their own account (with their password). Refused while they are the only owner of a boat."""
        await confirm_password(user, body.password, request)
        await db(app.state.store.delete_user, user["id"])
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    # ---- the administrator's list of people ---------------------------------------------------------------------------------------------------------------------

    async def administrator(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        if not is_admin(user):
            raise HTTPException(status_code=403, detail="only the administrator may do this")
        return user

    @app.get("/api/admin/users")
    async def admin_users(user: Dict[str, Any] = Depends(administrator)) -> List[Dict[str, Any]]:
        return await app.state.store.run(app.state.store.list_users)

    @app.patch("/api/admin/users/{user_id}", dependencies=[Depends(same_origin)])
    async def admin_edit_user(user_id: str, body: UserEdit, admin: Dict[str, Any] = Depends(administrator)) -> Dict[str, bool]:
        try:
            email = auth.normalize_email(body.email)
        except auth.AuthError as error:
            raise HTTPException(status_code=422, detail=str(error))
        if user_id == admin["id"] and email != admin["email"]:
            raise HTTPException(status_code=403, detail="change your own email address in Your account, not here: it is what makes you the administrator")
        await db(app.state.store.update_user, user_id, body.name, email, body.phone)
        return {"ok": True}

    @app.delete("/api/admin/users/{user_id}", dependencies=[Depends(same_origin)])
    async def admin_delete_user(user_id: str, admin: Dict[str, Any] = Depends(administrator)) -> Dict[str, bool]:
        if user_id == admin["id"]:
            raise HTTPException(status_code=403, detail="delete your own account in Your account, not here")
        await db(app.state.store.delete_user, user_id)
        return {"ok": True}

    @app.post("/api/unsubscribe/{token}")
    async def unsubscribe(token: str, request: Request) -> Dict[str, bool]:
        """The one-click link in a trip email (a mail program may post to it without anyone logging in): the secret in the address says whose emails to stop."""
        where = address(request)
        if unsubscribe_misses.blocked(where):
            raise HTTPException(status_code=429, detail="too many wrong links", headers={"Retry-After": str(unsubscribe_misses.retry_after(where))})
        if not await app.state.store.run(app.state.store.unsubscribe_trips, token):
            unsubscribe_misses.add(where)
            raise HTTPException(status_code=404, detail="that link is not valid")
        return {"ok": True}

    @app.post("/api/auth/forgot", status_code=202, dependencies=[Depends(same_origin)])
    async def forgot_password(body: ForgotIn, request: Request, background: BackgroundTasks) -> Dict[str, bool]:
        """Mail a link to choose a new password. The answer is the same whether or not the address has an account, so this cannot be used to find out who is registered."""
        if not app.state.mailer.enabled:
            raise HTTPException(status_code=503, detail="email is not set up here, so passwords cannot be reset by email; ask the administrator")
        where = address(request)
        limit(forgot_by_address, where, "password-reset requests from here")
        forgot_by_address.add(where)
        try:
            email = auth.normalize_email(body.email)
        except auth.AuthError:
            return {"ok": True}
        if forgot_by_email.blocked(email):
            return {"ok": True}                                                    # quietly: do not tell a stranger that this address was asked about already
        forgot_by_email.add(email)
        account = await app.state.store.run(app.state.store.user_by_email, email)
        if account:
            token, hashed = auth.new_token()
            await app.state.store.run(app.state.store.create_password_reset, account["id"], hashed, 3600)
            queue(background, [account["email"]], emails.password_reset(account["name"], f"{app.state.public_url}/reset?token={token}"))
        return {"ok": True}

    @app.post("/api/auth/reset", dependencies=[Depends(same_origin)])
    async def reset_password(body: ResetIn, request: Request) -> Dict[str, bool]:
        where = address(request)
        limit(reset_misses, where, "wrong reset links")
        try:
            auth.check_password(body.password)
        except auth.AuthError as error:
            raise HTTPException(status_code=422, detail=str(error))
        new_hash = await asyncio.to_thread(auth.hash_password, body.password)
        try:
            await app.state.store.run(app.state.store.reset_password, auth.hash_token(body.token), new_hash)
        except StoreError as error:
            reset_misses.add(where)
            raise HTTPException(status_code=409, detail=str(error))
        return {"ok": True}

    # ---- boats -------------------------------------------------------------------------------------------------------------------------------------------------

    async def describe(boat: Dict[str, Any], user: Optional[Dict[str, Any]], roles: Optional[Dict[str, str]] = None, waiting: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """A boat as the viewer may see it: public facts, and the viewer's own standing with it."""
        if user and roles is None:
            roles = await app.state.store.run(app.state.store.roles_of_user, user["id"])
            waiting = await app.state.store.run(app.state.store.pending_requests_of_user, user["id"])
        request = (waiting or {}).get(boat["id"])
        return {"id": boat["id"], "name": boat["name"], "home_port": boat["home_port"], "description": boat["description"], "timezone": boat["timezone"],
                "status": boat["status"], "owner_count": boat["owner_count"], "crew_count": boat["crew_count"],
                "photo": {"version": int(boat["photo_updated"])} if boat["photo_updated"] else None,        # the picture is at /api/boats/{id}/photo?v=<version>
                "unallocated_percent": max(0.0, round(100.0 - boat["owner_share_total"], 6)),           # how much of the boat no owner holds yet: room for a new owner
                "my_role": (roles or {}).get(boat["id"]),
                "my_request": {"id": request["id"], "role": request["role"], "share_percent": request["share_percent"]} if request else None}

    async def visible_boat(boat_id: str, user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """An approved boat is public. One that is not is seen only by its members and the administrator; to anyone else it does not exist."""
        boat = await app.state.store.run(app.state.store.get_boat, boat_id)
        if boat and boat["status"] != "approved":
            if not (is_admin(user) or (user and await app.state.store.run(app.state.store.role_of, boat_id, user["id"]))):
                boat = None
        if not boat:
            raise HTTPException(status_code=404, detail="no such boat")
        return boat

    @app.get("/api/boats")
    async def list_boats(user: Optional[Dict[str, Any]] = Depends(optional_user)) -> List[Dict[str, Any]]:
        store = app.state.store
        boats = await store.run(store.approved_boats)
        roles = waiting = None
        if user:
            roles, waiting = await store.run(store.roles_of_user, user["id"]), await store.run(store.pending_requests_of_user, user["id"])
            seen = {b["id"] for b in boats}
            boats += [b for b in await store.run(store.boats_of_user, user["id"]) if b["id"] not in seen]       # the user's own boats that are not approved yet
        return [await describe(b, user, roles or {}, waiting or {}) for b in boats]

    @app.post("/api/boats", status_code=201, dependencies=[Depends(same_origin)])
    async def add_boat(body: BoatIn, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        limit(boats_added, user["id"], "boats")
        boat_id = await db(app.state.store.create_boat, user["id"], body.name, body.home_port, body.description, body.timezone, body.share_percent,
                           body.legal_owner.strip())
        boats_added.add(user["id"])
        queue(background, [a for a in app.state.admin_emails if a != user["email"]], emails.boat_waiting(body.name, user["name"], app.state.public_url))
        return {"id": boat_id}

    @app.get("/api/boats/{boat_id}")
    async def boat_page(boat_id: str, user: Optional[Dict[str, Any]] = Depends(optional_user)) -> Dict[str, Any]:
        boat = await visible_boat(boat_id, user)
        out = await describe(boat, user)
        if out["my_role"] or is_admin(user):
            out["members"] = await app.state.store.run(app.state.store.members, boat_id)         # who belongs, and the owners' shares, is for members only
            out["share_history"] = await app.state.store.run(app.state.store.share_history, boat_id)
        return out

    @app.patch("/api/boats/{boat_id}", dependencies=[Depends(same_origin)])
    async def edit_boat(boat_id: str, body: BoatEdit, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        """An owner or the administrator changes the boat's details (even before it is approved). Crew and strangers may not."""
        await owner_of(boat_id, user, "change the boat's details")
        await db(app.state.store.update_boat, boat_id, body.name, body.home_port, body.description, body.timezone, body.legal_owner.strip())
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/messages", dependencies=[Depends(same_origin)])
    async def message_the_crew(boat_id: str, body: MessageIn, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, int]:
        """A member emails everyone else on the boat (owners and crew alike; their trip-email opt-out is for notices, not for what a shipmate writes). It is sent from boatconnect's
        address with the sender's own address as Reply-To, so replies reach them, and their address goes only to people who reply."""
        boat = await visible_boat(boat_id, user)
        if not await app.state.store.run(app.state.store.role_of, boat_id, user["id"]):
            raise HTTPException(status_code=403, detail="only the people on a boat may message them")
        if not app.state.mailer.enabled:
            raise HTTPException(status_code=503, detail="email is not set up on this site, so messages cannot be sent")
        limit(messages_sent, user["id"], "messages")
        others = await app.state.store.run(app.state.store.boat_members_to_tell, boat_id, user["id"])
        if not others:
            raise HTTPException(status_code=409, detail="no one else is on this boat yet")
        queue(background, [m["email"] for m in others], emails.crew_message(user["name"], user["email"], boat["name"], body.subject, body.body, app.state.public_url, boat_id))
        messages_sent.add(user["id"])
        return {"sent": len(others)}

    @app.delete("/api/boats/{boat_id}", dependencies=[Depends(same_origin)])
    async def delete_boat(boat_id: str, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        """The administrator may delete any boat. An owner may delete theirs once no other owner is left on it (co-owners leave first, or the administrator does it): a boat
        with several owners is not one person's to wipe. Everything on it goes: members, trips, sign-ons, photo. Its members are told by email."""
        boat = await owner_of(boat_id, user, "delete the boat")
        if not is_admin(user) and boat["owner_count"] > 1:
            raise HTTPException(status_code=403, detail="a boat with other owners cannot be deleted by one of them; the other owners leave it first, or ask the administrator")
        members = await app.state.store.run(app.state.store.boat_members_to_tell, boat_id, user["id"])
        await db(app.state.store.delete_boat, boat_id)
        queue(background, [m["email"] for m in members], emails.boat_deleted(boat["name"], user["name"], app.state.public_url))
        return {"ok": True}

    @app.patch("/api/boats/{boat_id}/my-share", dependencies=[Depends(same_origin)])
    async def change_my_share(boat_id: str, body: ShareIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        """An owner changes their own share: lowering it makes room for another owner (who is then approved as usual); raising it only takes room nobody holds."""
        await visible_boat(boat_id, user)
        await db(app.state.store.set_share, boat_id, user["id"], body.share_percent)
        return {"ok": True}

    async def owner_of(boat_id: str, user: Dict[str, Any], what: str = "change the boat's photo") -> Dict[str, Any]:
        """The boat, if the user may change it: an owner of it, or the administrator."""
        boat = await visible_boat(boat_id, user)
        if not is_admin(user) and await app.state.store.run(app.state.store.role_of, boat_id, user["id"]) != "owner":
            raise HTTPException(status_code=403, detail=f"only an owner or the administrator may {what}")
        return boat

    @app.put("/api/boats/{boat_id}/photo", dependencies=[Depends(same_origin)])
    async def put_photo(boat_id: str, request: Request, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        """An owner sets the boat's photo: the request body is the image file. It is checked and re-encoded as a small JPEG before it is kept."""
        await owner_of(boat_id, user)
        limit(photos_sent, user["id"], "photo uploads")
        body = bytearray()
        async for chunk in request.stream():                                      # read with a ceiling, whatever the request claims about its size
            body += chunk
            if len(body) > MAX_PHOTO_BYTES:
                raise HTTPException(status_code=413, detail="that photo is too large; choose a smaller one")
        try:
            data = await asyncio.to_thread(photos.process_photo, bytes(body))
        except photos.PhotoError as error:
            raise HTTPException(status_code=422, detail=str(error))
        await db(app.state.store.set_photo, boat_id, data)
        photos_sent.add(user["id"])
        stored = await app.state.store.run(app.state.store.get_photo, boat_id)
        return {"version": int(stored["updated_at"])}

    @app.delete("/api/boats/{boat_id}/photo", dependencies=[Depends(same_origin)])
    async def delete_photo(boat_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user)
        await app.state.store.run(app.state.store.delete_photo, boat_id)
        return {"ok": True}

    # ---- the boat's workspace ------------------------------------------------------------------------------------------------------------------
    # Owners change these records; members (owners and crew) read them. The gallery is public, as the boat's photo is.

    @app.get("/api/boats/{boat_id}/inventory")
    async def list_inventory(boat_id: str, user: Dict[str, Any] = Depends(current_user)) -> List[Dict[str, Any]]:
        await member_of(boat_id, user)
        return await app.state.store.run(app.state.store.list_inventory, boat_id)

    @app.post("/api/boats/{boat_id}/inventory", status_code=201, dependencies=[Depends(same_origin)])
    async def add_inventory(boat_id: str, body: InventoryIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the inventory")
        item_id = await db(app.state.store.create_inventory_item, boat_id, user["id"], body.model_dump())
        return {"id": item_id}

    @app.put("/api/boats/{boat_id}/inventory/{item_id}", dependencies=[Depends(same_origin)])
    async def edit_inventory(boat_id: str, item_id: str, body: InventoryIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the inventory")
        await db(app.state.store.update_inventory_item, item_id, boat_id, user["id"], body.model_dump())
        return {"ok": True}

    @app.delete("/api/boats/{boat_id}/inventory/{item_id}", dependencies=[Depends(same_origin)])
    async def remove_inventory(boat_id: str, item_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the inventory")
        await db(app.state.store.delete_inventory_item, item_id, boat_id)
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/inventory/{item_id}/links", status_code=201, dependencies=[Depends(same_origin)])
    async def add_inventory_link(boat_id: str, item_id: str, body: LinkIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the inventory")
        link_id = await db(app.state.store.add_inventory_link, item_id, boat_id, body.label.strip(), body.url.strip())
        return {"id": link_id}

    @app.delete("/api/boats/{boat_id}/inventory/{item_id}/links/{link_id}", dependencies=[Depends(same_origin)])
    async def remove_inventory_link(boat_id: str, item_id: str, link_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the inventory")
        await db(app.state.store.delete_inventory_link, link_id, item_id, boat_id)
        return {"ok": True}

    @app.get("/api/boats/{boat_id}/checklists")
    async def list_checklists(boat_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        await member_of(boat_id, user)
        return await app.state.store.run(app.state.store.list_checklists, boat_id)

    @app.post("/api/boats/{boat_id}/checklists/templates", status_code=201, dependencies=[Depends(same_origin)])
    async def add_checklist_template(boat_id: str, body: ChecklistTemplateIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the checklists")
        template_id = await db(app.state.store.create_checklist_template, boat_id, user["id"], body.name, body.items)
        return {"id": template_id}

    @app.delete("/api/boats/{boat_id}/checklists/templates/{template_id}", dependencies=[Depends(same_origin)])
    async def remove_checklist_template(boat_id: str, template_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the checklists")
        await db(app.state.store.delete_checklist_template, template_id, boat_id)
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/checklists/runs", status_code=201, dependencies=[Depends(same_origin)])
    async def start_checklist(boat_id: str, body: ChecklistRunIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the checklists")
        run_id = await db(app.state.store.create_checklist_run, boat_id, user["id"], body.name, body.items, body.template_id, body.booking_id)
        return {"id": run_id}

    @app.put("/api/boats/{boat_id}/checklists/runs/{run_id}/items/{position}", dependencies=[Depends(same_origin)])
    async def tick_checklist_item(boat_id: str, run_id: str, position: int, body: TickIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await member_of(boat_id, user)                                             # crew tick off a pre-departure list too
        await db(app.state.store.set_checklist_item, run_id, boat_id, position, body.checked, user["id"])
        return {"ok": True}

    @app.delete("/api/boats/{boat_id}/checklists/runs/{run_id}", dependencies=[Depends(same_origin)])
    async def remove_checklist_run(boat_id: str, run_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the checklists")
        await db(app.state.store.delete_checklist_run, run_id, boat_id)
        return {"ok": True}

    @app.get("/api/boats/{boat_id}/maintenance")
    async def maintenance_log(boat_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        await member_of(boat_id, user)
        record = await app.state.store.run(app.state.store.maintenance, boat_id)
        hours = workspace.current_engine_hours([r["hours"] for r in record["readings"]], [e["engine_hours"] for e in record["entries"]])
        today = date.today()
        for schedule in record["schedules"]:
            schedule["due"] = workspace.due_status(schedule, hours, today)
        return {**record, "current_hours": hours, "today": today.isoformat()}

    @app.post("/api/boats/{boat_id}/maintenance/hours", status_code=201, dependencies=[Depends(same_origin)])
    async def add_engine_hours(boat_id: str, body: HoursIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the maintenance log")
        await db(app.state.store.add_hours_reading, boat_id, user["id"], body.date, body.hours)
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/maintenance/entries", status_code=201, dependencies=[Depends(same_origin)])
    async def add_maintenance(boat_id: str, body: MaintenanceIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the maintenance log")
        entry_id = await db(app.state.store.add_maintenance_entry, boat_id, user["id"], body.date, body.description,
                            body.engine_hours, body.cost_cents)
        return {"id": entry_id}

    @app.post("/api/boats/{boat_id}/maintenance/schedules", status_code=201, dependencies=[Depends(same_origin)])
    async def add_schedule(boat_id: str, body: ScheduleIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the maintenance log")
        record = await app.state.store.run(app.state.store.maintenance, boat_id)
        hours = workspace.current_engine_hours([r["hours"] for r in record["readings"]], [e["engine_hours"] for e in record["entries"]])
        schedule_id = await db(app.state.store.create_schedule, boat_id, user["id"], body.description, body.every_days, body.every_hours,
                               date.today().isoformat(), hours)
        return {"id": schedule_id}

    @app.delete("/api/boats/{boat_id}/maintenance/schedules/{schedule_id}", dependencies=[Depends(same_origin)])
    async def remove_schedule(boat_id: str, schedule_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the maintenance log")
        await db(app.state.store.delete_schedule, schedule_id, boat_id)
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/maintenance/schedules/{schedule_id}/done", status_code=201, dependencies=[Depends(same_origin)])
    async def complete_schedule(boat_id: str, schedule_id: str, body: CompleteIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the maintenance log")
        entry_id = await db(app.state.store.complete_schedule, schedule_id, boat_id, user["id"], body.date, body.engine_hours, body.cost_cents)
        return {"id": entry_id}

    @app.get("/api/boats/{boat_id}/gallery")
    async def list_gallery(boat_id: str, user: Optional[Dict[str, Any]] = Depends(optional_user)) -> List[Dict[str, Any]]:
        await visible_boat(boat_id, user)                                          # the gallery is public, as the boat is
        return await app.state.store.run(app.state.store.list_gallery, boat_id)

    @app.post("/api/boats/{boat_id}/gallery", status_code=201, dependencies=[Depends(same_origin)])
    async def add_gallery_photo(boat_id: str, request: Request, caption: str = Query(default="", max_length=300),
                                user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the gallery")
        limit(photos_sent, user["id"], "photo uploads")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_PHOTO_BYTES:
                raise HTTPException(status_code=413, detail="that photo is too large; choose a smaller one")
        try:
            data = await asyncio.to_thread(photos.process_photo, bytes(body))
        except photos.PhotoError as error:
            raise HTTPException(status_code=422, detail=str(error))
        photo_id = await db(app.state.store.add_gallery_photo, boat_id, user["id"], data, caption)
        photos_sent.add(user["id"])
        return {"id": photo_id}

    @app.get("/api/boats/{boat_id}/gallery/{photo_id}")
    async def gallery_image(boat_id: str, photo_id: str, request: Request, user: Optional[Dict[str, Any]] = Depends(optional_user)) -> Response:
        await visible_boat(boat_id, user)
        data = await app.state.store.run(app.state.store.gallery_image, boat_id, photo_id)
        if data is None:
            raise HTTPException(status_code=404, detail="no such photo")
        etag = f'"{photo_id}"'                                                     # a photo is never changed in place, only replaced
        headers = {"ETag": etag, "Cache-Control": "public, max-age=3600"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=data, media_type="image/jpeg", headers=headers)

    @app.put("/api/boats/{boat_id}/gallery/{photo_id}", dependencies=[Depends(same_origin)])
    async def edit_gallery_caption(boat_id: str, photo_id: str, body: CaptionIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the gallery")
        await db(app.state.store.update_gallery_caption, photo_id, boat_id, body.caption.strip())
        return {"ok": True}

    @app.delete("/api/boats/{boat_id}/gallery/{photo_id}", dependencies=[Depends(same_origin)])
    async def remove_gallery_photo(boat_id: str, photo_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the gallery")
        await db(app.state.store.delete_gallery_photo, photo_id, boat_id)
        return {"ok": True}

    @app.get("/api/boats/{boat_id}/costs")
    async def list_costs(boat_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        await member_of(boat_id, user)
        costs = await app.state.store.run(app.state.store.list_costs, boat_id)
        members = await app.state.store.run(app.state.store.members, boat_id)
        names = {m["user_id"]: m["name"] for m in members}
        lines = await app.state.store.run(app.state.store.ledger_lines, boat_id)
        label = await app.state.store.run(app.state.store.company_account, boat_id)
        return {"costs": costs, "balances": ledger.capital_balances(lines, names), "company_account": label}

    def _period(start: Optional[str], end: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        for value in (start, end):
            if value is not None:
                try:
                    date.fromisoformat(value)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail="dates must be YYYY-MM-DD") from exc
        return start, end

    @app.get("/api/boats/{boat_id}/ledger")
    async def get_ledger(boat_id: str, start: Optional[str] = Query(default=None), end: Optional[str] = Query(default=None),
                         user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        """Owners only. Spending by category for the period; each member's capital balance as of `end`; the journal."""
        await owner_of(boat_id, user, "see the ledger")
        start, end = _period(start, end)
        lines = await app.state.store.run(app.state.store.ledger_lines, boat_id)
        members = await app.state.store.run(app.state.store.members, boat_id)
        names = {m["user_id"]: m["name"] for m in members}
        period = ledger.within(lines, start, end)
        reversed_by = {l["adjusts"]: {"reversed_by": l["created_by_name"], "reversed_at": l["created_at"], "reason": l["reason"]}
                       for l in lines if l["adjusts"]}
        accounts = [r for r in ledger.account_balances(period, names) if r["kind"] in ("expense", "allocation")]
        as_of_end = ledger.within(lines, None, end)
        # Every owner appears, even with nothing posted yet; crew have no capital account.
        owners = [m for m in members if m["role"] == "owner"]
        posted = {c["user_id"]: c["balance_cents"] for c in ledger.capital_balances(as_of_end, names)}
        capital = sorted(({"user_id": m["user_id"], "name": m["name"], "balance_cents": posted.get(m["user_id"], 0)} for m in owners),
                         key=lambda row: (-row["balance_cents"], row["name"].lower()))
        by_kind = {r["name"]: r["balance_cents"] for r in ledger.account_balances(as_of_end, names) if r["kind"] == "bank"}
        label = await app.state.store.run(app.state.store.company_account, boat_id)
        journal = ledger.journal(period, names)
        for entry in journal:
            if entry["source_id"] in reversed_by:
                entry["reversal"] = reversed_by[entry["source_id"]]
        return {"start": start, "end": end, "accounts": accounts, "capital": capital, "journal": journal,
                "company_account": label, "bank_balance_cents": by_kind.get("Company bank account", 0),
                "boat_value_cents": by_kind.get("Boat", 0), "check": ledger.balance_check(as_of_end)}

    @app.post("/api/boats/{boat_id}/ledger/{source_id}/reverse", status_code=201, dependencies=[Depends(same_origin)])
    async def reverse_entry(boat_id: str, source_id: str, body: ReversalIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        """Adjust a journal entry. The reversal is flagged with who did it, when and why; the original stays in the journal."""
        await owner_of(boat_id, user, "adjust the ledger")
        reversal_id = await db(app.state.store.reverse_entry, boat_id, user["id"], source_id, body.reason)
        return {"id": reversal_id}

    @app.get("/api/boats/{boat_id}/ledger.csv")
    async def export_ledger(boat_id: str, start: Optional[str] = Query(default=None), end: Optional[str] = Query(default=None),
                            user: Dict[str, Any] = Depends(current_user)) -> Response:
        await owner_of(boat_id, user, "export the ledger")
        start, end = _period(start, end)
        lines = await app.state.store.run(app.state.store.ledger_lines, boat_id)
        members = await app.state.store.run(app.state.store.members, boat_id)
        names = {m["user_id"]: m["name"] for m in members}
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["date", "entry", "kind", "memo", "account", "debit", "credit"])
        for entry in ledger.journal(ledger.within(lines, start, end), names):
            for l in entry["lines"]:
                writer.writerow([entry["date"], entry["source_id"], entry["kind"], ledger.csv_safe(entry["memo"]), l["account_name"],
                                 ledger.dollars(l["debit_cents"]), ledger.dollars(l["credit_cents"])])
        name = f"ledger-{start or 'start'}-to-{end or 'today'}.csv"
        return Response(content=out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/api/boats/{boat_id}/settlements", status_code=201, dependencies=[Depends(same_origin)])
    async def add_settlement(boat_id: str, body: SettlementIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "record a settlement")
        settlement_id = await db(app.state.store.add_settlement, boat_id, user["id"], body.date, body.memo, body.amount_cents,
                                 body.from_user, body.to_user)
        return {"id": settlement_id}

    @app.post("/api/boats/{boat_id}/costs", status_code=201, dependencies=[Depends(same_origin)])
    async def add_cost(boat_id: str, body: CostIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "change the costs")
        if body.paid_by_company == (body.paid_by is not None):
            raise HTTPException(status_code=409, detail="a cost is paid either by an owner or from the company account, not both")
        cost_id = await db(app.state.store.add_cost, boat_id, user["id"], body.date, body.description, body.category,
                           body.amount_cents, body.paid_by, body.paid_by_company)
        return {"id": cost_id}

    @app.put("/api/boats/{boat_id}/company-account", dependencies=[Depends(same_origin)])
    async def set_company_account(boat_id: str, body: CompanyAccountIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "set up the company bank account")
        await db(app.state.store.set_company_account, boat_id, user["id"], body.label)
        return {"ok": True}

    @app.post("/api/boats/{boat_id}/boat-value", status_code=201, dependencies=[Depends(same_origin)])
    async def add_boat_value(boat_id: str, body: BoatValueIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "record the boat's value")
        value_id = await db(app.state.store.add_boat_value, boat_id, user["id"], body.date, body.memo, body.amount_cents, body.member)
        return {"id": value_id}

    @app.post("/api/boats/{boat_id}/contributions", status_code=201, dependencies=[Depends(same_origin)])
    async def add_contribution(boat_id: str, body: ContributionIn, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        await owner_of(boat_id, user, "record a payment into the company")
        contribution_id = await db(app.state.store.add_contribution, boat_id, user["id"], body.date, body.memo, body.amount_cents, body.member)
        return {"id": contribution_id}

    @app.delete("/api/boats/{boat_id}/costs/{cost_id}", dependencies=[Depends(same_origin)])
    async def remove_cost(boat_id: str, cost_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        await owner_of(boat_id, user, "change the costs")
        await db(app.state.store.delete_cost, cost_id, boat_id, user["id"])
        return {"ok": True}

    @app.get("/api/boats/{boat_id}/photo")
    async def get_photo(boat_id: str, request: Request, user: Optional[Dict[str, Any]] = Depends(optional_user)) -> Response:
        """The photo of an approved boat is public (the boat list shows it); a boat that is not approved shows its photo only to its members and the administrator."""
        await visible_boat(boat_id, user)
        photo = await app.state.store.run(app.state.store.get_photo, boat_id)
        if photo is None:
            raise HTTPException(status_code=404, detail="no photo")
        etag = f'"{int(photo["updated_at"])}-{len(photo["data"])}"'
        headers = {"ETag": etag, "Cache-Control": "public, max-age=3600"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=photo["data"], media_type="image/jpeg", headers=headers)

    @app.post("/api/boats/{boat_id}/join-requests", status_code=201, dependencies=[Depends(same_origin)])
    async def join(boat_id: str, body: JoinIn, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        limit(requests_made, user["id"], "requests")
        boat = await visible_boat(boat_id, user)
        request_id = await db(app.state.store.request_join, boat_id, user["id"], body.role, body.share_percent, body.message.strip())
        requests_made.add(user["id"])
        if body.role == "owner":
            deciders = list(app.state.admin_emails)                                  # a new owner is the administrator's to approve
        else:
            deciders = [o["email"] for o in await app.state.store.run(app.state.store.boat_owners, boat_id)]       # a new crew member, the owners'
        queue(background, [a for a in deciders if a != user["email"]], emails.join_request(user["name"], boat["name"], body.role, body.share_percent, body.message.strip(), app.state.public_url))
        return {"id": request_id}

    @app.delete("/api/boats/{boat_id}/members/{member_id}", dependencies=[Depends(same_origin)])
    async def remove_member(boat_id: str, member_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        """A member may leave. An owner may remove crew. An owner leaves only by their own choice: another owner cannot remove them, only the administrator can."""
        await visible_boat(boat_id, user)
        if member_id != user["id"] and not is_admin(user):
            mine = await app.state.store.run(app.state.store.role_of, boat_id, user["id"])
            theirs = await app.state.store.run(app.state.store.role_of, boat_id, member_id)
            if not (mine == "owner" and theirs == "crew"):
                raise HTTPException(status_code=403, detail="an owner may remove crew; an owner leaves only by their own choice, or the administrator removes them")
        await db(app.state.store.remove_member, boat_id, member_id)
        return {"ok": True}

    # ---- decisions: the administrator's and the owners' ---------------------------------------------------------------------------------------------------------

    @app.get("/api/inbox")
    async def inbox(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, Any]:
        """What waits for this person to decide: for the administrator, new boats and every request; for an owner, the crew requests for their boats."""
        store = app.state.store
        if is_admin(user):
            boats = [{"id": b["id"], "name": b["name"], "home_port": b["home_port"], "description": b["description"], "timezone": b["timezone"]} for b in await store.run(store.pending_boats)]
            requests = await store.run(store.pending_requests)
        else:
            roles = await store.run(store.roles_of_user, user["id"])
            boats, requests = [], await store.run(store.pending_requests, [b for b, r in roles.items() if r == "owner"], "crew")
        return {"boats": boats, "requests": requests}

    @app.post("/api/boats/{boat_id}/decision", dependencies=[Depends(same_origin)])
    async def decide_boat(boat_id: str, body: Decision, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        if not is_admin(user):
            raise HTTPException(status_code=403, detail="only the administrator approves boats")
        await db(app.state.store.decide_boat, boat_id, body.approve)
        boat = await app.state.store.run(app.state.store.get_boat, boat_id)
        maker = await app.state.store.run(app.state.store.user_by_id, boat["created_by"]) if boat else None
        if maker and maker["id"] != user["id"]:
            queue(background, [maker["email"]], emails.boat_decision(boat["name"], body.approve, app.state.public_url, boat_id))
        return {"ok": True}

    @app.post("/api/join-requests/{request_id}/decision", dependencies=[Depends(same_origin)])
    async def decide_request(request_id: str, body: Decision, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        store = app.state.store
        req = await store.run(store.get_request, request_id)
        if not req:
            raise HTTPException(status_code=404, detail="no such request")
        if req["role"] == "owner":
            allowed = is_admin(user)                                                 # a new owner is the administrator's to approve
        else:
            allowed = is_admin(user) or await store.run(store.role_of, req["boat_id"], user["id"]) == "owner"
        if not allowed:
            raise HTTPException(status_code=403, detail="you may not decide this request")
        await db(store.decide_request, request_id, user["id"], body.approve)
        asker = await store.run(store.user_by_id, req["user_id"])
        if asker and asker["id"] != user["id"]:
            queue(background, [asker["email"]], emails.request_decision(req["boat_name"], req["role"], body.approve, app.state.public_url, req["boat_id"]))
        return {"ok": True}

    # ---- the calendar ------------------------------------------------------------------------------------------------------------------------------------------

    async def member_of(boat_id: str, user: Dict[str, Any]) -> str:
        boat = await visible_boat(boat_id, user)
        role = await app.state.store.run(app.state.store.role_of, boat_id, user["id"])
        if not role and not is_admin(user):
            raise HTTPException(status_code=403, detail="the calendar is for the boat's members")
        if boat["status"] != "approved":
            raise HTTPException(status_code=409, detail="this boat is waiting for approval")
        return role or "admin"

    def booking_json(b: Dict[str, Any], user: Dict[str, Any], role: str) -> Dict[str, Any]:
        mine = any(a["user_id"] == user["id"] for a in b["aboard"])
        return {"id": b["id"], "title": b["title"], "start": b["start_utc"], "end": b["end_utc"], "capacity": b["capacity"], "notes": b["notes"],
                "created_by": b["created_by"], "created_by_name": b["created_by_name"], "aboard": b["aboard"], "i_am_aboard": mine,
                "can_edit": b["created_by"] == user["id"] or role in ("owner", "admin")}

    @app.get("/api/boats/{boat_id}/bookings")
    async def bookings(boat_id: str, start: float = Query(), end: float = Query(), user: Dict[str, Any] = Depends(current_user)) -> List[Dict[str, Any]]:
        role = await member_of(boat_id, user)
        if not 0 < end - start <= MAX_CALENDAR_SPAN_SECONDS:
            raise HTTPException(status_code=422, detail="ask for at most 100 days at a time")
        rows = await app.state.store.run(app.state.store.bookings_between, boat_id, start, end)
        return [booking_json(b, user, role) for b in rows]

    @app.post("/api/boats/{boat_id}/bookings", status_code=201, dependencies=[Depends(same_origin)])
    async def book(boat_id: str, body: BookingIn, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        role = await member_of(boat_id, user)
        if role != "owner":
            raise HTTPException(status_code=403, detail="only an owner books the boat; crew sign on to an owner's trip")
        limit(bookings_made, user["id"], "bookings")
        booking_id = await db(app.state.store.create_booking, boat_id, user["id"], body.title, body.start, body.end, body.capacity, body.notes.strip())
        bookings_made.add(user["id"])
        await trip_mail(background, "booked", user, boat_id, body.title, body.start, body.end)
        return {"id": booking_id}

    async def trip_mail(background: BackgroundTasks, kind: str, actor: Dict[str, Any], boat_id: str, title: str, start: float, end: float) -> None:
        """Tell the other members who want to hear about trips that this one was booked, changed or cancelled; each gets a mail with their own unsubscribe link."""
        if not app.state.mailer.enabled:
            return
        store, base = app.state.store, app.state.public_url
        boat = await store.run(store.get_boat, boat_id)
        span = emails.when(start, end, boat["timezone"])
        for r in await store.run(store.trip_recipients, boat_id, actor["id"]):
            queue(background, [r["email"]], emails.trip_notice(kind, actor["name"], boat["name"], title, span, base, boat_id,
                                                               f"{base}/api/unsubscribe/{r['mail_token']}", f"{base}/unsubscribe?token={r['mail_token']}"))

    async def booking_for(booking_id: str, user: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        booking = await app.state.store.run(app.state.store.get_booking, booking_id)
        if not booking:
            raise HTTPException(status_code=404, detail="no such booking")
        return booking, await member_of(booking["boat_id"], user)

    @app.patch("/api/bookings/{booking_id}", dependencies=[Depends(same_origin)])
    async def change_booking(booking_id: str, body: BookingIn, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        booking, role = await booking_for(booking_id, user)
        if booking["created_by"] != user["id"] and role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="only the person who made it, or an owner, may change this booking")
        await db(app.state.store.update_booking, booking_id, body.title, body.start, body.end, body.capacity, body.notes.strip())
        if (booking["title"], booking["start_utc"], booking["end_utc"]) != (body.title, body.start, body.end):            # a change to the notes or the limit alone is not worth an email
            await trip_mail(background, "changed", user, booking["boat_id"], body.title, body.start, body.end)
        return {"ok": True}

    @app.delete("/api/bookings/{booking_id}", dependencies=[Depends(same_origin)])
    async def cancel_booking(booking_id: str, background: BackgroundTasks, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        booking, role = await booking_for(booking_id, user)
        if booking["created_by"] != user["id"] and role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="only the person who made it, or an owner, may cancel this booking")
        await app.state.store.run(app.state.store.delete_booking, booking_id)
        await trip_mail(background, "cancelled", user, booking["boat_id"], booking["title"], booking["start_utc"], booking["end_utc"])
        return {"ok": True}

    @app.post("/api/bookings/{booking_id}/signon", dependencies=[Depends(same_origin)])
    async def sign_on(booking_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        booking, role = await booking_for(booking_id, user)
        if role == "admin":
            raise HTTPException(status_code=403, detail="only the boat's owners and crew sign on to trips")
        await db(app.state.store.sign_on, booking_id, user["id"])
        return {"ok": True}

    @app.delete("/api/bookings/{booking_id}/signon/{member_id}", dependencies=[Depends(same_origin)])
    async def sign_off(booking_id: str, member_id: str, user: Dict[str, Any] = Depends(current_user)) -> Dict[str, bool]:
        booking, role = await booking_for(booking_id, user)
        if member_id != user["id"] and booking["created_by"] != user["id"] and role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="you may sign yourself off; the trip's maker or an owner may sign others off")
        await db(app.state.store.sign_off, booking_id, member_id)
        return {"ok": True}

    # ---- the private calendar feed ----------------------------------------------------------------------------------------------------------------------------

    FEED_PAST_SECONDS = 30 * 24 * 3600
    FEED_FUTURE_SECONDS = 400 * 24 * 3600

    @app.get("/api/calendar-feed")
    async def calendar_feed_link(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        """The path of this person's private feed (made on first use). A calendar app cannot log in, so the secret is in the address."""
        token = await app.state.store.run(app.state.store.feed_token, user["id"])
        return {"path": f"/api/calendar/{token}.ics"}

    @app.post("/api/calendar-feed/reset", dependencies=[Depends(same_origin)])
    async def calendar_feed_reset(user: Dict[str, Any] = Depends(current_user)) -> Dict[str, str]:
        token = await app.state.store.run(app.state.store.reset_feed_token, user["id"])
        return {"path": f"/api/calendar/{token}.ics"}

    @app.get("/api/calendar/{filename}")
    async def calendar_feed(filename: str, request: Request) -> PlainTextResponse:
        """The feed itself: the trips of every boat the person belongs to, as an .ics file. No login; the secret in the address is the proof."""
        where = address(request)
        if feed_misses.blocked(where):
            raise HTTPException(status_code=429, detail="too many wrong addresses", headers={"Retry-After": str(feed_misses.retry_after(where))})
        token = filename[:-4] if filename.endswith(".ics") else ""
        user = await app.state.store.run(app.state.store.user_for_feed, token) if 20 <= len(token) <= 100 else None
        if user is None:
            feed_misses.add(where)
            raise HTTPException(status_code=404, detail="no such calendar")
        now = time.time()
        trips = await app.state.store.run(app.state.store.feed_trips, user["id"], now - FEED_PAST_SECONDS, now + FEED_FUTURE_SECONDS)
        base = f"{request.url.scheme}://{request.headers.get('host', 'boatconnect.org')}"
        return PlainTextResponse(ical.build_calendar(trips, base), media_type="text/calendar; charset=utf-8",
                                 headers={"Cache-Control": "private, max-age=600", "Content-Disposition": 'inline; filename="boatconnect.ics"'})

    @app.get("/api/healthz")
    async def healthz() -> Dict[str, bool]:
        return {"ok": True}

    if WEB_DIST.is_dir():                         # the built frontend, when there is one
        app.mount("/", WebFiles(directory=WEB_DIST, html=True), name="web")
    return app


app = create_app()
