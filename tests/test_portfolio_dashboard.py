"""The portfolio agent's sizing (code decides shares, not the model), its fan-out to every
account a brief concerns, and the dashboard's human-side security: accounts, JWT
sessions with rotating refresh tokens, CSRF, and users kept apart."""

import asyncio
import hashlib
import re

import asyncpg
import httpx
import pytest
from contracts import Portfolio, Position, TradeIntent
from portfolio_agent.main import size


def pf(cash=1_000_000.0, held=0, price=100.0) -> Portfolio:
    positions = [Position(symbol="LUCK", quantity=held, avg_cost=price, mark=price,
                          market_value=held * price, weight_pct=0)] if held else []
    return Portfolio(cash=cash, equity=cash + held * price, positions=positions)


def intent(action="buy", weight=10.0) -> TradeIntent:
    return TradeIntent(action=action, target_weight_pct=weight, rationale="test rationale")


def test_target_weight_is_capped_by_confidence_and_order_limit():
    # Asks 20%; confidence 0.5 caps it at 10%; the 10% order limit agrees: 100,000 PKR.
    action, qty, _ = size(intent(weight=20), "bullish", 0.5, pf(), "LUCK", 100.0)
    assert (action, qty) == ("buy", 1_000)


def test_existing_position_counts_toward_the_target():
    # Equity 1.05M, holding 50K (4.8%); target 10% -> buy about 55K more.
    action, qty, _ = size(intent(weight=10), "bullish", 1.0, pf(cash=1_000_000, held=500),
                          "LUCK", 100.0)
    assert action == "buy" and qty == 550


@pytest.mark.parametrize("act, stance, held, why", [
    ("buy", "bearish", 0, "overridden"),     # model contradicts the brief
    ("sell", "bearish", 0, "no short"),      # nothing to sell
    ("buy", "bullish", 2_000, "already met"),  # already at 20% > target
])
def test_code_overrides_intents_it_cannot_carry_out(act, stance, held, why):
    action, qty, reason = size(intent(act, 10), stance, 0.6, pf(cash=800_000, held=held),
                               "LUCK", 100.0)
    assert (action, qty) == ("hold", 0) and why in reason


def test_sell_never_exceeds_the_holding():
    action, qty, _ = size(intent("sell", 0), "bearish", 0.7, pf(held=300), "LUCK", 100.0)
    assert (action, qty) == ("sell", 300)


# ---------------------------------------------------------------- one call, many accounts


async def test_one_model_call_then_a_proposal_sized_for_each_account(monkeypatch):
    import portfolio_agent.main as pa

    chats, proposed = [], []

    class Reply:
        message = type("M", (), {"content": '{"action": "buy", "target_weight_pct": 10, '
                                            '"rationale": "strong brief, test"}'})()
        usage = type("U", (), {"total_tokens": 321})()

    class Gateway:
        def __init__(self, *a, **kw):
            pass

        async def chat(self, messages, **kw):
            chats.append(messages)
            return Reply()

        async def aclose(self):
            pass

    books = {"u_rich": pf(cash=1_000_000), "u_full": pf(cash=1_000_000, held=2_000),
             "u_poor": pf(cash=50.0)}

    class Toolset:
        def __init__(self, url, allow):
            self.allow = allow

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def call(self, tool, **kw):
            assert tool in self.allow
            if tool == "get_valuation":
                return {"values": {"price": 100.0}, "stale": False}
            if tool == "interested_accounts":
                return list(books)
            if tool == "get_portfolio":
                return books[kw["account"]].model_dump()
            if tool == "propose_order":
                proposed.append(kw)
                return {"id": "p", "status": "pending"}
            raise AssertionError(tool)

    monkeypatch.setattr(pa, "GatewayClient", Gateway)
    monkeypatch.setattr(pa, "McpToolset", Toolset)
    brief = {"stance": "bullish", "confidence": 1.0, "thesis": "t", "key_points": [],
             "risks": []}
    out = await pa.propose_trade({"run_id": "r1", "symbol": "LUCK", "brief": brief,
                                  "risk": {"actionable": True, "verdict": "ok", "flags": []}})
    assert len(chats) == 1  # the judgement is made once, however many users
    # sized per account: the full one is at target, the poor one cannot afford a share
    assert [(p["account"], p["quantity"], p["client_order_id"]) for p in proposed] == [
        ("u_rich", 1_000, "run:r1:u_rich")]
    assert out["action"] == "buy" and out["accounts"] == 1 and "u_rich" not in str(out)


