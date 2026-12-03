"""Email: who sends it, what it says, and how it gets out reliably.

Two kinds of email, two paths:

    one-time codes ──► sent now, while the person waits on the screen
                       (a failure is shown to them; the code never touches a table)

    everything else ─► outbound_emails (Postgres) ──► sender loop ──► Resend
      price alerts      written once (dedupe_key), retried with backoff on failure,
      security notices  the same key sent to Resend as Idempotency-Key, so a crash
                        between "sent" and "marked sent" cannot email twice

Where price-alert emails come from: the broker records every alert that fires in its
audit log. The alert notifier reads that feed from a cursor kept in Postgres, and for
each fired alert queues an email to the account's owner (if their email is confirmed
and alert emails are on). Cursor and queued emails commit together, so a restart neither
skips nor repeats an alert.

Provider: Resend (RESEND_API_KEY). With no key, emails are written to the log instead,
for local development; that is the only place a code is ever logged.
"""

import asyncio
import html
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import asyncpg
import httpx

from dashboard.auth import CODE_TTL_S, deliverable

log = logging.getLogger("dashboard.mail")

RESEND_URL = "https://api.resend.com/emails"
MAX_ATTEMPTS = 6  # about 30 s, 1, 2, 4, 8 min apart: a provider outage of ~15 min is covered
BATCH = 10


