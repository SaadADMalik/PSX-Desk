"""Who is signed in: users, passwords, and the two tokens a browser holds.

    sign-up / login ──► users (argon2id hash) ──► access JWT (15 min) + refresh token (14 d)
    every request   ──► access JWT, checked here without touching the database
    access expired  ──► POST /api/auth/refresh: the refresh token is swapped for a new pair

* The access token is a JWT (HS256, signed with DASHBOARD_SESSION_SECRET): user id,
  account, email, name, expiry. Verifying it is a signature check, so the many reads a
  screen makes cost no database round trip. It cannot be revoked, so it lives 15 minutes.
* The refresh token is random, stored only as a SHA-256 hash, and rotated on every use:
  each refresh marks it used and issues a new one in the same *family*. Presenting a used
  token again means it was copied, so the whole family is revoked and the thief and the
  user are both signed out. Signing out revokes the family too.
* Both are HttpOnly, SameSite=Strict cookies, so page scripts never see them; the refresh
  cookie is sent only to /api/auth. Every write also needs the X-Desk-Request header
  (CSRF), checked in main.

Passwords: argon2id; an unknown email costs the same as a wrong password, so timing does
not reveal who has an account.

One-time codes, sent by email (mail.py):

    sign up             ──► "verify" code ──► email confirmed, signed in
    sign in, new device ──► "login" code  ──► signed in; this device is trusted 30 days
    forgot password     ──► "reset" code  ──► new password, every session ended

A code is six digits, lives 10 minutes, allows 5 tries, and a new one replaces the old.
Only an HMAC of it is stored. A trusted device is a signed cookie, void once the password
changes. Addresses under reserved names (.local, .test, ...) cannot receive mail: sign-up
refuses them, and the demo accounts that have one skip codes.
"""

import hashlib
import hmac
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import asyncpg
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

ACCESS_S = 15 * 60
REFRESH_S = 14 * 24 * 3600
RACE_GRACE_S = 30  # two tabs refreshing at once: the loser retries, nobody is signed out
ISSUER, AUDIENCE = "psx-desk", "psx-desk-app"
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
MIN_PASSWORD = 10
CODE_TTL_S = 10 * 60
CODE_RESEND_S = 60  # one code per minute per purpose
CODE_HOURLY = 5  # and five an hour: a mailbox cannot be flooded through us
CODE_MAX_TRIES = 5  # a million codes, five guesses: one chance in 200,000
DEVICE_S = 30 * 24 * 3600
DEVICE_AUDIENCE = "psx-desk-device"
PURPOSES = ("verify", "login", "reset")
# RFC 2606 / 6761 reserved names: nothing under them receives mail.
UNDELIVERABLE_TLDS = {"local", "localhost", "test", "example", "invalid"}

_ph = PasswordHasher()  # argon2id, library defaults (RFC 9106 low-memory profile)
_DUMMY_HASH = _ph.hash(secrets.token_urlsafe(16))


@dataclass(frozen=True)
class User:
    id: str
    email: str
    name: str
    account: str


class EmailTaken(Exception):
    pass


class RefreshRaced(Exception):
    """This token was swapped moments ago by another tab; retry with the new cookie."""


class CodeTooSoon(Exception):
    """A code for this purpose was sent moments ago (or too many this hour)."""

    def __init__(self, wait_s: int) -> None:
        super().__init__(f"wait {wait_s} s")
        self.wait_s = wait_s


@dataclass(frozen=True)
class Account:
    """What the user store knows beyond who someone is."""
    user: User
    verified: bool
    alert_emails: bool
    password_changed_at: datetime | None


def deliverable(email: str) -> bool:
    """Whether mail to this address can arrive at all."""
    return email.rsplit(".", 1)[-1].lower() not in UNDELIVERABLE_TLDS


def new_code() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def normalise_code(code: str) -> str | None:
    """'123 456' and '123-456' are fine; anything but six digits is not a code."""
    c = re.sub(r"[\s-]", "", code)
    return c if re.fullmatch(r"\d{6}", c) else None


