"""Unit tests for the PAT-419 authentication core.

These are pure unit tests: no database, no network, no OpenAI key. Everything
here exercises the parts of ``backend/services/auth.py`` that decide an
authentication or authorization outcome, which is exactly the code that must not
regress quietly.
"""

from __future__ import annotations

import asyncio

import jwt
import pytest

from backend.services import auth


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


class TestPasswordHashing:
    def test_round_trip(self) -> None:
        stored = auth.hash_password("correct horse battery staple")
        assert stored != "correct horse battery staple"
        assert stored.startswith("$argon2")
        assert auth.verify_password("correct horse battery staple", stored)

    def test_wrong_password_is_rejected(self) -> None:
        stored = auth.hash_password("correct horse battery staple")
        assert not auth.verify_password("wrong", stored)

    def test_same_password_hashes_differently(self) -> None:
        # argon2 salts each hash, so equal passwords must not be equal at rest.
        assert auth.hash_password("hunter2hunter2") != auth.hash_password("hunter2hunter2")

    @pytest.mark.parametrize(
        "stored",
        [
            auth.PASSWORD_UNSET,          # the sentinel the migration writes
            "",                            # empty column
            "password",                    # the original plaintext literal
            "not-a-hash",                  # unparsable
            None,
        ],
    )
    def test_never_verifies_against_non_hashes(self, stored) -> None:
        # The plaintext seed value must not be usable as a password.
        assert not auth.verify_password("password", stored)

    @pytest.mark.parametrize("bad", ["", None])
    def test_empty_password_is_rejected(self, bad) -> None:
        with pytest.raises(ValueError):
            auth.hash_password(bad)


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


class TestPermissions:
    @pytest.mark.parametrize(
        "given,expected",
        [
            ("RWDE", "RWDE"),
            ("ewrd", "RWDE"),          # order and case are normalised
            ("DEWR", "RWDE"),
            ("RW", "RW"),
            ("R", "R"),
            ("", ""),
            (None, ""),
            ("RXYZW", "RW"),           # unknown letters dropped, never added
            ("rrr", "R"),
        ],
    )
    def test_normalize(self, given, expected) -> None:
        assert auth.normalize_permission(given) == expected

    @pytest.mark.parametrize(
        "held,required,expected",
        [
            ("RWDE", "R", True),
            ("RWDE", "RW", True),
            ("RWDE", "D", True),
            ("RWDE", "E", True),
            ("RWDE", "RWDE", True),
            ("RW", "R", True),
            ("RW", "W", True),
            ("RW", "D", False),        # no delete
            ("RW", "E", False),        # cannot execute agents
            ("R", "W", False),
            ("", "R", False),
            (None, "R", False),
            ("R", "", True),           # nothing required is always satisfied
        ],
    )
    def test_has_capability(self, held, required, expected) -> None:
        assert auth.has_capability(held, required) is expected

    def test_authenticated_user_can(self) -> None:
        user = auth.AuthenticatedUser(id="u1", email="a@b.c", role_id=1, permission="RW")
        assert user.can("R")
        assert user.can("RW")
        assert not user.can("D")


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------


