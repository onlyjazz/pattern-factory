"""Integration tests for the PAT-419 auth endpoints and enforcement middleware.

These exercise the *wiring* - the HTTP middleware, the Supabase token exchange,
capability enforcement per method, and the /query restriction - which is exactly
what unit-testing ``backend/services/auth.py`` cannot cover.

They use the hermetic fake pool from ``backend/tests/conftest.py``: no database
and no network. Provider calls are never made, because a token signed with the
configured secret is verified locally.
"""
from __future__ import annotations

import jwt
import pytest

from backend.services import auth

APP_SECRET = "test-app-secret"
SUPABASE_SECRET = "test-supabase-secret"

# A canned users/roles row that satisfies both the user lookup and the role
# lookup, so the fake pool can stand in for a real one.
USER_ROW = {"id": "u-1", "email": "person@example.com", "role_id": 2, "name": "user"}


@pytest.fixture
def auth_env(monkeypatch):
    """Turn authentication on for the duration of a test."""
    monkeypatch.setenv("JWT_SECRET", APP_SECRET)
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SUPABASE_SECRET)
    yield


def _supabase_token(email="person@example.com", secret=SUPABASE_SECRET, **extra) -> str:
    """Mint a token shaped the way Supabase Auth signs its access tokens."""
    claims = {
        "email": email,
        "aud": "authenticated",
        "role": "authenticated",
        "exp": 9999999999,
    }
    claims.update(extra)
    return jwt.encode(claims, secret, algorithm="HS256")


def _bearer(permission: str, user_id: str = "u-1") -> dict:
    token = auth.create_access_token(user_id, "person@example.com", permission)
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Supabase token exchange
# ---------------------------------------------------------------------------