# ---------------------------------------------------------------- dashboard

PW = "correct horse battery"
H = {"x-desk-request": "1"}


async def _no_sleep(_s):
    return None


class FakeMailer:
    """Collects emails instead of sending them; `fail` makes the provider fail."""

    def __init__(self) -> None:
        self.sent: list = []
        self.keys: list = []
        self.fail: Exception | None = None

    async def send(self, email, idempotency_key=None):
        if self.fail is not None:
            raise self.fail
        self.sent.append(email)
        self.keys.append(idempotency_key)
        return f"re_{len(self.sent)}"

    def code(self, to: str | None = None) -> str:
        """The code in the newest email (to `to`)."""
        mail = [m for m in self.sent if to is None or m.to == to][-1]
        return re.search(r"\b(\d{6})\b", mail.text).group(1)


MAIL = FakeMailer()


@pytest.fixture
async def dash(monkeypatch, pg_url, dashboard_url):
    global MAIL
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "s" * 40)
    import dashboard.main as d
    from dashboard.auth import UserStore
    from dashboard.mail import Outbox

    admin = await asyncpg.connect(pg_url)
    await admin.execute("TRUNCATE users, sessions, email_codes, outbound_emails, "
                        "notifier_cursors CASCADE")
    users = await UserStore.connect(dashboard_url)  # as the service connects: its grants only
    d.app.state.users = users
    MAIL = d.app.state.mailer = FakeMailer()
    d.app.state.outbox = Outbox(users.pool)
    d.limiter.redis, d.limiter.mem = None, {}
    calls = []

    async def fake_broker(tool, **args):
        calls.append((tool, args))
        if tool in ("list_proposals", "get_watchlist"):
            return []
        if tool in ("open_account", "init_watchlist"):
            return True
        if tool == "decide":
            return {"proposal": {"symbol": "LUCK", "status": "rejected"}, "reason": None}
        raise AssertionError(tool)

    monkeypatch.setattr(d, "broker", fake_broker)
    monkeypatch.setattr(d.asyncio, "sleep", _no_sleep)
    yield d, calls, admin
    await users.close()
    await admin.close()


def client(d) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(d.app), base_url="http://dash")


async def signup(c, email="a@example.com", name="Ayesha", password=PW):
    """Sign up and enter the emailed code, as a person would: the signed-in response."""
    r = await c.post("/api/auth/signup", json={"email": email, "name": name,
                                               "password": password}, headers=H)
    if r.status_code != 202:
        return r
    return await c.post("/api/auth/code", json={"email": email.lower(), "purpose": "verify",
                                                "code": MAIL.code(email.lower())}, headers=H)


async def login(c, email="a@example.com", password=PW):
    """Sign in, entering the emailed code if this device asks for one."""
    r = await c.post("/api/auth/login", json={"email": email, "password": password}, headers=H)
    if r.status_code != 202:
        return r
    return await c.post("/api/auth/code", json={"email": email.lower(), "purpose": r.json()["next"],
                                                "code": MAIL.code(email.lower())}, headers=H)


def test_access_tokens_are_signed_and_expire():
    from dashboard.auth import ACCESS_S, User, issue_access, read_access

    u = User(id="00000000-0000-4000-8000-000000000001", email="a@x.io", name="A",
             account="u_a")
    tok = issue_access("k" * 40, u)
    assert read_access("k" * 40, tok) == u
    assert read_access("z" * 40, tok) is None  # another key
    head, body, sig = tok.split(".")
    assert read_access("k" * 40, f"{head}.{body}.{sig[::-1]}") is None  # edited
    old = issue_access("k" * 40, u, now=1_000_000)
    assert read_access("k" * 40, old) is None and ACCESS_S == 900  # expired
    assert read_access("k" * 40, "garbage") is None


