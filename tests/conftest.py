import asyncio
from pathlib import Path

import asyncpg
import fakeredis
import pytest


class FakeClock:
    """Time that only moves when the code under test sleeps."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def redis():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


MIGRATIONS = Path(__file__).parent.parent / "db" / "migrations"


@pytest.fixture(scope="session")
def pg_url():
    try:
        try:
            from testcontainers.community.postgres import PostgresContainer
        except ImportError:
            from testcontainers.postgres import PostgresContainer

        container = PostgresContainer("pgvector/pgvector:pg17", driver=None)
        container.start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"docker unavailable: {e}")

    async def migrate():
        # The container reports ready before Postgres accepts connections reliably (the
        # first connect can be reset, on Windows especially): retry briefly.
        for attempt in range(30):
            try:
                c = await asyncpg.connect(container.get_connection_url())
                await c.fetchval("SELECT 1")
                break
            except (OSError, asyncpg.PostgresError):
                if attempt == 29:
                    raise
                await asyncio.sleep(0.5)
        await c.execute("CREATE ROLE gateway; CREATE ROLE orchestrator; "
                        "CREATE ROLE market_data; CREATE ROLE memory; "
                        "CREATE ROLE broker LOGIN PASSWORD 'broker-test'; "
                        "CREATE ROLE dashboard LOGIN PASSWORD 'dashboard-test';")
        for f in sorted(MIGRATIONS.glob("[0-9]*.sql")):
            await c.execute(f.read_text(encoding="utf-8"))
        await c.close()

    asyncio.run(migrate())
    yield container.get_connection_url()
    container.stop()


@pytest.fixture(scope="session")
def dashboard_url(pg_url):
    """The database as the `dashboard` role: its column grants are really tested."""
    from urllib.parse import urlsplit, urlunsplit

    u = urlsplit(pg_url)
    return urlunsplit(u._replace(netloc=f"dashboard:dashboard-test@{u.hostname}:{u.port}"))


@pytest.fixture(scope="session")
def broker_url(pg_url):
    """The same database as the `broker` role, as the broker service connects: not a
    superuser, so its table grants and row-level security policies are really tested."""
    from urllib.parse import urlsplit, urlunsplit

    u = urlsplit(pg_url)
    return urlunsplit(u._replace(netloc=f"broker:broker-test@{u.hostname}:{u.port}"))