class TestSupabaseExchange:
    def test_valid_token_returns_a_usable_session(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchrow.return_value = USER_ROW

        resp = client.post("/auth/supabase", json={"access_token": _supabase_token()})

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["token_type"] == "bearer"
        assert body["refresh_token"]
        assert body["user"]["email"] == "person@example.com"

        # The issued access token must be one this application can verify.
        claims = auth.decode_access_token(body["access_token"])
        assert claims["sub"] == "u-1"
        assert claims["email"] == "person@example.com"
        assert claims["perm"] == "RW"

    def test_token_signed_with_another_secret_is_rejected(self, client, mock_pool, auth_env):
        resp = client.post(
            "/auth/supabase",
            json={"access_token": _supabase_token(secret="not-the-project-secret")},
        )
        assert resp.status_code == 401

    def test_token_without_an_email_is_rejected(self, client, mock_pool, auth_env):
        token = jwt.encode(
            {"aud": "authenticated", "exp": 9999999999},
            SUPABASE_SECRET,
            algorithm="HS256",
        )
        resp = client.post("/auth/supabase", json={"access_token": token})
        assert resp.status_code == 401

    def test_expired_token_is_rejected(self, client, mock_pool, auth_env):
        token = jwt.encode(
            {"email": "a@b.c", "aud": "authenticated", "exp": 1},
            SUPABASE_SECRET,
            algorithm="HS256",
        )
        resp = client.post("/auth/supabase", json={"access_token": token})
        assert resp.status_code == 401

    @pytest.mark.parametrize("bad", ["", "not.a.token", "a.b.c"])
    def test_malformed_token_is_rejected(self, client, mock_pool, auth_env, bad):
        resp = client.post("/auth/supabase", json={"access_token": bad})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Local password login
# ---------------------------------------------------------------------------


class TestLocalLogin:
    def test_correct_password_returns_a_session(self, client, fake_conn, mock_pool, auth_env):
        stored = auth.hash_password("correct horse battery staple")
        fake_conn.fetchrow.side_effect = [
            USER_ROW,                     # get_user_by_email
            {"password_hash": stored},    # password_hash lookup
            USER_ROW,                     # load_user
            {"name": "user"},             # role lookup
        ]

        resp = client.post(
            "/auth/login",
            json={
                "email": "person@example.com",
                "password": "correct horse battery staple",
            },
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["user"]["email"] == "person@example.com"
        assert auth.decode_access_token(resp.json()["access_token"])["sub"] == "u-1"

    def test_wrong_password_is_rejected(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchrow.side_effect = [
            USER_ROW,
            {"password_hash": auth.hash_password("the-real-password")},
        ]
        resp = client.post(
            "/auth/login",
            json={"email": "person@example.com", "password": "wrong"},
        )
        assert resp.status_code == 401

    def test_unknown_account_is_rejected(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchrow.return_value = None
        resp = client.post(
            "/auth/login",
            json={"email": "nobody@example.com", "password": "whatever"},
        )
        assert resp.status_code == 401
        # The same message as a wrong password, so the response cannot be used
        # to discover which addresses exist.
        assert resp.json()["detail"] == "Invalid email or password"

    def test_plaintext_seed_value_is_not_a_valid_password(self, client, fake_conn, mock_pool, auth_env):
        # The value 20260115-users.sql seeded must not authenticate, even before
        # the migration replaces it with the sentinel.
        fake_conn.fetchrow.side_effect = [
            USER_ROW,
            {"password_hash": "password"},
        ]
        resp = client.post(
            "/auth/login",
            json={"email": "admin@opencro.com", "password": "password"},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Enforcement middleware
# ---------------------------------------------------------------------------


class TestEnforcement:
    def test_health_is_reachable_without_a_token(self, client, mock_pool, auth_env):
        assert client.get("/").status_code == 200

    def test_protected_route_requires_a_token(self, client, mock_pool, auth_env):
        resp = client.get("/patterns")
        assert resp.status_code == 401
        assert "bearer" in resp.headers.get("www-authenticate", "").lower()

    def test_garbage_token_is_rejected(self, client, mock_pool, auth_env):
        resp = client.get("/patterns", headers={"Authorization": "Bearer not.a.token"})
        assert resp.status_code == 401

    def test_wrong_scheme_is_rejected(self, client, mock_pool, auth_env):
        token = auth.create_access_token("u-1", "a@b.c", "RWDE")
        resp = client.get("/patterns", headers={"Authorization": f"Basic {token}"})
        assert resp.status_code == 401

    def test_valid_token_is_accepted(self, client, mock_pool, auth_env):
        assert client.get("/patterns", headers=_bearer("RW")).status_code == 200

    def test_read_only_token_cannot_write(self, client, mock_pool, auth_env):
        resp = client.post(
            "/patterns",
            json={"name": "x", "description": "y", "kind": "pattern"},
            headers=_bearer("R"),
        )
        assert resp.status_code == 403
        assert "'W'" in resp.json()["detail"]

    def test_write_token_cannot_delete(self, client, mock_pool, auth_env):
        # The middleware decides before routing, so this is 403 rather than a
        # 405 regardless of whether the route exists.
        resp = client.delete("/patterns/1", headers=_bearer("RW"))
        assert resp.status_code == 403
        assert "'D'" in resp.json()["detail"]

    def test_admin_token_passes_the_delete_gate(self, client, mock_pool, auth_env):
        resp = client.delete("/patterns/1", headers=_bearer("RWDE"))
        assert resp.status_code != 403

    def test_enforcement_is_off_without_jwt_secret(self, client, mock_pool, monkeypatch):
        monkeypatch.delenv("JWT_SECRET", raising=False)
        assert client.get("/patterns").status_code == 200

    def test_options_preflight_is_not_blocked(self, client, mock_pool, auth_env):
        resp = client.options(
            "/patterns",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code < 400


# ---------------------------------------------------------------------------
# /auth/me
# ---------------------------------------------------------------------------


class TestWhoami:
    def test_reports_the_identity(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchrow.return_value = USER_ROW
        resp = client.get("/auth/me", headers=_bearer("RW"))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["authenticated"] is True
        assert body["email"] == "person@example.com"
        assert body["permission"] == "RW"

    def test_requires_a_token(self, client, mock_pool, auth_env):
        assert client.get("/auth/me").status_code == 401

    def test_reports_disabled_when_auth_is_off(self, client, mock_pool, monkeypatch):
        monkeypatch.delenv("JWT_SECRET", raising=False)
        body = client.get("/auth/me").json()
        assert body["authenticated"] is False


# ---------------------------------------------------------------------------
# /query is restricted to registered views
# ---------------------------------------------------------------------------


class TestQueryRestriction:
    def test_unregistered_table_is_not_reachable(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchval.return_value = None
        resp = client.get("/query/threats", headers=_bearer("R"))
        assert resp.status_code == 404
        assert "registered view" in resp.json()["detail"]

    def test_registered_view_is_allowed(self, client, fake_conn, mock_pool, auth_env):
        fake_conn.fetchval.return_value = 1
        resp = client.get("/query/LIST_ORGS", headers=_bearer("R"))
        assert resp.status_code == 200

    def test_still_rejects_an_invalid_identifier(self, client, mock_pool, auth_env):
        # A semicolon is not an allowed identifier character, so the request is
        # refused before any query string is built.
        resp = client.get("/query/a;b", headers=_bearer("R"))
        assert resp.status_code == 400