async def test_sign_up_opens_an_account_and_the_request_header_is_required(dash):
    d, calls, _ = dash
    body = {"approve": False, "note": ""}
    pid = "00000000-0000-0000-0000-000000000001"
    async with client(d) as c:
        assert (await c.post(f"/api/proposals/{pid}/decide", json=body, headers=H)
                ).status_code == 401
        r = await c.post("/api/auth/signup", json={"email": "a@example.com", "name": "A",
                                                   "password": PW})
        assert r.status_code == 403  # a cross-site form cannot set the header
        assert (await signup(c, password="short")).status_code == 422  # 10+ characters
        r = await signup(c)
        assert r.status_code == 200 and {"desk_access", "desk_refresh"} <= set(r.cookies)
        acct = r.json()["account"]
        assert acct.startswith("u_") and acct != "operator"
        assert ("open_account", {"account": acct}) in calls  # their own demo money
        assert (await signup(c)).status_code == 409  # one account per email

        me = (await c.get("/api/me")).json()
        assert (me["name"], me["email"], me["account"]) == ("Ayesha", "a@example.com", acct)
        r = await c.post(f"/api/proposals/{pid}/decide", json=body)  # signed in, no header
        assert r.status_code == 403
        assert not [t for t, _ in calls if t == "decide"]  # nothing reached the broker
        assert (await c.post(f"/api/proposals/{pid}/decide", json=body, headers=H)
                ).status_code == 200
    assert calls[-1] == ("decide", {"account": acct, "proposal_id": pid, "approve": False,
                                    "decided_by": acct, "note": ""})


async def test_login_checks_the_password_and_is_rate_limited(dash):
    d, _, _ = dash
    async with client(d) as c:
        await signup(c)
    async with client(d) as c:
        r = await c.post("/api/auth/login", json={"email": "A@Example.com", "password": PW},
                         headers=H)
        # emails are case-insensitive; the password is right; a new device needs a code
        assert r.status_code == 202 and r.json() == {"next": "login", "email": "a@example.com"}
        for _ in range(8):
            r = await c.post("/api/auth/login", json={"email": "a@example.com",
                                                      "password": "wrong password"},
                             headers=H)
            assert r.status_code == 401 and r.json()["detail"] == "Wrong email or password"
        r = await c.post("/api/auth/login", json={"email": "nobody@example.com",
                                                  "password": PW}, headers=H)
        assert r.status_code == 401  # the same answer for an unknown email
        r = await c.post("/api/auth/login", json={"email": "a@example.com", "password": PW},
                         headers=H)
        assert r.status_code == 202  # the 10th try on this email
        r = await c.post("/api/auth/login", json={"email": "a@example.com", "password": PW},
                         headers=H)
        assert r.status_code == 429  # 10 tries per email per 15 minutes, right or wrong


async def test_refresh_rotates_and_a_reused_token_ends_the_session(dash):
    d, _, admin = dash
    async with client(d) as c:
        first = (await signup(c)).cookies["desk_refresh"]
        r = await c.post("/api/auth/refresh", headers=H)
        assert r.status_code == 200
        second = r.cookies["desk_refresh"]
        assert second != first

    async with client(d) as other:  # a copy of the first token, replayed at once,
        other.cookies.set("desk_refresh", first, path="/api/auth")
        assert (await other.post("/api/auth/refresh", headers=H)).status_code == 409
        # is a race between two tabs (retry). The same replay later is theft:
        await admin.execute("UPDATE sessions SET used_at = now() - interval '1 minute' "
                            "WHERE used_at IS NOT NULL")
        assert (await other.post("/api/auth/refresh", headers=H)).status_code == 401

    async with client(d) as c:  # the whole family is revoked: the real user's token too
        c.cookies.set("desk_refresh", second, path="/api/auth")
        assert (await c.post("/api/auth/refresh", headers=H)).status_code == 401


async def test_logout_revokes_the_refresh_token(dash):
    d, _, _ = dash
    async with client(d) as c:
        token = (await signup(c)).cookies["desk_refresh"]
        assert (await c.post("/api/auth/logout", headers=H)).status_code == 200
    async with client(d) as c:
        c.cookies.set("desk_refresh", token, path="/api/auth")
        assert (await c.post("/api/auth/refresh", headers=H)).status_code == 401


async def test_two_users_reach_only_their_own_account(dash):
    d, calls, _ = dash
    async with client(d) as a, client(d) as b:
        acct_a = (await signup(a, "a@example.com")).json()["account"]
        acct_b = (await signup(b, "b@example.com", "Bilal")).json()["account"]
        calls.clear()
        await a.get("/api/watchlist")
        await b.get("/api/proposals")
    assert calls == [("get_watchlist", {"account": acct_a}),
                     ("list_proposals", {"account": acct_b, "status": None, "limit": 100})]


