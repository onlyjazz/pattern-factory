"""
Pytest fixtures for the Pattern Factory API test suite.

No PostgreSQL or OpenAI connection is required. The FastAPI startup events
that normally create a database pool and call OpenAI are NOT run (TestClient
is used without entering its lifespan context manager). Database access in
routes is short-circuited by patching `backend.services.api.get_pg_pool` to
return an in-memory fake pool whose connections return canned asyncpg-like
results.
"""
from __future__ import annotations

import contextlib
import os
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

# Keep the suite hermetic with respect to authentication.
#
# Auth is an environment switch: api.py enables the middleware whenever
# JWT_SECRET is set. Because api.py calls load_dotenv() at import, a developer's
# .env would otherwise change what these tests assert - switching auth on in .env
# made every anonymous request 401 instead of reaching its route, which broke 74
# tests that have nothing to do with auth.
#
# load_dotenv() does not overwrite an already-set variable, so pinning an empty
# value before api.py is imported keeps auth off here. Tests that exercise auth
# set their own value with monkeypatch.
os.environ["JWT_SECRET"] = ""


class FakeAsyncpgConn:
    """Minimal asyncpg-like connection.

    Default return values are chosen to avoid accidentally tripping 404/400
    error paths in CRUD endpoints (truthy fetchrow, truthy fetchval, a
    successful execute string). Override per test via
    `fake_conn.fetch.return_value = ...` etc.
    """

    def __init__(self) -> None:
        self.fetch = AsyncMock(return_value=[])
        self.fetchrow = AsyncMock(return_value={"id": 1, "name": "test"})
        self.fetchval = AsyncMock(return_value=1)
        self.execute = AsyncMock(return_value="DELETE 1")

    @contextlib.asynccontextmanager
    async def transaction(self):
        """asyncpg-like transaction context manager (no real transaction)."""
        yield None


class FakeAsyncpgPool:
    """asyncpg.Pool-like object whose acquire() yields a FakeAsyncpgConn.

    The real pool proxies fetch/fetchrow/fetchval straight to a connection, and
    application code uses those pool-level helpers, so they are mirrored here by
    delegating to the same AsyncMocks the connection exposes. Setting
    ``fake_conn.fetchrow.return_value`` therefore also affects ``pool.fetchrow``.
    """

    def __init__(self, conn: FakeAsyncpgConn) -> None:
        self._conn = conn
        self.execute = AsyncMock(return_value="INSERT 0 1")

    @property
    def fetch(self):
        return self._conn.fetch

    @property
    def fetchrow(self):
        return self._conn.fetchrow

    @property
    def fetchval(self):
        return self._conn.fetchval

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self._conn


@pytest.fixture
def fake_conn() -> FakeAsyncpgConn:
    return FakeAsyncpgConn()


@pytest.fixture
def client():
    """FastAPI TestClient without running the app's lifespan/startup events."""
    from backend.services.api import app
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture
def mock_pool(fake_conn: FakeAsyncpgConn, monkeypatch) -> FakeAsyncpgPool:
    """Patch get_pg_pool to return a fake pool backed by fake_conn."""
    import backend.services.api as api_module
    pool = FakeAsyncpgPool(fake_conn)
    monkeypatch.setattr(api_module, "get_pg_pool", lambda: pool)
    return pool