def _code_hash(pepper: str, user_id: str, purpose: str, code: str) -> bytes:
    return hmac.new(pepper.encode(), f"{user_id}:{purpose}:{code}".encode(),
                    hashlib.sha256).digest()


# ---------------------------------------------------------------- access tokens


def issue_access(secret: str, user: User, now: float | None = None) -> str:
    t = int(now if now is not None else time.time())
    return jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": user.id, "acc": user.account,
                       "email": user.email, "name": user.name, "iat": t,
                       "exp": t + ACCESS_S, "jti": uuid.uuid4().hex}, secret, algorithm="HS256")


def read_access(secret: str, token: str | None) -> User | None:
    if not token:
        return None
    try:
        c = jwt.decode(token, secret, algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER,
                       options={"require": ["exp", "iat", "sub", "acc"]})
    except jwt.PyJWTError:
        return None
    return User(id=c["sub"], email=c.get("email", ""), name=c.get("name", ""),
                account=c["acc"])


def _password_stamp(account: "Account") -> str:
    changed = account.password_changed_at
    return changed.isoformat() if changed else ""


def issue_device(secret: str, account: "Account", now: float | None = None) -> str:
    """This browser has passed a code for this user: skip the sign-in code for 30 days.
    It names the password it was issued under (to the microsecond), so a password change
    voids it, even one made in the same second."""
    t = int(now if now is not None else time.time())
    return jwt.encode({"iss": ISSUER, "aud": DEVICE_AUDIENCE, "sub": account.user.id,
                       "pwd": _password_stamp(account), "iat": t, "exp": t + DEVICE_S},
                      secret, algorithm="HS256")


def trusted_device(secret: str, token: str | None, account: "Account") -> bool:
    """A device cookie for this user, issued under their current password."""
    if not token:
        return False
    try:
        c = jwt.decode(token, secret, algorithms=["HS256"], audience=DEVICE_AUDIENCE,
                       issuer=ISSUER, options={"require": ["exp", "iat", "sub", "pwd"]})
    except jwt.PyJWTError:
        return False
    return c["sub"] == account.user.id and c["pwd"] == _password_stamp(account)


# ---------------------------------------------------------------- the user store