async def test_the_operator_signs_in_with_the_env_password(dash):
    d, _, _ = dash
    op = "op@psx-desk.local"  # a demo address: it cannot receive a code, so none is asked
    await d.app.state.users.ensure_operator(op, "first-password", account="operator")
    await d.app.state.users.ensure_operator(op, "rotated-password", account="operator")
    async with client(d) as c:
        r = await c.post("/api/auth/login", json={"email": op,
                                                  "password": "rotated-password"}, headers=H)
        assert r.status_code == 200 and r.json()["account"] == "operator"
        r = await c.post("/api/auth/login", json={"email": op,
                                                  "password": "first-password"}, headers=H)
        assert r.status_code == 401  # .env is the source of truth


def test_live_events_go_only_to_the_account_they_concern():
    from dashboard.main import Hub

    hub = Hub()
    qa, qb = asyncio.Queue(), asyncio.Queue()
    hub.clients = {qa: "u_a", qb: "u_b"}
    hub.route([{"account": "u_a", "action": "order.filled", "details": {}},
               {"account": "u_b", "action": "alert.triggered",
                "details": {"symbol": "LUCK", "price": 90.0, "drop_pct": 10.0,
                            "loss_pkr": None, "event_id": 7}},
               {"account": None, "action": "audit.something", "details": {}}])
    a = [qa.get_nowait()["type"] for _ in range(qa.qsize())]
    b = [qb.get_nowait() for _ in range(qb.qsize())]
    assert a == ["portfolio"]
    assert [m["type"] for m in b] == ["alert"] and b[0]["data"]["kind"] == "triggered"


async def test_a_blank_or_spaced_out_name_is_handled_not_a_server_error(dash):
    d, _, _ = dash
    async with client(d) as c:
        r = await signup(c, name="    ")
        assert r.status_code == 422 and r.json()["detail"] == "Enter your name"
        r = await signup(c, email="b@example.com", name="  Ayesha   Khan ")
        assert r.status_code == 200 and r.json()["name"] == "Ayesha Khan"


async def test_a_typo_ticker_is_not_researched_and_has_no_stock_page(dash, monkeypatch):
    d, _, _ = dash
    monkeypatch.setattr(d.hub, "board", {"stocks": [{"symbol": "LUCK", "name": "Lucky"}]})
    started = []

    async def fake_orch(method, path, **kw):
        if path == "/v1/briefs":
            started.append(kw["json"]["symbol"])
            return {"run_id": "r1", "created": True}
        return {"briefs": []}

    async def fake_broker(tool, **args):
        if tool == "get_portfolio":
            return {"positions": held, "cash": 1.0, "equity": 1.0}
        return [] if tool in ("list_alerts", "get_watchlist") else True

    async def no_history(symbol, days):
        return None

    held = []
    monkeypatch.setattr(d, "orch", fake_orch)
    monkeypatch.setattr(d, "broker", fake_broker)
    monkeypatch.setattr(d, "history", no_history)
    async with client(d) as c:
        await signup(c)
        r = await c.post("/api/research", json={"symbol": "ZZZQ"}, headers=H)
        assert r.status_code == 404 and started == []  # no run that can never find data
        r = await c.post("/api/research", json={"symbol": "luck"}, headers=H)
        assert r.status_code == 200 and started == ["LUCK"]
        assert (await c.get("/api/stocks/ZZZQ")).status_code == 404
        assert (await c.get("/api/stocks/LUCK")).status_code == 200
        held.append({"symbol": "OLDCO", "quantity": 5, "avg_cost": 10.0})
        # held but no longer on the board (delisted): the page still opens
        assert (await c.get("/api/stocks/OLDCO")).status_code == 200


# ---------------------------------------------------------------- email: codes, resets, alerts