class MailError(Exception):
    """`permanent`: retrying cannot help (a rejected address, a bad request)."""

    def __init__(self, message: str, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    html: str
    text: str


class Mailer(Protocol):
    async def send(self, email: Email, idempotency_key: str | None = None) -> str: ...


class ResendMailer:
    def __init__(self, api_key: str, sender: str, timeout_s: float = 15.0) -> None:
        self.sender = sender
        self.http = httpx.AsyncClient(timeout=timeout_s,
                                      headers={"Authorization": f"Bearer {api_key}"})

    async def send(self, email: Email, idempotency_key: str | None = None) -> str:
        headers = {"Idempotency-Key": idempotency_key[:256]} if idempotency_key else {}
        try:
            r = await self.http.post(RESEND_URL, headers=headers, json={
                "from": self.sender, "to": [email.to], "subject": email.subject,
                "html": email.html, "text": email.text})
        except httpx.HTTPError as e:
            raise MailError(f"{type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            try:
                detail = r.json().get("message", r.text)
            except ValueError:
                detail = r.text
            # 429 and 5xx pass; any other 4xx will fail the same way next time
            permanent = r.status_code < 500 and r.status_code != 429
            raise MailError(f"Resend {r.status_code}: {str(detail)[:300]}", permanent)
        return str(r.json().get("id", ""))

    async def aclose(self) -> None:
        await self.http.aclose()


class LogMailer:
    """No provider configured (local development): the email goes to the log."""

    async def send(self, email: Email, idempotency_key: str | None = None) -> str:
        log.warning("RESEND_API_KEY is not set; email not sent. To %s: %s\n%s",
                    email.to, email.subject, email.text)
        return "logged"

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------- what the emails say

_WHY = {
    "verify": ("Confirm your email",
               ("Enter this code to finish creating your PSX Desk demo account.")),
    "login": ("Your sign-in code",
              ("Someone, hopefully you, signed in to PSX Desk with your password from a new "
               "device or browser. Enter this code to finish.")),
    "reset": ("Reset your password", "Enter this code to choose a new password for PSX Desk."),
}
_IGNORE = {
    "verify": "If you didn't sign up, ignore this email: no account is opened without the code.",
    "login": "If this wasn't you, your password is known to someone else. Reset it now from "
             "the sign-in page (Forgot password).",
    "reset": "If you didn't ask for this, ignore this email: your password stays as it is.",
}


def _page(title: str, body_html: str, footer: str) -> str:
    return f"""<!doctype html><html><body style="margin:0;background:#f4f5f7;font-family:\
-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#111827">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center"
style="padding:32px 12px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"
style="max-width:480px;background:#ffffff;border-radius:12px;padding:28px">
<tr><td style="font-size:13px;font-weight:600;color:#10b981;letter-spacing:.02em">PSX Desk</td></tr>
<tr><td style="padding-top:12px;font-size:20px;font-weight:600">{html.escape(title)}</td></tr>
<tr><td style="padding-top:12px;font-size:14px;line-height:1.55;color:#374151">{body_html}</td></tr>
<tr><td style="padding-top:24px;font-size:12px;line-height:1.5;color:#6b7280">{footer}</td></tr>
</table></td></tr></table></body></html>"""


def code_email(to: str, name: str, purpose: str, code: str) -> Email:
    title, why = _WHY[purpose]
    minutes = CODE_TTL_S // 60
    body = (f"<p style='margin:0'>Hi {html.escape(name)},</p>"
            f"<p>{html.escape(why)}</p>"
            f"<p style='font-size:30px;font-weight:700;letter-spacing:.3em;margin:18px 0;"
            f"font-family:ui-monospace,Menlo,Consolas,monospace'>{code}</p>"
            f"<p style='margin:0'>It works once and expires in {minutes} minutes.</p>")
    footer = html.escape(_IGNORE[purpose]) + " PSX Desk staff will never ask you for this code."
    text = (f"Hi {name},\n\n{why}\n\n    {code}\n\nIt works once and expires in {minutes} "
            f"minutes.\n\n{_IGNORE[purpose]} PSX Desk staff will never ask you for this code.")
    return Email(to=to, subject=f"{code} is your PSX Desk code", html=_page(title, body, footer),
                 text=text)


def _rs(v: float) -> str:
    return f"Rs {v:,.2f}"


def alert_email(to: str, name: str, alert: dict, app_url: str) -> Email:
    sym = str(alert.get("symbol", "?"))
    price, drop = alert.get("price"), alert.get("drop_pct")
    loss = alert.get("loss_pkr")
    head = f"{sym} fell {drop:.1f}%" if drop is not None else f"{sym} crossed your alert"
    now = f" to {_rs(price)}" if price is not None else ""
    lines = [f"{head}{now}, past the line you set."]
    if loss is not None:
        lines.append(f"Your shares are down {_rs(loss)} from what you paid.")
    lines.append("The research desk has started fresh research on it. If it suggests a "
                 "trade, it waits in your demo account for you to approve or reject. "
                 "Nothing is sold automatically.")
    link = f"{app_url.rstrip('/')}/stocks/{sym}"
    body = (f"<p style='margin:0'>Hi {html.escape(name)},</p>"
            + "".join(f"<p>{html.escape(x)}</p>" for x in lines)
            + f"<p style='margin:20px 0 0'><a href='{html.escape(link)}' style='background:#10b981;"
              "color:#fff;text-decoration:none;padding:10px 16px;border-radius:8px;"
              f"font-weight:600;display:inline-block'>Open {html.escape(sym)}</a></p>")
    footer = ("This alert fires once, then again only after the price recovers and falls "
              "again. Demo account: test money, not financial advice. To stop these emails, "
              "turn off alert emails on the Today page of PSX Desk.")
    text = (f"Hi {name},\n\n" + "\n\n".join(lines) + f"\n\nOpen {sym}: {link}\n\n{footer}")
    return Email(to=to, subject=f"Price alert: {head}{now}", html=_page(head, body, footer),
                 text=text)


def password_changed_email(to: str, name: str) -> Email:
    msg = ("Your PSX Desk password was just changed, and every device that was signed in "
           "has been signed out.")
    warn = ("If you didn't do this, reset your password now from the sign-in page "
            "(Forgot password); the code goes only to this inbox.")
    body = f"<p style='margin:0'>Hi {html.escape(name)},</p><p>{msg}</p><p>{warn}</p>"
    return Email(to=to, subject="Your PSX Desk password was changed",
                 html=_page("Password changed", body, "A security notice about your account."),
                 text=f"Hi {name},\n\n{msg}\n\n{warn}")


# ---------------------------------------------------------------- the outbox


class Outbox:
    """Emails that must arrive eventually, with retries; see the module docstring."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def enqueue(self, conn: asyncpg.Connection | None, key: str, email: Email,
                      user_id: str | None = None) -> bool:
        """Queue once per key: False if this key was queued before."""
        sql = ("INSERT INTO outbound_emails (dedupe_key, user_id, to_email, subject, html, "
               "body_text) VALUES ($1, $2::uuid, $3, $4, $5, $6) "
               "ON CONFLICT (dedupe_key) DO NOTHING RETURNING id")
        args = (key, user_id, email.to, email.subject, email.html, email.text)
        got = await (conn or self.pool).fetchval(sql, *args)
        return got is not None

    async def send_due(self, mailer: Mailer) -> int:
        """Send what is due. Each email is claimed for two minutes (SKIP LOCKED: several
        dashboards never send the same one), so a sender that dies mid-send hands it on."""
        rows = await self.pool.fetch(
            "UPDATE outbound_emails SET attempts = attempts + 1, "
            "next_attempt_at = now() + interval '2 minutes' WHERE id IN ("
            "  SELECT id FROM outbound_emails WHERE status = 'pending' "
            "  AND next_attempt_at <= now() ORDER BY id LIMIT $1 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, dedupe_key, to_email, subject, html, body_text, attempts", BATCH)
        for r in rows:
            email = Email(r["to_email"], r["subject"], r["html"], r["body_text"])
            try:
                pid = await mailer.send(email, idempotency_key=r["dedupe_key"])
            except MailError as e:
                final = e.permanent or r["attempts"] >= MAX_ATTEMPTS
                backoff = 30 * 2 ** (r["attempts"] - 1) * random.uniform(0.8, 1.2)
                await self.pool.execute(
                    "UPDATE outbound_emails SET status = $2, last_error = $3, "
                    "next_attempt_at = now() + make_interval(secs => $4) WHERE id = $1",
                    r["id"], "failed" if final else "pending", str(e)[:500], backoff)
                log.warning("email %s %s (attempt %d): %s", r["id"],
                            "failed for good" if final else "will retry", r["attempts"], e)
                continue
            await self.pool.execute(
                "UPDATE outbound_emails SET status = 'sent', sent_at = now(), "
                "provider_id = $2, last_error = NULL WHERE id = $1", r["id"], pid)
        return len(rows)

    async def send_loop(self, mailer: Mailer, every_s: float = 5.0) -> None:
        while True:
            try:
                while await self.send_due(mailer) == BATCH:
                    pass
            except Exception as e:  # noqa: BLE001
                log.warning("email sender: %s", e)
            await asyncio.sleep(every_s)

    # ------------------------------------------------------------ price alerts

    async def notify_alerts(self, activity: Callable[[int | None], Awaitable[dict]],
                            app_url: str, name: str = "alerts") -> int:
        """One pass over the broker's activity feed since the saved cursor: queue an email
        for each alert that fired. Returns how many were queued."""
        start = await self.pool.fetchval(
            "SELECT position FROM notifier_cursors WHERE name = $1", name)
        feed = await activity(start)
        if start is None:  # first run: start from now, not from the beginning of time
            await self.pool.execute(
                "INSERT INTO notifier_cursors (name, position) VALUES ($1, $2) "
                "ON CONFLICT (name) DO NOTHING", name, feed["cursor"])
            return 0
        fired = [it for it in feed["items"] if it["action"] == "alert.triggered"]
        queued = 0
        async with self.pool.acquire() as conn, conn.transaction():
            moved = await conn.execute(
                "UPDATE notifier_cursors SET position = $3 WHERE name = $1 AND position = $2",
                name, start, feed["cursor"])
            if moved == "UPDATE 0":
                return 0  # another dashboard took this batch
            for it in fired:
                owner = await conn.fetchrow(
                    "SELECT id, email, name FROM users WHERE account = $1 "
                    "AND disabled_at IS NULL AND alert_emails "
                    "AND email_verified_at IS NOT NULL", it["account"])
                if owner is None or not deliverable(owner["email"]):
                    continue
                d = it["details"]
                key = f"alert:{d.get('event_id') or it['id']}"
                if await self.enqueue(conn, key, alert_email(owner["email"], owner["name"], d,
                                                             app_url), str(owner["id"])):
                    queued += 1
        return queued

    async def alert_loop(self, activity: Callable[[int | None], Awaitable[dict]],
                         app_url: str, every_s: float = 10.0) -> None:
        while True:
            try:
                n = await self.notify_alerts(activity, app_url)
                if n:
                    log.info("queued %d price-alert email(s)", n)
            except Exception as e:  # noqa: BLE001
                log.warning("alert notifier: %s", e)
            await asyncio.sleep(every_s)