def _hash_token(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


def _user(row) -> User:
    return User(id=str(row["id"]), email=row["email"], name=row["name"], account=row["account"])


def new_account_key() -> str:
    return f"u_{secrets.token_hex(6)}"


class UserStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "UserStore":
        return cls(await asyncpg.create_pool(dsn, min_size=1, max_size=4))

    async def close(self) -> None:
        await self.pool.close()

    async def create_user(self, email: str, name: str, password: str,
                          account: str | None = None, verified: bool = False) -> User:
        try:
            row = await self.pool.fetchrow(
                "INSERT INTO users (email, name, password_hash, account, email_verified_at) "
                "VALUES ($1, $2, $3, $4, CASE WHEN $5 THEN now() END) "
                "RETURNING id, email, name, account",
                email.lower(), name, _ph.hash(password), account or new_account_key(),
                verified)
        except asyncpg.UniqueViolationError as e:
            raise EmailTaken(email) from e
        return _user(row)

    async def authenticate(self, email: str, password: str) -> User | None:
        row = await self.pool.fetchrow(
            "SELECT id, email, name, account, password_hash, disabled_at FROM users "
            "WHERE email = $1", email.lower())
        try:
            _ph.verify(row["password_hash"] if row else _DUMMY_HASH, password)
        except (VerificationError, InvalidHashError):
            return None
        if row is None or row["disabled_at"] is not None:
            return None
        if _ph.check_needs_rehash(row["password_hash"]):
            await self.pool.execute("UPDATE users SET password_hash = $2 WHERE id = $1",
                                    row["id"], _ph.hash(password))
        await self.pool.execute("UPDATE users SET last_login_at = now() WHERE id = $1",
                                row["id"])
        return _user(row)

    async def ensure_operator(self, email: str, password: str, account: str = "operator",
                              name: str = "Operator") -> User:
        """The operator account, whose password is DASHBOARD_PASSWORD in .env (the source
        of truth: change it there and restart)."""
        row = await self.pool.fetchrow(
            "SELECT id, email, name, account, password_hash FROM users WHERE account = $1",
            account)
        if row is None:  # the operator's address need not receive mail: nothing to confirm
            return await self.create_user(email, name, password, account=account,
                                          verified=True)
        try:
            _ph.verify(row["password_hash"], password)
        except (VerificationError, InvalidHashError):
            await self.pool.execute("UPDATE users SET password_hash = $2 WHERE id = $1",
                                    row["id"], _ph.hash(password))
        return _user(row)

    async def account(self, *, user_id: str | None = None, email: str | None = None,
                      account: str | None = None) -> Account | None:
        """One active user, found by id, email or demo-account key."""
        if user_id:
            col, val = "id", uuid.UUID(user_id)
        elif email:
            col, val = "email", email.lower()
        else:
            col, val = "account", account
        row = await self.pool.fetchrow(
            "SELECT id, email, name, account, email_verified_at, alert_emails, "
            f"password_changed_at FROM users WHERE {col} = $1 AND disabled_at IS NULL", val)
        if row is None:
            return None
        return Account(user=_user(row), verified=row["email_verified_at"] is not None,
                       alert_emails=row["alert_emails"],
                       password_changed_at=row["password_changed_at"])

    async def set_alert_emails(self, user_id: str, on: bool) -> None:
        await self.pool.execute("UPDATE users SET alert_emails = $2 WHERE id = $1",
                                uuid.UUID(user_id), on)

    async def mark_verified(self, user_id: str) -> None:
        await self.pool.execute("UPDATE users SET email_verified_at = coalesce("
                                "email_verified_at, now()) WHERE id = $1", uuid.UUID(user_id))

    async def set_password(self, user_id: str, password: str) -> None:
        """A new password ends every session of this user, on every device, and voids
        their trusted devices. Receiving the reset code also proved the email."""
        uid = uuid.UUID(user_id)
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "UPDATE users SET password_hash = $2, password_changed_at = now(), "
                "email_verified_at = coalesce(email_verified_at, now()) WHERE id = $1",
                uid, _ph.hash(password))
            await conn.execute("UPDATE sessions SET revoked_at = now() "
                               "WHERE user_id = $1 AND revoked_at IS NULL", uid)

    # ------------------------------------------------------------ one-time codes

    async def issue_code(self, user_id: str, purpose: str, pepper: str) -> str:
        """A fresh code; any earlier unused one for the same purpose stops working.
        Raises CodeTooSoon inside the resend window or past the hourly cap."""
        if purpose not in PURPOSES:
            raise ValueError(purpose)
        uid, now = uuid.UUID(user_id), datetime.now(UTC)
        async with self.pool.acquire() as conn, conn.transaction():
            # one at a time per user, so two quick clicks cannot both pass the checks
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('codes:' || $1))",
                               user_id)
            recent = await conn.fetch(
                "SELECT created_at FROM email_codes WHERE user_id = $1 AND purpose = $2 "
                "AND created_at > $3 ORDER BY created_at DESC", uid, purpose,
                now - timedelta(hours=1))
            if recent:
                since = (now - recent[0]["created_at"]).total_seconds()
                if since < CODE_RESEND_S:
                    raise CodeTooSoon(int(CODE_RESEND_S - since) + 1)
                if len(recent) >= CODE_HOURLY:
                    free_at = recent[CODE_HOURLY - 1]["created_at"] + timedelta(hours=1)
                    raise CodeTooSoon(int((free_at - now).total_seconds()) + 1)
            await conn.execute("UPDATE email_codes SET used_at = $3 WHERE user_id = $1 "
                               "AND purpose = $2 AND used_at IS NULL", uid, purpose, now)
            code = new_code()
            await conn.execute(
                "INSERT INTO email_codes (user_id, purpose, code_hash, expires_at) "
                "VALUES ($1, $2, $3, $4)", uid, purpose,
                _code_hash(pepper, user_id, purpose, code), now + timedelta(seconds=CODE_TTL_S))
        return code

    async def has_open_code(self, user_id: str, purpose: str) -> bool:
        """Whether a flow is under way: a code was sent and can still be used."""
        return bool(await self.pool.fetchval(
            "SELECT true FROM email_codes WHERE user_id = $1 AND purpose = $2 "
            "AND used_at IS NULL AND expires_at > now() AND attempts < $3 LIMIT 1",
            uuid.UUID(user_id), purpose, CODE_MAX_TRIES))

    async def check_code(self, user_id: str, purpose: str, code: str, pepper: str) -> bool:
        """True once, for the latest live code. Every try counts, right or wrong."""
        digits = normalise_code(code)
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT id, code_hash, attempts FROM email_codes WHERE user_id = $1 "
                "AND purpose = $2 AND used_at IS NULL AND expires_at > now() "
                "ORDER BY created_at DESC LIMIT 1 FOR UPDATE", uuid.UUID(user_id), purpose)
            if row is None or row["attempts"] >= CODE_MAX_TRIES:
                return False
            ok = digits is not None and hmac.compare_digest(
                bytes(row["code_hash"]), _code_hash(pepper, user_id, purpose, digits))
            await conn.execute(
                "UPDATE email_codes SET attempts = attempts + 1, "
                "used_at = CASE WHEN $2 THEN now() END WHERE id = $1", row["id"], ok)
            return ok

    async def user(self, user_id: str) -> User | None:
        row = await self.pool.fetchrow(
            "SELECT id, email, name, account FROM users WHERE id = $1 AND disabled_at IS NULL",
            uuid.UUID(user_id))
        return _user(row) if row else None

    # ------------------------------------------------------------ refresh tokens

    async def start_session(self, user: User, user_agent: str = "") -> str:
        raw = secrets.token_urlsafe(32)
        await self.pool.execute(
            "INSERT INTO sessions (user_id, family, token_hash, expires_at, user_agent) "
            "VALUES ($1, $2, $3, $4, $5)", uuid.UUID(user.id), uuid.uuid4(), _hash_token(raw),
            datetime.now(UTC) + timedelta(seconds=REFRESH_S), user_agent[:200])
        return raw

    async def rotate(self, raw: str, user_agent: str = "") -> tuple[User, str] | None:
        """Swap a refresh token for a new one. None: sign in again. Raises RefreshRaced
        when another tab swapped this token seconds ago."""
        now = datetime.now(UTC)
        async with self.pool.acquire() as conn, conn.transaction():
            s = await conn.fetchrow(
                "SELECT id, user_id, family, expires_at, used_at, revoked_at FROM sessions "
                "WHERE token_hash = $1 FOR UPDATE", _hash_token(raw))
            if s is None or s["revoked_at"] is not None or s["expires_at"] < now:
                return None
            if s["used_at"] is not None:
                if (now - s["used_at"]).total_seconds() < RACE_GRACE_S:
                    raise RefreshRaced()
                # Reuse of a spent token: it was copied. End this sign-in everywhere.
                await conn.execute("UPDATE sessions SET revoked_at = $2 "
                                   "WHERE family = $1 AND revoked_at IS NULL", s["family"], now)
                return None
            row = await conn.fetchrow(
                "SELECT id, email, name, account FROM users WHERE id = $1 "
                "AND disabled_at IS NULL", s["user_id"])
            if row is None:
                return None
            await conn.execute("UPDATE sessions SET used_at = $2 WHERE id = $1", s["id"], now)
            new = secrets.token_urlsafe(32)
            await conn.execute(
                "INSERT INTO sessions (user_id, family, token_hash, expires_at, user_agent) "
                "VALUES ($1, $2, $3, $4, $5)", s["user_id"], s["family"], _hash_token(new),
                now + timedelta(seconds=REFRESH_S), user_agent[:200])
            return _user(row), new

    async def end_session(self, raw: str) -> None:
        await self.pool.execute(
            "UPDATE sessions SET revoked_at = now() WHERE revoked_at IS NULL AND family = "
            "(SELECT family FROM sessions WHERE token_hash = $1)", _hash_token(raw))