async def test_sign_up_opens_nothing_until_the_emailed_code_is_entered(dash):
    d, calls, admin = dash
    async with client(d) as c:
        r = await c.post("/api/auth/signup", json={"email": "New@Example.com", "name": "Sana",
                                                   "password": PW}, headers=H)
        assert r.status_code == 202 and r.json() == {"next": "verify", "email": "new@example.com"}
        assert not r.cookies and (await c.get("/api/me")).status_code == 401  # not signed in
        assert not [t for t, _ in calls if t == "open_account"]  # no demo money yet
        mail = MAIL.sent[-1]
        code = MAIL.code()
        assert mail.to == "new@example.com" and mail.subject == f"{code} is your PSX Desk code"
        # only an HMAC of the code is stored: neither the code nor its plain hash
        stored = await admin.fetchval("SELECT code_hash FROM email_codes")
        assert code.encode() not in stored and stored != hashlib.sha256(code.encode()).digest()

        wrong = "000000" if code != "000000" else "111111"
        body = {"email": "new@example.com", "purpose": "verify"}
        r = await c.post("/api/auth/code", json={**body, "code": wrong}, headers=H)
        assert r.status_code == 400 and "wrong or has expired" in r.json()["detail"]
        r = await c.post("/api/auth/code", json={**body, "code": f"{code[:3]} {code[3:]}"},
                         headers=H)  # typed with a space, as people do
        assert r.status_code == 200
        assert {"desk_access", "desk_refresh", "desk_device"} <= set(r.cookies)
        assert ("open_account", {"account": r.json()["account"]}) in calls
        me = (await c.get("/api/me")).json()
        assert me["email_verified"] and me["email_alerts"] and me["email_deliverable"]
        r = await c.post("/api/auth/code", json={**body, "code": code}, headers=H)
        assert r.status_code == 400  # a code works once


async def test_a_code_allows_five_tries_expires_and_is_replaced_by_a_newer_one(dash):
    d, _, admin = dash
    from dashboard.auth import CodeTooSoon

    users, pep = d.app.state.users, "p" * 40
    u = await users.create_user("c@example.com", "C", PW)
    code = await users.issue_code(u.id, "login", pep)
    for _ in range(5):
        assert not await users.check_code(u.id, "login", "999999" if code != "999999"
                                          else "888888", pep)
    assert not await users.check_code(u.id, "login", code, pep)  # burnt after 5 tries
    assert not await users.has_open_code(u.id, "login")

    with pytest.raises(CodeTooSoon) as e:  # a minute between codes
        await users.issue_code(u.id, "login", pep)
    assert 0 < e.value.wait_s <= 60
    await admin.execute("UPDATE email_codes SET created_at = created_at - interval '2 minutes'")
    old = await users.issue_code(u.id, "login", pep)
    await admin.execute("UPDATE email_codes SET created_at = created_at - interval '2 minutes'")
    new = await users.issue_code(u.id, "login", pep)
    assert not await users.check_code(u.id, "login", old, pep) or old == new  # replaced
    assert not await users.check_code(u.id, "reset", new, pep)  # bound to its purpose
    await admin.execute("UPDATE email_codes SET expires_at = now() - interval '1 second'")
    assert not await users.check_code(u.id, "login", new, pep)  # 10 minutes, then gone

    for _ in range(2):  # 5 codes an hour, however they are spaced
        await admin.execute("UPDATE email_codes SET created_at = created_at - interval '2 minutes'")
        await users.issue_code(u.id, "login", pep)
    await admin.execute("UPDATE email_codes SET created_at = created_at - interval '2 minutes'")
    with pytest.raises(CodeTooSoon):
        await users.issue_code(u.id, "login", pep)


async def test_a_new_device_needs_a_code_once_then_is_trusted(dash):
    d, _, _ = dash
    async with client(d) as c:
        await signup(c)  # this browser passed the sign-up code: trusted
        r = await c.post("/api/auth/login", json={"email": "a@example.com", "password": PW},
                         headers=H)
        assert r.status_code == 200
    async with client(d) as other:  # another browser
        sent = len(MAIL.sent)
        r = await other.post("/api/auth/login", json={"email": "a@example.com",
                                                      "password": PW}, headers=H)
        assert r.status_code == 202 and r.json()["next"] == "login" and not r.cookies
        assert len(MAIL.sent) == sent + 1 and "new device" in MAIL.sent[-1].text
        assert (await login(other)).status_code == 200
        r = await other.post("/api/auth/login", json={"email": "a@example.com",
                                                      "password": PW}, headers=H)
        assert r.status_code == 200 and len(MAIL.sent) == sent + 1  # no second code
    async with client(d) as forged:  # a device cookie signed with another key is worthless
        from dashboard.auth import issue_device

        acct = await d.app.state.users.account(email="a@example.com")
        forged.cookies.set("desk_device", issue_device("x" * 40, acct), path="/api/auth")
        r = await forged.post("/api/auth/login", json={"email": "a@example.com",
                                                       "password": PW}, headers=H)
        assert r.status_code == 202