class TestAccessTokens:
    def test_round_trip(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        token = auth.create_access_token("user-1", "a@b.c", "RW")
        claims = auth.decode_access_token(token)
        assert claims["sub"] == "user-1"
        assert claims["email"] == "a@b.c"
        assert claims["perm"] == "RW"
        assert claims["typ"] == "access"

    def test_requires_a_secret(self, monkeypatch) -> None:
        monkeypatch.delenv("JWT_SECRET", raising=False)
        assert not auth.auth_enabled()
        with pytest.raises(RuntimeError):
            auth.create_access_token("user-1", "a@b.c", "R")
        with pytest.raises(auth.TokenError):
            auth.decode_access_token("anything")

    def test_enabled_when_secret_set(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        assert auth.auth_enabled()

    def test_rejects_wrong_secret(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "secret-one")
        token = auth.create_access_token("user-1", "a@b.c", "R")
        monkeypatch.setenv("JWT_SECRET", "secret-two")
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(token)

    def test_rejects_expired(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        token = auth.create_access_token("user-1", "a@b.c", "R", ttl_seconds=-1)
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(token)

    def test_rejects_token_signed_with_another_secret(self, monkeypatch) -> None:
        # The interesting forgery: a well-formed token claiming elevated
        # capabilities, signed with the wrong key.
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        forged = jwt.encode(
            {
                "sub": "user-1",
                "email": "a@b.c",
                "perm": "RWDE",
                "typ": "access",
                "exp": 9999999999,
            },
            "some-other-secret",
            algorithm=auth.JWT_ALGORITHM,
        )
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(forged)

    def test_rejects_wrong_token_type(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        # A refresh-style token must not be accepted as an access token.
        other = jwt.encode(
            {"sub": "user-1", "typ": "refresh", "exp": 9999999999},
            "test-secret-value",
            algorithm=auth.JWT_ALGORITHM,
        )
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(other)

    def test_rejects_missing_subject(self, monkeypatch) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        other = jwt.encode(
            {"typ": "access", "exp": 9999999999},
            "test-secret-value",
            algorithm=auth.JWT_ALGORITHM,
        )
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(other)

    @pytest.mark.parametrize("bad", ["", "not.a.token"])
    def test_rejects_garbage(self, monkeypatch, bad) -> None:
        monkeypatch.setenv("JWT_SECRET", "test-secret-value")
        with pytest.raises(auth.TokenError):
            auth.decode_access_token(bad)


# ---------------------------------------------------------------------------
# Refresh tokens
# ---------------------------------------------------------------------------


class TestRefreshTokens:
    def test_hash_is_deterministic_and_not_the_token(self) -> None:
        raw = "some-opaque-token"
        digest = auth.hash_refresh_token(raw)
        assert digest == auth.hash_refresh_token(raw)
        assert digest != raw
        assert len(digest) == 64
        int(digest, 16)  # must be valid hex

    def test_generated_tokens_are_unique_and_long(self) -> None:
        tokens = {auth.generate_refresh_token() for _ in range(50)}
        assert len(tokens) == 50
        assert all(len(t) >= 48 for t in tokens)

    def test_rowcount_parsing(self) -> None:
        assert auth._rowcount("UPDATE 3") == 3
        assert auth._rowcount("DELETE 0") == 0
        assert auth._rowcount(None) == 0
        assert auth._rowcount("garbage") == 0


# ---------------------------------------------------------------------------
# Federated providers
# ---------------------------------------------------------------------------


class TestProviders:
    def test_configuration_flags(self, monkeypatch) -> None:
        for key in (
            "GITHUB_CLIENT_ID",
            "GITHUB_CLIENT_SECRET",
            "SUPABASE_JWT_SECRET",
            "SUPABASE_URL",
        ):
            monkeypatch.delenv(key, raising=False)
        assert not auth.github_configured()
        assert not auth.supabase_configured()

        monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "jwt")
        assert auth.github_configured()
        assert auth.supabase_configured()

        # Either Supabase verification path is sufficient on its own.
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        assert auth.supabase_configured()

    def test_github_requires_configuration(self, monkeypatch) -> None:
        monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
        monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
        with pytest.raises(auth.TokenError):
            asyncio.run(auth.verify_github_code("some-code"))

    def test_github_requires_a_code(self, monkeypatch) -> None:
        monkeypatch.setenv("GITHUB_CLIENT_ID", "id")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
        with pytest.raises(auth.TokenError):
            asyncio.run(auth.verify_github_code(""))

    def test_supabase_round_trip(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "supabase-secret")
        token = jwt.encode(
            {"email": "Person@Example.COM", "aud": "authenticated", "exp": 9999999999},
            "supabase-secret",
            algorithm="HS256",
        )
        assert auth.verify_supabase_token(token) == "person@example.com"

    def test_supabase_rejects_wrong_secret(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "supabase-secret")
        token = jwt.encode(
            {"email": "a@b.c", "aud": "authenticated", "exp": 9999999999},
            "a-different-secret",
            algorithm="HS256",
        )
        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token(token)

    def test_supabase_rejects_missing_email(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "supabase-secret")
        token = jwt.encode(
            {"aud": "authenticated", "exp": 9999999999},
            "supabase-secret",
            algorithm="HS256",
        )
        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token(token)

    def test_supabase_rejects_unexpected_audience(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "supabase-secret")
        token = jwt.encode(
            {"email": "a@b.c", "aud": "service_role", "exp": 9999999999},
            "supabase-secret",
            algorithm="HS256",
        )
        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token(token)

    def test_supabase_requires_configuration(self, monkeypatch) -> None:
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token("anything")


# ---------------------------------------------------------------------------
# Supabase asymmetric signing (the path recent projects use)
# ---------------------------------------------------------------------------


def _ec_key_pair():
    """A throwaway P-256 key pair, the curve Supabase's ES256 key uses."""
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec.generate_private_key(ec.SECP256R1())


def _stub_jwk_client(public_key):
    """Stands in for PyJWKClient, returning a fixed public key."""

    class _StubSigningKey:
        def __init__(self, key):
            self.key = key

    class _StubClient:
        def get_signing_key_from_jwt(self, _token):
            return _StubSigningKey(public_key)

    return _StubClient()


def _es256_token(key, email="Person@Example.COM", **extra) -> str:
    claims = {"email": email, "aud": "authenticated", "exp": 9999999999}
    claims.update(extra)
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "test-kid"})


class TestSupabaseAsymmetric:
    """ES256 verification against the project JWKS.

    This is the path that a project with asymmetric signing keys uses. Verifying
    with the legacy shared secret cannot work for these tokens, which is why the
    JWKS path exists at all.
    """

    def test_verifies_a_token_signed_with_the_project_key(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)

        key = _ec_key_pair()
        monkeypatch.setattr(
            auth, "_jwk_client", lambda base_url: _stub_jwk_client(key.public_key())
        )

        assert auth.verify_supabase_token(_es256_token(key)) == "person@example.com"

    def test_does_not_need_the_shared_secret(self, monkeypatch) -> None:
        # A project on asymmetric keys has no usable HS256 secret, so the JWKS
        # path must work with SUPABASE_JWT_SECRET unset.
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
        assert auth.supabase_configured()

    def test_rejects_a_token_signed_by_a_different_key(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)

        trusted = _ec_key_pair()
        attacker = _ec_key_pair()
        monkeypatch.setattr(
            auth,
            "_jwk_client",
            lambda base_url: _stub_jwk_client(trusted.public_key()),
        )

        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token(_es256_token(attacker))

    def test_requires_supabase_url_for_an_asymmetric_token(self, monkeypatch) -> None:
        # Auth is configured via the legacy secret, but an ES256 token still needs
        # SUPABASE_URL in order to fetch the public key. Without this the earlier
        # not-configured guard would fire instead, hiding the branch under test.
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.setenv("SUPABASE_JWT_SECRET", "legacy-secret")

        with pytest.raises(auth.TokenError) as exc:
            auth.verify_supabase_token(_es256_token(_ec_key_pair()))
        assert "SUPABASE_URL" in str(exc.value)

    def test_expired_asymmetric_token_is_rejected(self, monkeypatch) -> None:
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)

        key = _ec_key_pair()
        monkeypatch.setattr(
            auth, "_jwk_client", lambda base_url: _stub_jwk_client(key.public_key())
        )

        with pytest.raises(auth.TokenError):
            auth.verify_supabase_token(_es256_token(key, exp=1))
