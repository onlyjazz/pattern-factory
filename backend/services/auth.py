"""
Authentication and authorization core (PAT-419).

Design
------
Identity is federated. Supabase Auth and GitHub establish *who* the user is; the
application stores no provider password. The one exception is a local password
for the seeded admin account, hashed with argon2 so a local login is possible
without any external dependency.

The backend then mints its own session: a short-lived signed JWT access token
plus a long-lived refresh token. Refresh tokens are stored only as SHA-256
hashes, which makes the table a revocation denylist as well as a session store -
revoking is a row update, and a leaked table yields no usable sessions. Refresh
tokens rotate on use, so a replayed token fails the second time.

Authorization reads the vocabulary already documented in
``backend/db/20260115-users.sql``::

    R  read tables
    W  write tables
    D  delete
    E  execute agents

A permission is a combination of those letters, for example ``RWDE`` for the
admin role. Capability checks are subset checks, so ``RWDE`` satisfies a route
requiring ``RW``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

import jwt
from argon2 import PasswordHasher

logger = logging.getLogger("pattern-factory.auth")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Access tokens are short-lived; the refresh token is what keeps a session alive.
ACCESS_TOKEN_TTL_SECONDS = int(os.getenv("ACCESS_TOKEN_TTL_SECONDS", "900"))

#: How long a refresh token stays usable before it must be re-obtained by login.
REFRESH_TOKEN_TTL_DAYS = int(os.getenv("REFRESH_TOKEN_TTL_DAYS", "30"))

JWT_ALGORITHM = "HS256"

#: Capability letters, in canonical order. Kept as a tuple so that normalised
#: permission strings are always comparable.
CAPABILITY_ORDER = ("R", "W", "D", "E")

#: Capabilities granted to a role when no explicit ``rbac`` row exists.
ROLE_DEFAULT_PERMISSIONS: Dict[str, str] = {"admin": "RWDE", "user": "RW"}

#: Role given to a user created by a first federated login.
DEFAULT_ROLE_NAME = os.getenv("DEFAULT_ROLE_NAME", "user")

#: Written into ``users.password_hash`` by the PAT-419 migration in place of the
#: plaintext literal that ``20260115-users.sql`` seeded. No password can produce
#: a hash equal to this, so the old value stops working immediately.
PASSWORD_UNSET = "!unset!"

#: Least privilege we are willing to grant when nothing else resolves.
FALLBACK_PERMISSION = "R"

_hasher = PasswordHasher()


def jwt_secret() -> Optional[str]:
    """The configured signing secret, or None when auth is not set up."""
    return os.getenv("JWT_SECRET")


def auth_enabled() -> bool:
    """Whether the API should require authentication.

    Authentication is enforced exactly when ``JWT_SECRET`` is configured. That
    is deliberate rather than opt-in: without a secret no access token can be
    minted, so enforcing would lock every caller out. A deployed environment
    that forgets to set it gets a loud startup warning instead of silent
    breakage.
    """
    return bool(jwt_secret())


class TokenError(Exception):
    """A token was missing, malformed, expired, tampered with, or the wrong type."""


# ---------------------------------------------------------------------------
# Password hashing (local password path only)
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Hash a password with argon2id, using the library's tuned defaults."""
    if not password:
        raise ValueError("password must not be empty")
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Constant-time-ish verification that fails closed.

    Any failure to verify - wrong password, an unparsable hash, the
    ``!unset!`` sentinel - returns False rather than raising, because the caller
    is an authentication decision.
    """
    if not password or not password_hash or password_hash == PASSWORD_UNSET:
        return False
    try:
        _hasher.verify(password_hash, password)
        return True
    except Exception as exc:  # noqa: BLE001 - fail closed on any verification error
        logger.warning(f"[auth] password verification failed: {exc}")
        return False


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


def normalize_permission(permission: Optional[str]) -> str:
    """Return the capability letters in ``permission``, canonically ordered.

    Unknown characters are dropped, so a malformed value degrades to fewer
    capabilities rather than more.
    """
    if not permission:
        return ""
    wanted = {c.upper() for c in permission if c.isalpha()}
    return "".join(c for c in CAPABILITY_ORDER if c in wanted)


def has_capability(permission: Optional[str], required: str) -> bool:
    """True when ``permission`` includes every capability in ``required``."""
    held = set(normalize_permission(permission))
    return set(normalize_permission(required)).issubset(held)


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------


def create_access_token(
    user_id: str,
    email: str,
    permission: str,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Mint a signed access token carrying the user's capabilities."""
    secret = jwt_secret()
    if not secret:
        raise RuntimeError("JWT_SECRET is not set; cannot mint an access token")

    now = datetime.now(timezone.utc)
    ttl = ACCESS_TOKEN_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    payload = {
        "sub": str(user_id),
        "email": email,
        "perm": normalize_permission(permission),
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> Dict[str, Any]:
    """Verify an access token and return its claims. Raises TokenError."""
    secret = jwt_secret()
    if not secret:
        raise TokenError("JWT_SECRET is not set")
    if not token:
        raise TokenError("missing access token")
    try:
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("access token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError(f"invalid access token: {exc}") from exc

    if payload.get("typ") != "access":
        raise TokenError("not an access token")
    if not payload.get("sub"):
        raise TokenError("access token has no subject")
    return payload


# ---------------------------------------------------------------------------
# Refresh tokens
# ---------------------------------------------------------------------------


def hash_refresh_token(raw: str) -> str:
    """The at-rest representation of a refresh token."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_refresh_token() -> str:
    """A high-entropy opaque token. Only its hash is ever stored."""
    return secrets.token_urlsafe(48)


async def store_refresh_token(db, user_id: str) -> str:
    """Issue and persist a refresh token, returning the raw value once."""
    raw = generate_refresh_token()
    expires = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        days=REFRESH_TOKEN_TTL_DAYS
    )
    await db.execute(
        """
        INSERT INTO public.refresh_tokens (user_id, token_hash, expires_at)
        VALUES ($1, $2, $3)
        """,
        user_id,
        hash_refresh_token(raw),
        expires,
    )
    return raw


async def consume_refresh_token(db, raw: str) -> str:
    """Validate and rotate a refresh token, returning the owning user id.

    The lookup and the revocation happen in a single UPDATE, so two concurrent
    uses of the same token cannot both succeed: the first marks it revoked, the
    second matches no row and is rejected.
    """
    if not raw:
        raise TokenError("missing refresh token")
    row = await db.fetchrow(
        """
        UPDATE public.refresh_tokens
        SET revoked_at = now()
        WHERE token_hash = $1
          AND revoked_at IS NULL
          AND expires_at > now()
        RETURNING user_id
        """,
        hash_refresh_token(raw),
    )
    if not row:
        raise TokenError("refresh token is unknown, expired, or already used")
    return str(row["user_id"])


async def revoke_refresh_token(db, raw: str) -> None:
    """Revoke a single refresh token. Idempotent."""
    if not raw:
        return
    await db.execute(
        "UPDATE public.refresh_tokens SET revoked_at = now() "
        "WHERE token_hash = $1 AND revoked_at IS NULL",
        hash_refresh_token(raw),
    )


async def revoke_all_refresh_tokens(db, user_id: str) -> int:
    """Revoke every active session for a user. Returns the number revoked."""
    result = await db.execute(
        "UPDATE public.refresh_tokens SET revoked_at = now() "
        "WHERE user_id = $1 AND revoked_at IS NULL",
        user_id,
    )
    return _rowcount(result)


async def purge_expired_refresh_tokens(db, grace_days: int = 7) -> int:
    """Delete refresh tokens that expired well beyond the grace window."""
    result = await db.execute(
        "DELETE FROM public.refresh_tokens "
        "WHERE expires_at < now() - ($1 || ' days')::interval",
        str(int(grace_days)),
    )
    return _rowcount(result)


def _rowcount(status: Any) -> int:
    """Parse the affected-row count out of an asyncpg command status string."""
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Users and permissions
# ---------------------------------------------------------------------------


@dataclass
class AuthenticatedUser:
    """The identity attached to a request after successful authentication."""

    id: str
    email: str
    role_id: Optional[int]
    permission: str

    def can(self, required: str) -> bool:
        return has_capability(self.permission, required)


async def get_user_by_email(db, email: str) -> Optional[Dict[str, Any]]:
    row = await db.fetchrow(
        "SELECT id, email, role_id FROM public.users WHERE lower(email) = lower($1)",
        (email or "").strip(),
    )
    return dict(row) if row else None


async def get_user_by_id(db, user_id: str) -> Optional[Dict[str, Any]]:
    row = await db.fetchrow(
        "SELECT id, email, role_id FROM public.users WHERE id = $1", user_id
    )
    return dict(row) if row else None


async def get_permission(db, user_id: str, role_id: Optional[int] = None) -> str:
    """Resolve a user's capabilities.

    Explicit ``rbac`` rows are unioned. When there are none, the role's
    documented default applies (admin ``RWDE``, user ``RW``); failing that we
    grant the least we can, read-only.
    """
    rows = await db.fetch(
        "SELECT permission FROM public.rbac WHERE user_id = $1", user_id
    )
    held: Set[str] = set()
    for row in rows:
        held.update(normalize_permission(row["permission"]))
    if held:
        return "".join(c for c in CAPABILITY_ORDER if c in held)

    if role_id is not None:
        role = await db.fetchrow("SELECT name FROM public.roles WHERE id = $1", role_id)
        if role:
            return normalize_permission(ROLE_DEFAULT_PERMISSIONS.get(role["name"], ""))
    return FALLBACK_PERMISSION


async def load_user(db, user_id: str) -> Optional[AuthenticatedUser]:
    """Load an authenticated user, or None when the account no longer exists."""
    record = await get_user_by_id(db, user_id)
    if not record:
        return None
    permission = await get_permission(db, str(record["id"]), record.get("role_id"))
    return AuthenticatedUser(
        id=str(record["id"]),
        email=record["email"],
        role_id=record.get("role_id"),
        permission=permission,
    )


async def upsert_federated_user(db, email: str, provider: str) -> AuthenticatedUser:
    """Find or create the local account for a verified provider identity.

    A new account gets the ``user`` role and that role's default capabilities.
    Nothing here can grant more than the role allows, so a provider cannot
    escalate privilege by asserting anything in its token.
    """
    normalized = (email or "").strip().lower()
    if not normalized:
        raise ValueError("provider did not return an email address")

    existing = await get_user_by_email(db, normalized)
    if existing:
        permission = await get_permission(
            db, str(existing["id"]), existing.get("role_id")
        )
        return AuthenticatedUser(
            id=str(existing["id"]),
            email=existing["email"],
            role_id=existing.get("role_id"),
            permission=permission,
        )

    role = await db.fetchrow(
        "SELECT id, name FROM public.roles WHERE name = $1", DEFAULT_ROLE_NAME
    )
    if not role:
        raise RuntimeError(
            f"role {DEFAULT_ROLE_NAME!r} is missing from public.roles; "
            "run the PAT-419 migration"
        )

    # password_hash is NOT NULL, and a federated account has no local password,
    # so it gets the sentinel that argon2 can never verify.
    user_id = await db.fetchval(
        """
        INSERT INTO public.users (email, role_id, password_hash)
        VALUES ($1, $2, $3)
        ON CONFLICT (email) DO UPDATE SET updated_at = now()
        RETURNING id
        """,
        normalized,
        role["id"],
        PASSWORD_UNSET,
    )

    await db.execute(
        "INSERT INTO public.user_role (user_id, role_id) VALUES ($1, $2) "
        "ON CONFLICT DO NOTHING",
        user_id,
        role["id"],
    )
    await db.execute(
        "INSERT INTO public.rbac (user_id, role_id, permission) VALUES ($1, $2, $3) "
        "ON CONFLICT DO NOTHING",
        user_id,
        role["id"],
        ROLE_DEFAULT_PERMISSIONS.get(role["name"], FALLBACK_PERMISSION),
    )

    logger.info(f"[auth] created local account for {normalized} via {provider}")
    return AuthenticatedUser(
        id=str(user_id),
        email=normalized,
        role_id=role["id"],
        permission=ROLE_DEFAULT_PERMISSIONS.get(role["name"], FALLBACK_PERMISSION),
    )


async def set_password(db, email: str, password: str) -> bool:
    """Set a local password for an existing account.

    Also makes sure the account has an ``rbac`` row, so a freshly seeded user
    resolves to a real permission rather than the read-only fallback.
    """
    record = await get_user_by_email(db, email)
    if not record:
        raise ValueError(f"no user with email {email!r}")

    await db.execute(
        "UPDATE public.users SET password_hash = $1, updated_at = now() WHERE id = $2",
        hash_password(password),
        record["id"],
    )
    if record.get("role_id") is not None:
        role = await db.fetchrow(
            "SELECT name FROM public.roles WHERE id = $1", record["role_id"]
        )
        await db.execute(
            "INSERT INTO public.rbac (user_id, role_id, permission) VALUES ($1, $2, $3) "
            "ON CONFLICT DO NOTHING",
            record["id"],
            record["role_id"],
            ROLE_DEFAULT_PERMISSIONS.get(role["name"] if role else "", FALLBACK_PERMISSION),
        )
    logger.info(f"[auth] local password set for {email}")
    return True


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


async def create_session(db, user: AuthenticatedUser) -> Dict[str, Any]:
    """Mint an access/refresh pair for an authenticated user."""
    return {
        "access_token": create_access_token(user.id, user.email, user.permission),
        "refresh_token": await store_refresh_token(db, user.id),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_TTL_SECONDS,
        "permission": normalize_permission(user.permission),
    }


# ---------------------------------------------------------------------------
# Federated identity providers
# ---------------------------------------------------------------------------

GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_EMAILS_URL = "https://api.github.com/user/emails"
PROVIDER_TIMEOUT_SECONDS = 15.0


def github_configured() -> bool:
    return bool(os.getenv("GITHUB_CLIENT_ID") and os.getenv("GITHUB_CLIENT_SECRET"))


async def verify_github_code(code: str) -> str:
    """Exchange a GitHub OAuth code for the account's verified email address.

    The exchange runs server-side, so the client secret never reaches the
    browser. Returns a lowercased email.
    """
    import httpx

    client_id = os.getenv("GITHUB_CLIENT_ID")
    client_secret = os.getenv("GITHUB_CLIENT_SECRET")
    if not code:
        raise TokenError("missing GitHub authorization code")
    if not client_id or not client_secret:
        raise TokenError("GitHub OAuth is not configured")

    async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT_SECONDS) as client:
        try:
            response = await client.post(
                GITHUB_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                },
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            access_token = (response.json() or {}).get("access_token")
            if not access_token:
                raise TokenError("GitHub did not return an access token")

            headers = {
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            }
            profile = (await client.get(GITHUB_USER_URL, headers=headers)).json() or {}
            email = (profile.get("email") or "").strip()

            if not email:
                # A GitHub account's primary address is frequently private, so
                # it has to be requested explicitly.
                emails = (
                    await client.get(GITHUB_EMAILS_URL, headers=headers)
                ).json() or []
                primary = [
                    entry
                    for entry in emails
                    if entry.get("primary") and entry.get("verified")
                ]
                email = (primary[0]["email"] if primary else "").strip()
        except TokenError:
            raise
        except Exception as exc:  # noqa: BLE001 - any provider failure denies login
            raise TokenError(f"GitHub verification failed: {exc}") from exc

    if not email:
        raise TokenError("GitHub account has no verified email address")
    return email.lower()


#: Where a Supabase project publishes the public halves of its signing keys.
_JWKS_PATH = "/auth/v1/.well-known/jwks.json"

#: The asymmetric algorithms Supabase uses for its signing keys. Recent projects
#: sign with ES256; the legacy shared secret is HS256.
_ASYMMETRIC_ALGORITHMS = ("ES256", "RS256")

#: One cached PyJWKClient per project. It caches the key set internally and
#: refetches when it meets an unknown kid, so key rotation needs no restart here.
_jwk_clients: Dict[str, Any] = {}


def supabase_url() -> Optional[str]:
    return os.getenv("SUPABASE_URL")


def supabase_configured() -> bool:
    """True when a Supabase verification path is configured.

    Either an asymmetric key set (via SUPABASE_URL) or the legacy shared secret
    is sufficient.
    """
    return bool(supabase_url() or os.getenv("SUPABASE_JWT_SECRET"))


def _jwk_client(base_url: str):
    """A cached PyJWKClient for a Supabase project."""
    from jwt import PyJWKClient

    client = _jwk_clients.get(base_url)
    if client is None:
        client = PyJWKClient(
            f"{base_url.rstrip('/')}{_JWKS_PATH}",
            cache_keys=True,
            lifespan=3600,
        )
        _jwk_clients[base_url] = client
    return client


def _decode_supabase(token: str) -> Dict[str, Any]:
    """Decode a Supabase access token, choosing the right verification key.

    Recent Supabase projects sign with an asymmetric key (ES256) whose public
    half is published as a JWKS. Older projects still sign with the shared HS256
    secret. The algorithm in the token header decides which path is taken, so a
    project can migrate to asymmetric keys without a change here.
    """
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise TokenError(f"unreadable Supabase token: {exc}") from exc

    algorithm = header.get("alg")
    base_url = supabase_url()
    secret = os.getenv("SUPABASE_JWT_SECRET")

    if algorithm in _ASYMMETRIC_ALGORITHMS:
        if not base_url:
            raise TokenError(
                f"Supabase signs with {algorithm}, but SUPABASE_URL is not set, "
                "so the public signing key cannot be fetched"
            )
        try:
            verification_key = _jwk_client(base_url).get_signing_key_from_jwt(token).key
        except Exception as exc:  # noqa: BLE001 - any JWKS failure denies the token
            raise TokenError(
                f"no Supabase signing key for kid={header.get('kid')!r}: {exc}"
            ) from exc
        algorithms, source = [algorithm], "project JWKS"

    elif algorithm == "HS256" and secret:
        verification_key, algorithms, source = secret, ["HS256"], "shared secret"

    else:
        raise TokenError(
            f"cannot verify Supabase token: alg={algorithm!r}, "
            f"SUPABASE_URL={'set' if base_url else 'unset'}, "
            f"SUPABASE_JWT_SECRET={'set' if secret else 'unset'}"
        )

    try:
        # Supabase asserts an audience, but it has varied across versions, so the
        # claim is checked explicitly below rather than enforced by the decoder.
        return jwt.decode(
            token,
            verification_key,
            algorithms=algorithms,
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("Supabase token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError(f"invalid Supabase token ({source}): {exc}") from exc


def verify_supabase_token(token: str) -> str:
    """Verify a Supabase Auth access token and return its email claim.

    Verification is local: the signature is checked against the project's
    published key, so no call to Supabase is needed per login beyond fetching
    the public key set, which is cached.
    """
    if not token:
        raise TokenError("missing Supabase access token")
    if not supabase_configured():
        raise TokenError("Supabase auth is not configured")

    payload = _decode_supabase(token)

    audience = payload.get("aud")
    if audience not in (None, "authenticated"):
        raise TokenError(f"unexpected Supabase audience: {audience!r}")

    email = (payload.get("email") or "").strip().lower()
    if not email:
        raise TokenError("Supabase token has no email claim")
    return email


# ---------------------------------------------------------------------------
# CLI: set a local password
# ---------------------------------------------------------------------------


async def _cli_set_password(email: str) -> int:
    """Set a local password, reading it from the terminal without echo."""
    import getpass

    import asyncpg
    from dotenv import load_dotenv

    load_dotenv()
    dsn = os.getenv("DATABASE_URL") or os.getenv("DB_URL")
    if not dsn:
        print("DATABASE_URL (or DB_URL) is not set")
        return 1

    password = getpass.getpass(f"New password for {email}: ")
    confirm = getpass.getpass("Confirm: ")
    if password != confirm:
        print("Passwords do not match")
        return 1
    if len(password) < 12:
        print("Password must be at least 12 characters")
        return 1

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    try:
        await set_password(pool, email, password)
    except ValueError as exc:
        print(exc)
        return 1
    finally:
        await pool.close()

    print(f"Password set for {email}")
    return 0


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="PAT-419 authentication utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    set_pw = sub.add_parser("set-password", help="set a local password for an account")
    set_pw.add_argument("email", help="the account's email address")

    args = parser.parse_args(argv)
    if args.command == "set-password":
        return asyncio.run(_cli_set_password(args.email))
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