async def test_a_wrong_password_sends_no_code(dash):
    d, _, _ = dash
    async with client(d) as c:
        await signup(c)
    sent = len(MAIL.sent)
    async with client(d) as other:
        r = await other.post("/api/auth/login", json={"email": "a@example.com",
                                                      "password": "not the password"}, headers=H)
        assert r.status_code == 401 and len(MAIL.sent) == sent
        # and a resend for a flow that never started sends nothing either
        r = await other.post("/api/auth/code/resend", json={"email": "a@example.com",
                                                            "purpose": "login"}, headers=H)
        assert r.status_code == 200 and len(MAIL.sent) == sent


async def test_forgot_password_resets_it_and_signs_out_every_device(dash):
    d, _, admin = dash
    async with client(d) as a:
        first = await signup(a)
        old_refresh = first.cookies["desk_refresh"]
        old_device = first.cookies["desk_device"]

    async with client(d) as c:
        sent = len(MAIL.sent)
        r = await c.post("/api/auth/forgot", json={"email": "nobody@example.com"}, headers=H)
        assert r.status_code == 200 and len(MAIL.sent) == sent  # same answer, nothing sent
        r = await c.post("/api/auth/forgot", json={"email": "A@example.com"}, headers=H)
        assert r.status_code == 200 and len(MAIL.sent) == sent + 1
        code = MAIL.code()
        body = {"email": "a@example.com", "password": "a brand new password"}
        r = await c.post("/api/auth/reset", json={**body, "code": "12345"}, headers=H)
        assert r.status_code == 400
        r = await c.post("/api/auth/reset", json={**body, "code": code, "password": "short"},
                         headers=H)
        assert r.status_code == 422  # still 10+ characters
        r = await c.post("/api/auth/reset", json={**body, "code": code}, headers=H)
        assert r.status_code == 200 and "desk_access" in r.cookies

    async with client(d) as a:  # the old sign-in is over
        a.cookies.set("desk_refresh", old_refresh, path="/api/auth")
        assert (await a.post("/api/auth/refresh", headers=H)).status_code == 401
        a.cookies.set("desk_device", old_device, path="/api/auth")
        r = await a.post("/api/auth/login", json={"email": "a@example.com", "password": PW},
                         headers=H)
        assert r.status_code == 401  # the old password
        r = await a.post("/api/auth/login", json={"email": "a@example.com",
                                                  "password": "a brand new password"}, headers=H)
        assert r.status_code == 202  # and the old trusted device is trusted no more
    notice = await admin.fetchrow("SELECT to_email, subject, status FROM outbound_emails")
    assert tuple(notice) == ("a@example.com", "Your PSX Desk password was changed", "pending")


async def test_addresses_that_cannot_receive_mail(dash):
    d, _, _ = dash
    async with client(d) as c:
        r = await signup(c, email="someone@desk.local")
        assert r.status_code == 422 and "receive mail" in r.json()["detail"]
    # the demo accounts that have one sign in with their password alone
    await d.app.state.users.create_user("demo@psx-desk.local", "Demo", PW, verified=True)
    async with client(d) as c:
        r = await c.post("/api/auth/login", json={"email": "demo@psx-desk.local",
                                                  "password": PW}, headers=H)
        assert r.status_code == 200
        me = (await c.get("/api/me")).json()
        assert me["email_deliverable"] is False


async def test_signing_up_again_before_confirming(dash):
    d, _, admin = dash
    async with client(d) as c:
        body = {"email": "late@example.com", "name": "Late", "password": PW}
        assert (await c.post("/api/auth/signup", json=body, headers=H)).status_code == 202
        await admin.execute("UPDATE email_codes SET created_at = created_at - interval '2 minutes'")
        sent = len(MAIL.sent)
        # the same person, the email never arrived: a new code
        assert (await c.post("/api/auth/signup", json=body, headers=H)).status_code == 202
        assert len(MAIL.sent) == sent + 1
        # someone else with that address and another password: told it exists, nothing sent
        r = await c.post("/api/auth/signup", json={**body, "password": "someone else's pw"},
                         headers=H)
        assert r.status_code == 409 and len(MAIL.sent) == sent + 1


async def test_a_provider_failure_is_shown_not_hidden(dash):
    d, _, _ = dash
    from dashboard.mail import MailError

    MAIL.fail = MailError("Resend 503: unavailable")
    async with client(d) as c:
        r = await c.post("/api/auth/signup", json={"email": "x@example.com", "name": "X",
                                                   "password": PW}, headers=H)
        assert r.status_code == 503 and "couldn't send" in r.json()["detail"]
        # forgot password answers the same either way (it reveals no accounts)
        r = await c.post("/api/auth/forgot", json={"email": "x@example.com"}, headers=H)
        assert r.status_code == 200


async def test_alert_emails_toggle(dash):
    d, _, _ = dash
    async with client(d) as c:
        await signup(c)
        r = await c.put("/api/me/notifications", json={"email_alerts": False}, headers=H)
        assert r.status_code == 200
        assert (await c.get("/api/me")).json()["email_alerts"] is False
        r = await c.put("/api/me/notifications", json={"email_alerts": True})
        assert r.status_code == 403  # writes need the request header


async def test_each_fired_alert_is_emailed_once_to_its_owner(dash):
    d, _, admin = dash
    from dashboard.mail import MailError, Outbox

    users, outbox = d.app.state.users, d.app.state.outbox
    await users.create_user("on@example.com", "Omar", PW, account="u_on", verified=True)
    off = await users.create_user("off@example.com", "Fiza", PW, account="u_off", verified=True)
    await users.set_alert_emails(off.id, False)
    await users.create_user("new@example.com", "Nida", PW, account="u_new")  # unconfirmed

    def fired(i, account, event_id):
        return {"id": i, "action": "alert.triggered", "account": account,
                "details": {"account": account, "symbol": "LUCK", "price": 380.5,
                            "drop_pct": 5.2, "loss_pkr": 1234.0, "event_id": event_id}}

    feed = {None: {"cursor": 10, "items": []},
            10: {"cursor": 14, "items": [
                fired(11, "u_on", 7), fired(12, "u_off", 8), fired(13, "u_new", 9),
                {"id": 14, "action": "order.filled", "account": "u_on", "details": {}}]},
            14: {"cursor": 14, "items": []}}

    async def activity(after_id):
        return feed[after_id]

    url = "http://desk.test"
    assert await outbox.notify_alerts(activity, url) == 0  # first run: start from now
    assert await outbox.notify_alerts(activity, url) == 1  # only the owner who wants it
    assert await outbox.notify_alerts(activity, url) == 0  # the cursor moved on
    assert await admin.fetchval("SELECT position FROM notifier_cursors") == 14
    # the same event seen again (a replica that read it too) is not queued twice
    await admin.execute("UPDATE notifier_cursors SET position = 10")
    assert await outbox.notify_alerts(activity, url) == 0

    row = await admin.fetchrow("SELECT dedupe_key, to_email, subject, body_text FROM "
                               "outbound_emails")
    assert row["dedupe_key"] == "alert:7" and row["to_email"] == "on@example.com"
    assert row["subject"] == "Price alert: LUCK fell 5.2% to Rs 380.50"
    assert "Rs 1,234.00" in row["body_text"] and f"{url}/stocks/LUCK" in row["body_text"]

    # sending: a provider hiccup is retried later; success is recorded once
    mailer = FakeMailer()
    mailer.fail = MailError("Resend 500: boom")
    assert await outbox.send_due(mailer) == 1
    r = await admin.fetchrow("SELECT status, attempts, last_error, next_attempt_at > now() AS later "
                             "FROM outbound_emails")
    assert (r["status"], r["attempts"], r["later"]) == ("pending", 1, True)
    assert await outbox.send_due(mailer) == 0  # not due yet
    await admin.execute("UPDATE outbound_emails SET next_attempt_at = now()")
    mailer.fail = None
    assert await outbox.send_due(mailer) == 1
    assert mailer.keys == ["alert:7"]  # the provider dedupes on the same key
    r = await admin.fetchrow("SELECT status, provider_id FROM outbound_emails")
    assert tuple(r) == ("sent", "re_1")

    # a permanent refusal (a bad address) is not retried
    await outbox.enqueue(None, "x:1", mailer_email := mailer.sent[0])
    mailer.fail = MailError("Resend 422: invalid to", permanent=True)
    assert await outbox.send_due(mailer) == 1
    assert await admin.fetchval("SELECT status FROM outbound_emails WHERE dedupe_key = 'x:1'"
                                ) == "failed"
    assert mailer_email.to == "on@example.com" and isinstance(outbox, Outbox)
