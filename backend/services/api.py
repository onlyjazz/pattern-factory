"""
services/api.py
Clean and production-ready Pattern Factory API (Postgres + Pitboss).
"""

import os
import re
import json
import logging
from datetime import datetime

from fastapi import (
    FastAPI,
    WebSocket,
    WebSocketDisconnect,
    HTTPException,
    Query,
    Request,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from typing import Dict, Optional
import asyncpg
from dotenv import load_dotenv
from openai import OpenAI

from backend.services import auth

# -------------------------------------------------------------------------
# Logging
# -------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pattern-factory.api")
logger.info("📦 Loading Pattern Factory API (clean version)")

# -------------------------------------------------------------------------
# Environment
# -------------------------------------------------------------------------
load_dotenv()

# -------------------------------------------------------------------------
# Database configuration
# -------------------------------------------------------------------------
# Prefer a single connection URL. A managed host injects one for you (Sevalla
# supplies DB_URL over an internal connection); DATABASE_URL is also accepted.
# The PG* variables remain supported for the local development instance.
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("DB_URL")

if DATABASE_URL:
    POSTGRES_DSN = DATABASE_URL
    # asyncpg accepts either scheme; normalise so logs and comparisons agree.
    if POSTGRES_DSN.startswith("postgres://"):
        POSTGRES_DSN = "postgresql://" + POSTGRES_DSN[len("postgres://"):]
else:
    PGUSER = os.getenv("PGUSER")
    PGPASSWORD = os.getenv("PGPASSWORD")
    if not PGUSER or not PGPASSWORD:
        raise RuntimeError(
            "Database configuration missing. Set DATABASE_URL (or DB_URL) to a "
            "connection string, or set both PGUSER and PGPASSWORD for a local "
            "connection. Credentials must come from the environment."
        )
    PGHOST = os.getenv("PGHOST", "127.0.0.1")
    PGPORT = os.getenv("PGPORT", "5432")
    PGDATABASE = os.getenv("PGDATABASE", "pattern_factory")
    POSTGRES_DSN = (
        f"postgresql://{PGUSER}:{PGPASSWORD}@{PGHOST}:{PGPORT}/{PGDATABASE}"
    )


def redact_dsn(dsn: str) -> str:
    """Return `dsn` with the credentials removed, safe to log or return.

    postgresql://user:secret@host:5432/db -> postgresql://***@host:5432/db
    """
    return re.sub(r"://[^@/]*@", "://***@", dsn or "")


def _is_loopback_dsn(dsn: str) -> bool:
    return any(h in (dsn or "") for h in ("127.0.0.1", "localhost", "::1"))


if not _is_loopback_dsn(POSTGRES_DSN) and "sslmode=" not in POSTGRES_DSN:
    logger.warning(
        "⚠️ Database DSN targets a remote host with no sslmode set. Add "
        "?sslmode=require so the connection cannot silently fall back to plaintext."
    )

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

# -------------------------------------------------------------------------
# FastAPI Init with CORS and OpenAPI Documentation
# -------------------------------------------------------------------------
app = FastAPI(
    title="Pattern Factory API",
    description="""Pattern Factory Backend API providing REST endpoints for pattern management,
threat modeling, and Pitboss supervisor integration. The API supports:

- **Patterns**: Create, read, and manage pattern definitions
- **Episodes & Guests**: Manage podcast episodes and guest information
- **Organizations & Posts**: Organize content sources
- **Threat Modeling**: Manage threats, assets, vulnerabilities, and countermeasures
- **Views Registry**: Access pre-built materialized views
- **Universal Query**: Execute generic queries on any table/view
- **WebSocket**: Real-time Pitboss supervisor communication
- **System Logging**: Event auditing and diagnostics

## Key Features

- **Async Postgres**: Connection pooling with asyncpg
- **OpenAPI/Swagger**: Full interactive documentation at `/docs` and `/redoc`
- **CORS Enabled**: Development-ready CORS configuration
- **Pitboss Integration**: WebSocket endpoint for LLM-driven rule execution
- **Mode-aware Views**: Explore vs. Model mode filtering

## Database

PostgreSQL 17 with async connection pooling (min=1, max=5).
The connection comes from DATABASE_URL (or DB_URL), falling back to PGHOST,
PGPORT, PGUSER, PGDATABASE and PGPASSWORD for local development.
""",
    version="2.1.0",
    # Interactive docs enumerate the whole surface, so they are withheld once
    # authentication is enforced. The OpenAPI schema is gated by the middleware
    # in the same way.
    docs_url=None if auth.auth_enabled() else "/docs",
    redoc_url=None if auth.auth_enabled() else "/redoc",
    contact={
        "name": "Pattern Factory Team",
        "url": "https://github.com/onlyjazz/pattern-factory",
    },
    license_info={
        "name": "MIT",
    },
    openapi_tags=[
        {
            "name": "Health",
            "description": "API health and diagnostics endpoints",
        },
        {
            "name": "Auth",
            "description": "Session tokens and federated identity endpoints",
        },
        {
            "name": "Patterns",
            "description": "Pattern CRUD operations and search",
        },
        {
            "name": "Episodes",
            "description": "Podcast episode management",
        },
        {
            "name": "Guests",
            "description": "Guest/speaker information",
        },
        {
            "name": "Organizations",
            "description": "Organization management",
        },
        {
            "name": "Posts",
            "description": "Blog post and content management",
        },
        {
            "name": "Products",
            "description": "FDA-cleared AI-enabled medical device management",
        },
        {
            "name": "Threats",
            "description": "Risk/threat management for threat models",
        },
        {
            "name": "Assets",
            "description": "Asset management in threat models",
        },
        {
            "name": "Vulnerabilities",
            "description": "Vulnerability management",
        },
        {
            "name": "Countermeasures",
            "description": "Security countermeasure management",
        },
        {
            "name": "Views",
            "description": "Materialized view registry and metadata",
        },
        {
            "name": "Query",
            "description": "Universal table/view query endpoint",
        },
        {
            "name": "WebSocket",
            "description": "Real-time WebSocket communication for Pitboss supervisor",
        },
        {
            "name": "System",
            "description": "System logging and diagnostics",
        },
    ],
)

# Origins come from CORS_ORIGINS, defaulting to the local Vite dev server. A
# wildcard is deliberately not the default: a wildcard would let any web page
# read and write the database through a visitor's browser.
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]

# -------------------------------------------------------------------------
# Authentication and authorization (PAT-419)
# -------------------------------------------------------------------------
# Paths reachable without an access token. Each authenticates by some other
# means: a local password, a refresh token, or a provider token.
PUBLIC_PATHS = {
    "/",
    "/auth/login",
    "/auth/refresh",
    "/auth/logout",
    "/auth/github/callback",
    "/auth/supabase",
}

# Capability implied by each HTTP method, using the vocabulary documented in
# backend/db/20260115-users.sql:
#   R read tables | W write tables | D delete | E execute agents
# A method absent from this map needs only a valid token.
REQUIRED_CAPABILITY_BY_METHOD = {
    "GET": "R",
    "HEAD": "R",
    "POST": "W",
    "PUT": "W",
    "PATCH": "W",
    "DELETE": "D",
}


@app.middleware("http")
async def enforce_authentication(request: Request, call_next):
    """Require a valid access token, and the capability its method implies.

    Declared before the CORS middleware below so that CORS ends up outermost and
    can answer a preflight request, which carries no credentials.

    Enforcement is skipped entirely when JWT_SECRET is unset: no token could be
    minted, so every caller would be locked out. The startup diagnostics warn
    loudly in that case rather than leaving it silent.
    """
    if not auth.auth_enabled():
        return await call_next(request)

    if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
        return await call_next(request)

    authorization = request.headers.get("authorization")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        # Log which of the two 401 causes it is: an absent header and a rejected
        # token look identical in the access log otherwise.
        logger.warning(
            f"🔒 401 {request.method} {request.url.path}: no bearer token "
            f"(authorization header {'present' if authorization else 'absent'})"
        )
        return JSONResponse(
            status_code=401,
            content={"detail": "Missing bearer token"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        claims = auth.decode_access_token(token)
    except auth.TokenError as exc:
        logger.warning(f"🔒 401 {request.method} {request.url.path}: {exc}")
        return JSONResponse(
            status_code=401,
            content={"detail": str(exc)},
            headers={"WWW-Authenticate": "Bearer"},
        )

    required = REQUIRED_CAPABILITY_BY_METHOD.get(request.method)
    if required and not auth.has_capability(claims.get("perm"), required):
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    f"Requires the '{required}' capability; this account grants "
                    f"'{claims.get('perm') or 'none'}'."
                )
            },
        )

    # Hand the decoded identity to the route so it need not decode again.
    request.state.user = claims
    return await call_next(request)


# CORS is added last, so it is the outermost layer and sees preflight requests
# before the middleware above.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    # The session is a bearer token in an Authorization header, not a cookie, so
    # credentialed requests stay off.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

PG_POOL: Optional[asyncpg.Pool] = None

# -------------------------------------------------------------------------
# Import Pitboss Supervisor & Pydantic request models
# -------------------------------------------------------------------------
from backend.pitboss.supervisor import PitbossSupervisor
from backend.pitboss.org_status import run_org_status_flow
from backend.pitboss.logging_util import log_event
from backend.services.models import (
    AssetCreate,
    AssetUpdate,
    CardCreate,
    CardUpdate,
    CountermeasureCreate,
    CountermeasureUpdate,
    ExperimentCreate,
    ExperimentStepModel,
    ExperimentUpdate,
    GithubCallbackRequest,
    LoginRequest,
    ModelCreate,
    ModelUpdate,
    OrgCreate,
    OrgMergeRequest,
    OrgStatusUpdateRequest,
    OrgUpdate,
    PathCreate,
    PathEdge,
    PathNode,
    PathUpdate,
    PatternCreate,
    PatternUpdate,
    PersonCreate,
    PersonUpdate,
    ProductCreate,
    ProductUpdate,
    RefreshRequest,
    StartExperimentRequest,
    SupabaseTokenRequest,
    ThreatCreate,
    ThreatUpdate,
    VulnerabilityCreate,
    VulnerabilityUpdate,
)
from backend.services import close_service, sanity_service
logger.info("🧠 Imported Pitboss Supervisor successfully")

# -------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------
def get_pg_pool() -> asyncpg.Pool:
    if PG_POOL is None:
        raise RuntimeError("Postgres pool not initialized")
    return PG_POOL

def _asyncpg_rowcount(status: str) -> int:
    """Extract the affected-row count from an asyncpg command status string.

    asyncpg returns strings like ``"UPDATE 3"`` or ``"DELETE 0"`` from
    ``Connection.execute``. Returns 0 when the status cannot be parsed.
    """
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


def _iso(value):
    """Serialize datetime-like values to ISO-8601 strings; pass others through."""
    return value.isoformat() if hasattr(value, "isoformat") else value


def _experiment_read(exp_row, step_rows, product_link_rows):
    """Build an ExperimentRead-shaped dict from an experiment row and its children.

    ``step_rows`` must carry an ``experiment_id`` and ``product_link_rows`` must
    carry ``experiment_id`` / ``product_id`` so rows for multiple experiments can
    be grouped in one pass.
    """
    exp = dict(exp_row)
    steps_by_experiment = {}
    for raw in step_rows:
        step = dict(raw)
        steps_by_experiment.setdefault(step["experiment_id"], []).append({
            "position": step["position"],
            "channel": step["channel"],
            "content_id": step.get("content_id"),
            "content_rev": step.get("content_rev"),
        })
    products_by_experiment = {}
    for raw in product_link_rows:
        link = dict(raw)
        products_by_experiment.setdefault(link["experiment_id"], []).append(link["product_id"])
    return {
        "id": exp["id"],
        "name": exp["name"],
        "description": exp.get("description"),
        "hypothesis": exp.get("hypothesis"),
        "target": exp.get("target"),
        "arm": exp["arm"],
        "email_header": exp.get("email_header"),
        "email_header_status": exp["email_header_status"],
        "close_smart_view_id": exp.get("close_smart_view_id"),
        "steps": steps_by_experiment.get(exp["id"], []),
        "product_ids": products_by_experiment.get(exp["id"], []),
        "created_at": _iso(exp.get("created_at")),
        "updated_at": _iso(exp.get("updated_at")),
    }


async def _validate_products(conn, product_ids):
    """Raise 400 when any supplied product id does not exist."""
    if not product_ids:
        return
    rows = await conn.fetch(
        "SELECT id FROM public.products WHERE id = ANY($1::bigint[]) AND deleted_at IS NULL",
        list(product_ids),
    )
    found = {dict(r)["id"] for r in rows}
    missing = [pid for pid in product_ids if pid not in found]
    if missing:
        raise HTTPException(status_code=400, detail=f"Product(s) not found: {missing}")


# -------------------------------------------------------------------------
# Startup: connect to Postgres
# -------------------------------------------------------------------------
@app.on_event("startup")
async def startup_postgres():
    global PG_POOL
    logger.info(f"🐘 Connecting to Postgres: {redact_dsn(POSTGRES_DSN)}")

    PG_POOL = await asyncpg.create_pool(
        dsn=POSTGRES_DSN,
        min_size=1,
        max_size=5
    )

    # Ensure system_log exists
    async with PG_POOL.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS system_log (
            id SERIAL PRIMARY KEY,
            event TEXT,
            context JSONB DEFAULT '{}'::jsonb,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

    logger.info("✅ Postgres connected and system_log ready")

# -------------------------------------------------------------------------
# Shutdown: clean close
# -------------------------------------------------------------------------
@app.on_event("shutdown")
async def shutdown_postgres():
    if PG_POOL:
        await PG_POOL.close()
        logger.info("🧹 Closed Postgres pool")

# -------------------------------------------------------------------------
# Optional OpenAI diagnostics
# -------------------------------------------------------------------------
@app.on_event("startup")
async def startup_openai():
    if not OPENAI_API_KEY:
        logger.warning("⚠️ No OPENAI_API_KEY set — skipping diagnostics")
        return

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)
        models = [m.id for m in client.models.list().data[:3]]
        logger.info(f"🧠 OpenAI models: {', '.join(models)}")
    except Exception as e:
        logger.warning(f"⚠️ OpenAI diagnostics failed: {e}")

# -------------------------------------------------------------------------
# Startup: authentication diagnostics
# -------------------------------------------------------------------------
@app.on_event("startup")
async def startup_auth_diagnostics():
    """Report whether the API is actually protected.

    Auth is enforced only when JWT_SECRET is set, so an unset secret means every
    route is open. That is worth saying out loud at boot rather than discovering
    from a log line weeks later.
    """
    if auth.auth_enabled():
        providers = [
            name
            for name, configured in (
                ("github", auth.github_configured()),
                ("supabase", auth.supabase_configured()),
            )
            if configured
        ]
        logger.info(
            f"🔐 Authentication ENABLED; identity providers configured: "
            f"{', '.join(providers) or 'none (local password only)'}"
        )
    else:
        logger.warning(
            "⚠️ Authentication is DISABLED: JWT_SECRET is not set, so every route "
            "is open. Set it before exposing this API beyond loopback."
        )


# -------------------------------------------------------------------------
# Root Endpoint
# -------------------------------------------------------------------------
@app.get("/", tags=["Health"])
async def root():
    """API health check and status information.
    
    Returns basic information about the API status, database connection, and timestamp.
    """
    return {
        "status": "ok",
        "message": "Pattern Factory API operational",
        # Deliberately not the DSN: this endpoint is unauthenticated and the DSN
        # carries the database password.
        "postgres": "connected",
        "timestamp": datetime.now().isoformat()
    }

# -------------------------------------------------------------------------
# GET /patterns
# -------------------------------------------------------------------------
@app.get("/patterns", tags=["Patterns"])
async def get_patterns():
    """Retrieve all patterns.
    
    Returns a list of all pattern definitions in the system, ordered by creation date (newest first).
    Each pattern includes name, description, kind (pattern or anti-pattern), story, taxonomy, and metadata.
    
    Returns:
        List[dict]: Array of pattern objects with fields: id, name, description, kind, story, taxonomy, created_at, updated_at
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, kind, story, taxonomy, created_at, updated_at
            FROM patterns
            ORDER BY created_at DESC
        """)

    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# GET /patterns/search (MUST come before /patterns/{pattern_id})
# -------------------------------------------------------------------------
@app.get("/patterns/search", tags=["Patterns"])
async def search_patterns(q: str = Query("", description="Search query - matches pattern name or description")):
    """Search patterns by name or description.
    
    Performs a case-insensitive wildcard search on pattern names and descriptions.
    Useful for autocomplete functionality in the frontend.
    
    Args:
        q (str): Search query string (supports LIKE wildcards)
    
    Returns:
        List[dict]: Matching patterns (max 50) with fields: id, name, description, kind
    """
    pool = get_pg_pool()
    search_term = f"%{q}%"
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, kind
            FROM patterns
            WHERE name ILIKE $1 OR description ILIKE $1
            ORDER BY name ASC
            LIMIT 50
        """, search_term)
    return [dict(r) for r in rows]

@app.get("/patterns/{pattern_id}", tags=["Patterns"])
async def get_pattern(
    pattern_id: int
):
    """Retrieve a single pattern by ID.
    
    Returns the complete pattern definition including story and taxonomy metadata.
    
    Args:
        pattern_id (int): The pattern ID
    
    Returns:
        dict: Pattern object with fields: id, name, description, kind, story, taxonomy, created_at, updated_at
    
    Raises:
        404: If pattern not found
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, name, description, kind, story, taxonomy, created_at, updated_at
            FROM patterns
            WHERE id = $1
            """,
            pattern_id
        )
    if not row:
        raise HTTPException(status_code=404, detail=f"Pattern {pattern_id} not found")
    return dict(row)

@app.post("/patterns", tags=["Patterns"])
async def create_pattern(pattern: PatternCreate):
    """Create a new pattern.
    
    Creates a new pattern definition with name, description, and kind.
    Kind must be either 'pattern' or 'anti-pattern'.
    Story and taxonomy fields are optional metadata.
    
    Args:
        pattern (PatternCreate): Pattern data with required fields: name, description, kind
    
    Returns:
        dict: Created pattern object with generated id and timestamps
    
    Raises:
        422: Invalid request body
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO patterns (name, description, kind, story, taxonomy)
            VALUES ($1, $2, $3, $4, $5)
            RETURNING id, name, description, kind, story, taxonomy, created_at, updated_at
            """,
            pattern.name,
            pattern.description,
            pattern.kind,
            pattern.story,
            pattern.taxonomy
        )
        return dict(row)

@app.put("/patterns/{pattern_id}", tags=["Patterns"])
async def update_pattern(pattern_id: int, patch: PatternUpdate):
    """Update an existing pattern.
    
    Updates one or more fields of a pattern. Only provided fields are updated;
    omitted fields retain their current values.
    
    Args:
        pattern_id (int): The pattern ID
        patch (PatternUpdate): Fields to update (all optional)
    
    Returns:
        dict: Updated pattern object
    
    Raises:
        404: Pattern not found
        422: Invalid request body
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE patterns
            SET 
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                kind = COALESCE($3, kind),
                story = COALESCE($4, story),
                taxonomy = COALESCE($5, taxonomy),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $6
            RETURNING id, name, description, kind, story, taxonomy, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.kind,
            patch.story,
            patch.taxonomy,
            pattern_id
        )
        if not row:
            raise HTTPException(status_code=404, detail=f"Pattern {pattern_id} not found")
        return dict(row)

@app.delete("/patterns/{pattern_id}", tags=["Patterns"])
async def delete_pattern(pattern_id: int):
    """Delete a pattern.
    
    Permanently deletes a pattern and all associated data.
    
    Args:
        pattern_id (int): The pattern ID
    
    Returns:
        dict: Confirmation with deleted_id
    
    Raises:
        404: Pattern not found
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM patterns WHERE id = $1", pattern_id
        )
        # asyncpg returns: "DELETE 1" or "DELETE 0"
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail=f"Pattern {pattern_id} not found")
    return {"status": "ok", "deleted_id": pattern_id}

# -------------------------------------------------------------------------
# Cards CRUD
# -------------------------------------------------------------------------
@app.get("/cards", tags=["Cards"])
async def get_cards():
    """Get all cards with pattern information."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT 
                c.id, c.name, c.description, c.story, c.order_index, 
                c.domain, c.audience, c.maturity, c.pattern_id, 
                c.created_at, c.updated_at,
                p.name as pattern_name
            FROM cards c
            LEFT JOIN patterns p ON c.pattern_id = p.id
            ORDER BY c.created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/cards", tags=["Cards"])
async def create_card(card: CardCreate):
    """Create a new card."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # Verify pattern exists
        pattern_exists = await conn.fetchval(
            "SELECT id FROM patterns WHERE id = $1", card.pattern_id
        )
        if not pattern_exists:
            raise HTTPException(status_code=400, detail="Pattern not found")
        
        row = await conn.fetchrow(
            """
            INSERT INTO cards (name, description, pattern_id, story, order_index, domain, audience, maturity)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id, name, description, story, order_index, domain, audience, maturity, pattern_id, created_at, updated_at
            """,
            card.name,
            card.description,
            card.pattern_id,
            card.story,
            card.order_index,
            card.domain,
            card.audience,
            card.maturity
        )
        return dict(row)

@app.get("/cards/{card_id}", tags=["Cards"])
async def get_card(card_id: str):
    """Get a single card."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT 
                c.id, c.name, c.description, c.story, c.order_index, 
                c.domain, c.audience, c.maturity, c.pattern_id, 
                c.created_at, c.updated_at,
                p.name as pattern_name
            FROM cards c
            LEFT JOIN patterns p ON c.pattern_id = p.id
            WHERE c.id = $1
            """,
            card_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Card not found")
    return dict(row)

@app.get("/cards/{card_id}/story", tags=["Cards"])
async def get_card_story(card_id: str):
    """Get only the raw markdown story for a card."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        story = await conn.fetchval(
            "SELECT story FROM cards WHERE id = $1",
            card_id
        )
    if story is None:
        raise HTTPException(status_code=404, detail="Card not found")
    return {"story": story}

@app.put("/cards/{card_id}", tags=["Cards"])
async def update_card(card_id: str, patch: CardUpdate):
    """Update a card."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # Verify pattern exists if updating pattern_id
        if patch.pattern_id is not None:
            pattern_exists = await conn.fetchval(
                "SELECT id FROM patterns WHERE id = $1", patch.pattern_id
            )
            if not pattern_exists:
                raise HTTPException(status_code=400, detail="Pattern not found")
        
        row = await conn.fetchrow(
            """
            UPDATE cards
            SET 
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                pattern_id = COALESCE($3, pattern_id),
                story = COALESCE($4, story),
                order_index = COALESCE($5, order_index),
                domain = COALESCE($6, domain),
                audience = COALESCE($7, audience),
                maturity = COALESCE($8, maturity),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $9
            RETURNING id, name, description, story, order_index, domain, audience, maturity, pattern_id, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.pattern_id,
            patch.story,
            patch.order_index,
            patch.domain,
            patch.audience,
            patch.maturity,
            card_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Card not found")
        return dict(row)

@app.delete("/cards/{card_id}", tags=["Cards"])
async def delete_card(card_id: str):
    """Delete a card."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM cards WHERE id = $1", card_id
        )
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Card not found")
    return {"status": "ok", "deleted_id": card_id}

@app.get("/patterns/{pattern_id}/cards", tags=["Cards"])
async def get_pattern_cards(pattern_id: int):
    """Get all cards for a specific pattern."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, story, order_index, domain, audience, maturity, pattern_id, created_at, updated_at
            FROM cards
            WHERE pattern_id = $1
            ORDER BY order_index ASC, created_at DESC
        """, pattern_id)
    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# Paths CRUD
# -------------------------------------------------------------------------
@app.get("/paths")
async def get_paths():
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, yaml, created_at, updated_at
            FROM paths
            ORDER BY created_at DESC
        """)
    
    result = []
    for row in rows:
        r = dict(row)
        # Parse yaml field if it exists
        if r.get('yaml'):
            try:
                r['yaml'] = json.loads(r['yaml'])
            except:
                pass
        result.append(r)
    return result

@app.post("/paths", tags=["Paths"])
async def create_path(path: PathCreate):
    pool = get_pg_pool()
    
    # Build YAML structure - pass through frontend data as-is
    yaml_data = {
        "nodes": [n.model_dump() for n in path.nodes],
        "edges": [e.model_dump() for e in path.edges]
    }
    
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO paths (name, yaml)
            VALUES ($1, $2)
            RETURNING id, name, yaml, created_at, updated_at
            """,
            path.name,
            json.dumps(yaml_data)
        )
        r = dict(row)
        if r.get('yaml'):
            r['yaml'] = json.loads(r['yaml'])
        return r

@app.get("/paths/{path_id}")
async def get_path(path_id: int):
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, yaml, created_at, updated_at FROM paths WHERE id = $1",
            path_id
        )
    
    if not row:
        raise HTTPException(status_code=404, detail="Path not found")
    
    r = dict(row)
    if r.get('yaml'):
        try:
            r['yaml'] = json.loads(r['yaml'])
        except:
            pass
    return r

@app.put("/paths/{path_id}", tags=["Paths"])
async def update_path(path_id: int, patch: PathUpdate):
    pool = get_pg_pool()
    
    # Build updated YAML if any data provided
    yaml_data = None
    if patch.nodes is not None or patch.edges is not None or patch.youAreHere is not None:
        # Fetch current data first
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT yaml FROM paths WHERE id = $1", path_id
            )
        
        if not row:
            raise HTTPException(status_code=404, detail="Path not found")
        
        current_yaml = {}
        if row['yaml']:
            try:
                current_yaml = json.loads(row['yaml'])
            except:
                pass
        
        # Update with new values - pass through frontend data as-is
        if patch.nodes is not None:
            current_yaml['nodes'] = [n.model_dump() for n in patch.nodes]
        if patch.edges is not None:
            current_yaml['edges'] = [e.model_dump() for e in patch.edges]
        if patch.youAreHere is not None:
            current_yaml['youAreHere'] = patch.youAreHere
        
        yaml_data = json.dumps(current_yaml)
    
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE paths
            SET 
                name = COALESCE($1, name),
                yaml = COALESCE($2, yaml),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $3
            RETURNING id, name, yaml, created_at, updated_at
            """,
            patch.name,
            yaml_data,
            path_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Path not found")
        
        r = dict(row)
        if r.get('yaml'):
            try:
                r['yaml'] = json.loads(r['yaml'])
            except:
                pass
        return r

@app.delete("/paths/{path_id}", tags=["Paths"])
async def delete_path(path_id: int):
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM paths WHERE id = $1", path_id
        )
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Path not found")
    return {"status": "ok", "deleted_id": path_id}

# -------------------------------------------------------------------------
# Threats CRUD
# -------------------------------------------------------------------------
@app.get("/threats", tags=["Threats"])
async def get_threats():
    """Get all threats for the active model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, domain, tag, version, probability, damage_description,
                   spoofing, tampering, repudiation, information_disclosure, 
                   denial_of_service, elevation_of_privilege, mitigation_level, 
                   disabled, model_id, created_at, updated_at
            FROM threat.vthreats
            ORDER BY created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/threats", tags=["Threats"])
async def create_threat(threat: ThreatCreate):
    """Create a new threat with optional card association."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO threat.threats 
            (name, description, domain, tag, probability, damage_description,
             spoofing, tampering, repudiation, information_disclosure,
             denial_of_service, elevation_of_privilege, mitigation_level, disabled, model_id, card_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
            RETURNING id, name, description, domain, tag, version, probability, damage_description,
                      spoofing, tampering, repudiation, information_disclosure,
                      denial_of_service, elevation_of_privilege, mitigation_level,
                      disabled, model_id, card_id, created_at, updated_at
            """,
            threat.name,
            threat.description,
            threat.domain,
            threat.tag,
            threat.probability,
            threat.damage_description,
            threat.spoofing,
            threat.tampering,
            threat.repudiation,
            threat.information_disclosure,
            threat.denial_of_service,
            threat.elevation_of_privilege,
            threat.mitigation_level,
            threat.disabled,
            threat.model_id,
            threat.card_id
        )
        
        return dict(row)

@app.get("/threats/search", tags=["Threats"])
async def search_threats(q: str = Query("")):
    """Search threats by name or description."""
    pool = get_pg_pool()
    search_term = f"%{q}%"
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, probability, mitigation_level
            FROM threat.threats
            WHERE name ILIKE $1 OR description ILIKE $1
            ORDER BY name ASC
            LIMIT 50
        """, search_term)
    return [dict(r) for r in rows]

@app.get("/threats/{threat_id}", tags=["Threats"])
async def get_threat(threat_id: int):
    """Get a single threat with optional card details."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, name, description, domain, tag, version, probability, damage_description,
                   spoofing, tampering, repudiation, information_disclosure,
                   denial_of_service, elevation_of_privilege, mitigation_level,
                   disabled, model_id, card_id, created_at, updated_at
            FROM threat.threats
            WHERE id = $1
            """,
            threat_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Threat not found")
        
        threat_dict = dict(row)
        
        # Fetch card details if card_id is present
        if threat_dict.get('card_id'):
            card_row = await conn.fetchrow(
                """
                SELECT id, name, description, story, order_index,
                       domain, audience, maturity, pattern_id
                FROM public.cards
                WHERE id = $1
                """,
                threat_dict['card_id']
            )
            threat_dict['card'] = dict(card_row) if card_row else None
        
        return threat_dict

@app.put("/threats/{threat_id}", tags=["Threats"])
async def update_threat(threat_id: int, patch: ThreatUpdate):
    """Update a threat and optionally update associated cards."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        updates = []
        params = []
        param_count = 1
        
        if patch.name is not None:
            updates.append(f"name = ${param_count}")
            params.append(patch.name)
            param_count += 1
        if patch.description is not None:
            updates.append(f"description = ${param_count}")
            params.append(patch.description)
            param_count += 1
        if patch.domain is not None:
            updates.append(f"domain = ${param_count}")
            params.append(patch.domain)
            param_count += 1
        if patch.tag is not None:
            updates.append(f"tag = ${param_count}")
            params.append(patch.tag)
            param_count += 1
        if patch.probability is not None:
            updates.append(f"probability = ${param_count}")
            params.append(patch.probability)
            param_count += 1
        if patch.damage_description is not None:
            updates.append(f"damage_description = ${param_count}")
            params.append(patch.damage_description)
            param_count += 1
        if patch.spoofing is not None:
            updates.append(f"spoofing = ${param_count}")
            params.append(patch.spoofing)
            param_count += 1
        if patch.tampering is not None:
            updates.append(f"tampering = ${param_count}")
            params.append(patch.tampering)
            param_count += 1
        if patch.repudiation is not None:
            updates.append(f"repudiation = ${param_count}")
            params.append(patch.repudiation)
            param_count += 1
        if patch.information_disclosure is not None:
            updates.append(f"information_disclosure = ${param_count}")
            params.append(patch.information_disclosure)
            param_count += 1
        if patch.denial_of_service is not None:
            updates.append(f"denial_of_service = ${param_count}")
            params.append(patch.denial_of_service)
            param_count += 1
        if patch.elevation_of_privilege is not None:
            updates.append(f"elevation_of_privilege = ${param_count}")
            params.append(patch.elevation_of_privilege)
            param_count += 1
        if patch.mitigation_level is not None:
            updates.append(f"mitigation_level = ${param_count}")
            params.append(patch.mitigation_level)
            param_count += 1
        if patch.disabled is not None:
            updates.append(f"disabled = ${param_count}")
            params.append(patch.disabled)
            param_count += 1
        if patch.card_id is not None:
            updates.append(f"card_id = ${param_count}")
            params.append(patch.card_id)
            param_count += 1
        
        # Always update timestamp
        updates.append(f"updated_at = CURRENT_TIMESTAMP")
        params.append(threat_id)
        
        # Build and execute update query
        query = f"""UPDATE threat.threats
                   SET {', '.join(updates)}
                   WHERE id = ${param_count}
                   RETURNING id, name, description, domain, tag, version, probability, damage_description,
                             spoofing, tampering, repudiation, information_disclosure,
                             denial_of_service, elevation_of_privilege, mitigation_level,
                             disabled, model_id, card_id, created_at, updated_at"""
        row = await conn.fetchrow(query, *params)
        
        if not row:
            raise HTTPException(status_code=404, detail="Threat not found")
        
        threat_dict = dict(row)
        
        return threat_dict

@app.delete("/threats/{threat_id}", tags=["Threats"])
async def delete_threat(threat_id: int):
    """Delete a threat."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM threat.threats WHERE id = $1", threat_id
        )
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Threat not found")
    return {"status": "ok", "deleted_id": threat_id}

# =========================================================================
# STUB: Current logged-in user (replace with session management)
# =========================================================================
CURRENT_USER_ID = "4da53331-d976-4512-a215-ed756612a8e0"

# -------------------------------------------------------------------------
# Models CRUD
# -------------------------------------------------------------------------
@app.get("/models", tags=["Models"])
async def get_models():
    """Get all models."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT 
                m.id, m.name, m.version, m.author, m.category, m.keywords, m.description, m.product_id, m.created_at, m.updated_at,
                p.intended_use,
                o.name as org_name
            FROM threat.models m
            LEFT JOIN public.products p ON m.product_id = p.id
            LEFT JOIN public.orgs o ON p.org_id = o.id
            ORDER BY m.created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/models", tags=["Models"])
async def create_model(model: ModelCreate):
    """Create a new model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO threat.models (name, version, author, company, category, keywords, description)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            RETURNING id, name, version, author, company, category, keywords, description, created_at, updated_at
            """,
            model.name,
            model.version,
            model.author,
            model.company,
            model.category,
            model.keywords,
            model.description
        )
        return dict(row)

@app.get("/models/{model_id}", tags=["Models"])
async def get_model(model_id: int):
    """Get a single model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT 
                m.id, m.name, m.version, m.author, m.category, m.keywords, m.description, m.product_id, m.created_at, m.updated_at,
                p.intended_use,
                o.name as org_name
            FROM threat.models m
            LEFT JOIN public.products p ON m.product_id = p.id
            LEFT JOIN public.orgs o ON p.org_id = o.id
            WHERE m.id = $1
        """, model_id)
    if not row:
        raise HTTPException(status_code=404, detail="Model not found")
    return dict(row)

@app.put("/models/{model_id}", tags=["Models"])
async def update_model(model_id: int, patch: ModelUpdate):
    """Update a model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE threat.models
            SET 
                name = COALESCE($1, name),
                version = COALESCE($2, version),
                author = COALESCE($3, author),
                company = COALESCE($4, company),
                category = COALESCE($5, category),
                keywords = COALESCE($6, keywords),
                description = COALESCE($7, description)
            WHERE id = $8
            RETURNING id, name, version, author, company, category, keywords, description, product_id, created_at, updated_at
            """,
            patch.name,
            patch.version,
            patch.author,
            patch.company,
            patch.category,
            patch.keywords,
            patch.description,
            model_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Model not found")
        return dict(row)

@app.delete("/models/{model_id}", tags=["Models"])
async def delete_model(model_id: int):
    """Delete a model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM threat.models WHERE id = $1", model_id)
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Model not found")
    return {"status": "ok", "deleted_id": model_id}

@app.post("/models/{model_id}/activate", tags=["Models"])
async def activate_model(model_id: int):
    """Set model as active for the current user."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # Verify model exists
        model_exists = await conn.fetchval(
            "SELECT id FROM threat.models WHERE id = $1", model_id
        )
        if not model_exists:
            raise HTTPException(status_code=404, detail="Model not found")
        
        # Get user (stub user for now)
        user_id = CURRENT_USER_ID
        user_exists = await conn.fetchval(
            "SELECT id FROM public.users WHERE id = $1", user_id
        )
        if not user_exists:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Upsert: insert new active model or update if user already has one
        await conn.execute(
            """
            INSERT INTO public.active_models (user_id, model_id) 
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE 
            SET model_id = $2, updated_at = CURRENT_TIMESTAMP
            """,
            user_id,
            model_id
        )
    return {"status": "ok", "user_id": user_id, "model_id": model_id}

@app.get("/active-model", tags=["Models"])
async def get_active_model():
    """Get the active model for the current user."""
    pool = get_pg_pool()
    user_id = CURRENT_USER_ID
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT model_id FROM public.active_models WHERE user_id = $1",
            user_id
        )
    if not row:
        return {"model_id": None}
    return {"model_id": row["model_id"]}

# -------------------------------------------------------------------------
# Assets CRUD
# -------------------------------------------------------------------------
@app.get("/assets", tags=["Assets"])
async def get_assets():
    """Get all assets for the active model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, tag, version, fixed_value, fixed_value_period, recurring_value, 
                   include_fixed_value, include_recurring_value, yearly_value, disabled, model_id, created_at, updated_at
            FROM threat.vassets
            ORDER BY created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/assets", tags=["Assets"])
async def create_asset(asset: AssetCreate):
    """Create a new asset."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO threat.assets (name, description, tag, version, fixed_value, fixed_value_period, 
                                     recurring_value, include_fixed_value, include_recurring_value, disabled, model_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            RETURNING id, name, description, tag, version, fixed_value, fixed_value_period, recurring_value,
                     include_fixed_value, include_recurring_value, yearly_value, disabled, model_id, created_at, updated_at
            """,
            asset.name,
            asset.description,
            asset.tag,
            asset.version,
            asset.fixed_value,
            asset.fixed_value_period,
            asset.recurring_value,
            asset.include_fixed_value,
            asset.include_recurring_value,
            asset.disabled,
            asset.model_id
        )
        return dict(row)

@app.get("/assets/{asset_id}", tags=["Assets"])
async def get_asset(asset_id: int):
    """Get a single asset."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, description, tag, version, fixed_value, fixed_value_period, recurring_value, include_fixed_value, include_recurring_value, yearly_value, disabled, model_id, created_at, updated_at FROM threat.assets WHERE id = $1",
            asset_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Asset not found")
    return dict(row)

@app.put("/assets/{asset_id}", tags=["Assets"])
async def update_asset(asset_id: int, patch: AssetUpdate):
    """Update an asset."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE threat.assets
            SET 
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                tag = COALESCE($3, tag),
                version = COALESCE($4, version),
                fixed_value = COALESCE($5, fixed_value),
                fixed_value_period = COALESCE($6, fixed_value_period),
                recurring_value = COALESCE($7, recurring_value),
                include_fixed_value = COALESCE($8, include_fixed_value),
                include_recurring_value = COALESCE($9, include_recurring_value),
                disabled = COALESCE($10, disabled)
            WHERE id = $11
            RETURNING id, name, description, tag, version, fixed_value, fixed_value_period, recurring_value,
                     include_fixed_value, include_recurring_value, yearly_value, disabled, model_id, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.tag,
            patch.version,
            patch.fixed_value,
            patch.fixed_value_period,
            patch.recurring_value,
            patch.include_fixed_value,
            patch.include_recurring_value,
            patch.disabled,
            asset_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Asset not found")
        return dict(row)

@app.delete("/assets/{asset_id}", tags=["Assets"])
async def delete_asset(asset_id: int):
    """Delete an asset."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM threat.assets WHERE id = $1", asset_id)
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Asset not found")
    return {"status": "ok", "deleted_id": asset_id}

# -------------------------------------------------------------------------
# Vulnerabilities CRUD
# -------------------------------------------------------------------------
@app.get("/vulnerabilities", tags=["Vulnerabilities"])
async def get_vulnerabilities():
    """Get all vulnerabilities for the active model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, version, disabled, model_id, created_at, updated_at
            FROM threat.vvulnerabilities
            ORDER BY created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/vulnerabilities", tags=["Vulnerabilities"])
async def create_vulnerability(vulnerability: VulnerabilityCreate):
    """Create a new vulnerability."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO threat.vulnerabilities (name, description, disabled, model_id)
            VALUES ($1, $2, $3, $4)
            RETURNING id, name, description, version, disabled, model_id, created_at, updated_at
            """,
            vulnerability.name,
            vulnerability.description,
            vulnerability.disabled,
            vulnerability.model_id
        )
        return dict(row)

@app.get("/vulnerabilities/{vulnerability_id}", tags=["Vulnerabilities"])
async def get_vulnerability(vulnerability_id: int):
    """Get a single vulnerability."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, description, version, disabled, model_id, created_at, updated_at FROM threat.vulnerabilities WHERE id = $1",
            vulnerability_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Vulnerability not found")
    return dict(row)

@app.put("/vulnerabilities/{vulnerability_id}", tags=["Vulnerabilities"])
async def update_vulnerability(vulnerability_id: int, patch: VulnerabilityUpdate):
    """Update a vulnerability."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE threat.vulnerabilities
            SET 
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                disabled = COALESCE($3, disabled)
            WHERE id = $4
            RETURNING id, name, description, version, disabled, model_id, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.disabled,
            vulnerability_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Vulnerability not found")
        return dict(row)

@app.delete("/vulnerabilities/{vulnerability_id}", tags=["Vulnerabilities"])
async def delete_vulnerability(vulnerability_id: int):
    """Delete a vulnerability."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM threat.vulnerabilities WHERE id = $1", vulnerability_id)
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Vulnerability not found")
    return {"status": "ok", "deleted_id": vulnerability_id}

# -------------------------------------------------------------------------
# Countermeasures CRUD
# -------------------------------------------------------------------------
@app.get("/countermeasures", tags=["Countermeasures"])
async def get_countermeasures():
    """Get all countermeasures for the active model."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, version, yearly_cost, fixed_implementation_cost, fixed_cost_period, recurring_implementation_cost, include_fixed_cost, include_recurring_cost, implemented, disabled, model_id, created_at, updated_at
            FROM threat.vcountermeasures
            ORDER BY created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/countermeasures", tags=["Countermeasures"])
async def create_countermeasure(countermeasure: CountermeasureCreate):
    """Create a new countermeasure."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO threat.countermeasures (name, description, fixed_implementation_cost, fixed_cost_period, recurring_implementation_cost, include_fixed_cost, include_recurring_cost, implemented, disabled, model_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            RETURNING id, name, description, version, yearly_cost, fixed_implementation_cost, fixed_cost_period, recurring_implementation_cost, include_fixed_cost, include_recurring_cost, implemented, disabled, model_id, created_at, updated_at
            """,
            countermeasure.name,
            countermeasure.description,
            countermeasure.fixed_implementation_cost,
            countermeasure.fixed_cost_period,
            countermeasure.recurring_implementation_cost,
            countermeasure.include_fixed_cost,
            countermeasure.include_recurring_cost,
            countermeasure.implemented,
            countermeasure.disabled,
            countermeasure.model_id
        )
        return dict(row)

@app.get("/countermeasures/{countermeasure_id}", tags=["Countermeasures"])
async def get_countermeasure(countermeasure_id: int):
    """Get a single countermeasure."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, description, version, yearly_cost, fixed_implementation_cost, fixed_cost_period, recurring_implementation_cost, include_fixed_cost, include_recurring_cost, implemented, disabled, model_id, created_at, updated_at FROM threat.countermeasures WHERE id = $1",
            countermeasure_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Countermeasure not found")
    return dict(row)

@app.put("/countermeasures/{countermeasure_id}", tags=["Countermeasures"])
async def update_countermeasure(countermeasure_id: int, patch: CountermeasureUpdate):
    """Update a countermeasure."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE threat.countermeasures
            SET 
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                fixed_implementation_cost = COALESCE($3, fixed_implementation_cost),
                fixed_cost_period = COALESCE($4, fixed_cost_period),
                recurring_implementation_cost = COALESCE($5, recurring_implementation_cost),
                include_fixed_cost = COALESCE($6, include_fixed_cost),
                include_recurring_cost = COALESCE($7, include_recurring_cost),
                implemented = COALESCE($8, implemented),
                disabled = COALESCE($9, disabled)
            WHERE id = $10
            RETURNING id, name, description, version, yearly_cost, fixed_implementation_cost, fixed_cost_period, recurring_implementation_cost, include_fixed_cost, include_recurring_cost, implemented, disabled, model_id, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.fixed_implementation_cost,
            patch.fixed_cost_period,
            patch.recurring_implementation_cost,
            patch.include_fixed_cost,
            patch.include_recurring_cost,
            patch.implemented,
            patch.disabled,
            countermeasure_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Countermeasure not found")
        return dict(row)

@app.delete("/countermeasures/{countermeasure_id}", tags=["Countermeasures"])
async def delete_countermeasure(countermeasure_id: int):
    """Delete a countermeasure."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM threat.countermeasures WHERE id = $1", countermeasure_id)
        if result == "DELETE 0":
            raise HTTPException(status_code=404, detail="Countermeasure not found")
    return {"status": "ok", "deleted_id": countermeasure_id}

# -------------------------------------------------------------------------
# Organizations CRUD (with Market Size Stratification)
# -------------------------------------------------------------------------
@app.get("/orgs", tags=["Organizations"])
async def get_organizations():
    """Get all organizations with market size stratification.
    
    Returns organizations segmented by tier:
    - Tier 1: Enterprise (size > $500M) — Strategic players
    - Tier 2: Mid-Market (size $50M–$500M) — Established challengers
    - Tier 3: Startup (size < $50M) — Early-stage AI companies
    
    Size is computed as MAX(5 × estimated_annual_sales, 10 × funding).
    Each org also carries ``product_count``: the number of active products whose
    ``org_id`` points at it. This helps callers spot duplicate orgs when deciding
    which record to merge into.
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT o.id, o.name, o.description, o.stage, o.funding, o.date_funded, o.date_founded,
                   o.linkedin_company_url, o.content_source, o.category_id, o.content_url,
                   o.estimated_annual_sales, o.employees, o.headquarters, o.size, o.tier, o.arm, o.study_arm,
                   o.status_id, o.name_before_acquisition, o.close_send_date, o.close_sent,
                   o.created_at, o.updated_at,
                   COALESCE(pc.product_count, 0) AS product_count
            FROM public.orgs o
            LEFT JOIN (
                SELECT org_id, COUNT(*) AS product_count
                FROM public.products
                WHERE org_id IS NOT NULL AND deleted_at IS NULL
                GROUP BY org_id
            ) pc ON pc.org_id = o.id
            WHERE o.deleted_at IS NULL
            ORDER BY o.tier ASC, o.size DESC, o.created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/orgs", tags=["Organizations"])
async def create_organization(org: OrgCreate):
    """Create a new organization.
    
    Size and tier are automatically computed from estimated_annual_sales and funding.
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO public.orgs
            (name, description, stage, funding, date_funded, date_founded,
             linkedin_company_url, content_source, category_id, content_url,
             estimated_annual_sales, employees, headquarters, arm, study_arm,
             close_send_date, close_sent)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
            RETURNING id, name, description, stage, funding, date_funded, date_founded,
                      linkedin_company_url, content_source, category_id, content_url,
                      estimated_annual_sales, employees, headquarters, size, tier, arm, study_arm,
                      status_id, name_before_acquisition, close_send_date, close_sent,
                      created_at, updated_at
            """,
            org.name,
            org.description,
            org.stage,
            org.funding,
            org.date_funded,
            org.date_founded,
            org.linkedin_company_url,
            org.content_source,
            org.category_id,
            org.content_url,
            org.estimated_annual_sales,
            org.employees,
            org.headquarters,
            org.arm,
            org.study_arm,
            org.close_send_date,
            org.close_sent
        )
        return dict(row)

@app.get("/orgs/{org_id}", tags=["Organizations"])
async def get_organization(org_id: int):
    """Get a single organization with stratification data."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, name, description, stage, funding, date_funded, date_founded,
                   linkedin_company_url, content_source, category_id, content_url,
                   estimated_annual_sales, employees, headquarters, size, tier, arm, study_arm,
                   status_id, name_before_acquisition, close_send_date, close_sent,
                   created_at, updated_at
            FROM public.orgs
            WHERE id = $1 AND deleted_at IS NULL
            """,
            org_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Organization not found")
    return dict(row)

@app.put("/orgs/{org_id}", tags=["Organizations"])
async def update_organization(org_id: int, patch: OrgUpdate):
    """Update an organization.

    An explicitly supplied size (valuation) is stored as-is. The PAT-371 trigger
    keys off the UPDATE target list, so size is only added to the SET clause when
    the caller provides it; when size is omitted, the trigger derives size and
    tier from estimated_annual_sales and funding.
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        assignments = [
            "name = COALESCE($1, name)",
            "description = COALESCE($2, description)",
            "stage = COALESCE($3, stage)",
            "funding = COALESCE($4, funding)",
            "date_funded = COALESCE($5, date_funded)",
            "date_founded = COALESCE($6, date_founded)",
            "linkedin_company_url = COALESCE($7, linkedin_company_url)",
            "content_source = COALESCE($8, content_source)",
            "category_id = COALESCE($9, category_id)",
            "content_url = COALESCE($10, content_url)",
            "estimated_annual_sales = COALESCE($11, estimated_annual_sales)",
            "employees = COALESCE($12, employees)",
            "headquarters = COALESCE($13, headquarters)",
        ]
        args = [
            patch.name,
            patch.description,
            patch.stage,
            patch.funding,
            patch.date_funded,
            patch.date_founded,
            patch.linkedin_company_url,
            patch.content_source,
            patch.category_id,
            patch.content_url,
            patch.estimated_annual_sales,
            patch.employees,
            patch.headquarters,
        ]

        # status_id may be edited directly by the UI (e.g. manual override of a
        # status resolved by the Exa agent).
        assignments.append(f"status_id = COALESCE(${len(args) + 1}, status_id)")
        args.append(patch.status_id)

        # Prior name recorded when the org is acquired/renamed into its current name.
        assignments.append(f"name_before_acquisition = COALESCE(${len(args) + 1}, name_before_acquisition)")
        args.append(patch.name_before_acquisition)

        # Study arm (1/2/3), editable directly by the UI.
        assignments.append(f"arm = COALESCE(${len(args) + 1}, arm)")
        args.append(patch.arm)

        # Study arm label (control / treatment_1 / treatment_2) used as an
        # experiment identifier.
        assignments.append(f"study_arm = COALESCE(${len(args) + 1}, study_arm)")
        args.append(patch.study_arm)

        # Close CRM send tracking (PAT-380).
        assignments.append(f"close_send_date = COALESCE(${len(args) + 1}, close_send_date)")
        args.append(patch.close_send_date)

        assignments.append(f"close_sent = COALESCE(${len(args) + 1}, close_sent)")
        args.append(patch.close_sent)

        # Mention size only when the caller supplies it so the trigger can tell an
        # explicit valuation from a sales/funding-derived one.
        if patch.size is not None:
            args.append(patch.size)
            assignments.append(f"size = ${len(args)}")

        assignments.append("updated_at = CURRENT_TIMESTAMP")
        args.append(org_id)

        row = await conn.fetchrow(
            f"""
            UPDATE public.orgs
            SET {', '.join(assignments)}
            WHERE id = ${len(args)} AND deleted_at IS NULL
            RETURNING id, name, description, stage, funding, date_funded, date_founded,
                      linkedin_company_url, content_source, category_id, content_url,
                      estimated_annual_sales, employees, headquarters, size, tier, arm, study_arm,
                      status_id, name_before_acquisition, close_send_date, close_sent,
                      created_at, updated_at
            """,
            *args,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Organization not found")
        return dict(row)

@app.delete("/orgs/{org_id}", tags=["Organizations"])
async def delete_organization(org_id: int):
    """Delete (soft delete) an organization."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.orgs SET deleted_at = CURRENT_TIMESTAMP WHERE id = $1",
            org_id
        )
        if result == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Organization not found")
    return {"status": "ok", "deleted_id": org_id}

@app.post("/orgs/merge", tags=["Organizations"])
async def merge_organizations(request: OrgMergeRequest):
    """Merge duplicate organizations into a single target org.

    Every ``products``, ``people``, ``competitors``, and ``pattern_org_link``
    row that points at a source org is reassigned to ``target_org_id``, then
    the source orgs are permanently deleted from ``public.orgs``. The whole
    operation runs in a single transaction so a partial merge can never land.

    Raises:
        400: ``source_org_ids`` is empty or contains ``target_org_id``
        404: The target or one of the source orgs does not exist
    """
    if not request.source_org_ids:
        raise HTTPException(status_code=400, detail="source_org_ids must not be empty")

    target = int(request.target_org_id)
    sources = sorted({int(org_id) for org_id in request.source_org_ids})

    if target in sources:
        raise HTTPException(
            status_code=400,
            detail="target_org_id must not be one of source_org_ids",
        )

    pool = get_pg_pool()

    async with pool.acquire() as conn:
        existing = await conn.fetch(
            """
            SELECT id FROM public.orgs
            WHERE id = ANY($1::bigint[]) AND deleted_at IS NULL
            """,
            [target, *sources],
        )
        found = {row["id"] for row in existing}
        missing = [org_id for org_id in [target, *sources] if org_id not in found]
        if missing:
            raise HTTPException(
                status_code=404,
                detail=f"Organizations not found: {missing}",
            )

        async with conn.transaction():
            # products / people: plain repoint. Both FKs are ON DELETE SET NULL,
            # so repointing before the org delete preserves the association for
            # soft-deleted rows too (no deleted_at filter here).
            products_result = await conn.execute(
                """
                UPDATE public.products
                SET org_id = $1, updated_at = CURRENT_TIMESTAMP
                WHERE org_id = ANY($2::bigint[])
                """,
                target,
                sources,
            )
            people_result = await conn.execute(
                """
                UPDATE public.people
                SET org_id = $1, updated_at = CURRENT_TIMESTAMP
                WHERE org_id = ANY($2::bigint[])
                """,
                target,
                sources,
            )

            # competitors: both endpoints collapse onto the target, which can
            # collide with UNIQUE(company_id, competitor_id, product_id).
            # 1) Drop source rows that would become self-referential.
            await conn.execute(
                """
                DELETE FROM public.competitors
                WHERE id IN (
                    SELECT id FROM (
                        SELECT
                            id,
                            CASE WHEN company_id = ANY($2::bigint[]) THEN $1 ELSE company_id END AS mapped_company,
                            CASE WHEN competitor_id = ANY($2::bigint[]) THEN $1 ELSE competitor_id END AS mapped_competitor
                        FROM public.competitors
                        WHERE company_id = ANY($2::bigint[])
                           OR competitor_id = ANY($2::bigint[])
                    ) m
                    WHERE mapped_company = mapped_competitor
                )
                """,
                target,
                sources,
            )
            # 2) Drop source rows that would duplicate an existing target row or
            #    another source row, keeping the row already pointing at target.
            await conn.execute(
                """
                DELETE FROM public.competitors
                WHERE id IN (
                    SELECT id FROM (
                        SELECT
                            id,
                            ROW_NUMBER() OVER (
                                PARTITION BY
                                    CASE WHEN company_id = ANY($2::bigint[]) THEN $1 ELSE company_id END,
                                    CASE WHEN competitor_id = ANY($2::bigint[]) THEN $1 ELSE competitor_id END,
                                    product_id
                                ORDER BY
                                    (CASE WHEN company_id = $1 THEN 1 ELSE 0 END
                                     + CASE WHEN competitor_id = $1 THEN 1 ELSE 0 END) DESC,
                                    id ASC
                            ) AS rn,
                            (company_id = ANY($2::bigint[]) OR competitor_id = ANY($2::bigint[])) AS touches_source
                        FROM public.competitors
                        WHERE company_id = ANY($2::bigint[])
                           OR competitor_id = ANY($2::bigint[])
                           OR company_id = $1
                           OR competitor_id = $1
                    ) ranked
                    WHERE rn > 1 AND touches_source
                )
                """,
                target,
                sources,
            )
            # 3) Repoint both columns in one statement (now collision-free).
            competitors_result = await conn.execute(
                """
                UPDATE public.competitors
                SET company_id = CASE WHEN company_id = ANY($2::bigint[]) THEN $1 ELSE company_id END,
                    competitor_id = CASE WHEN competitor_id = ANY($2::bigint[]) THEN $1 ELSE competitor_id END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE company_id = ANY($2::bigint[]) OR competitor_id = ANY($2::bigint[])
                """,
                target,
                sources,
            )

            # pattern_org_link: PK is (pattern_id, org_id), so collapse source
            # links that would duplicate a target link or another source link.
            await conn.execute(
                """
                DELETE FROM public.pattern_org_link l
                WHERE l.org_id = ANY($2::bigint[])
                  AND (
                      EXISTS (
                          SELECT 1 FROM public.pattern_org_link t
                          WHERE t.pattern_id = l.pattern_id AND t.org_id = $1
                      )
                      OR EXISTS (
                          SELECT 1 FROM public.pattern_org_link t
                          WHERE t.pattern_id = l.pattern_id
                            AND t.org_id = ANY($2::bigint[])
                            AND t.org_id > l.org_id
                      )
                  )
                """,
                target,
                sources,
            )
            pattern_links_result = await conn.execute(
                """
                UPDATE public.pattern_org_link
                SET org_id = $1
                WHERE org_id = ANY($2::bigint[])
                """,
                target,
                sources,
            )

            await conn.execute(
                "DELETE FROM public.orgs WHERE id = ANY($1::bigint[])",
                sources,
            )

    updated = {
        "products": _asyncpg_rowcount(products_result),
        "people": _asyncpg_rowcount(people_result),
        "competitors": _asyncpg_rowcount(competitors_result),
        "pattern_org_link": _asyncpg_rowcount(pattern_links_result),
    }

    await log_event(
        pool,
        "ORG_MERGE",
        {
            "target_org_id": target,
            "merged_org_ids": sources,
            "updated": updated,
        },
    )

    return {
        "status": "ok",
        "target_org_id": target,
        "merged_org_ids": sources,
        "updated": updated,
    }

@app.post("/orgs/update-status", tags=["Organizations"])
async def update_org_statuses(request: OrgStatusUpdateRequest):
    """Resolve organization lifecycle status with the Exa agent and persist it.

    For each requested org this runs the ORG_STATUS agent flow:
    validateOrgId -> resolveOrgStatus (Exa agent research) -> updateOrgStatus.
    Only orgs whose resolved status is a known value and whose confidence meets
    ``confidence`` are written to public.orgs.status_id; set ``dry_run`` to
    resolve without writing.

    Returns per-org results plus a status summary for the frontend to display.
    """
    if not request.org_ids:
        raise HTTPException(status_code=400, detail="org_ids must not be empty")

    pool = get_pg_pool()
    results = []
    for org_id in request.org_ids:
        results.append(await run_org_status_flow(
            pool,
            org_id,
            confidence_threshold=request.confidence,
            dry_run=request.dry_run,
        ))

    summary = {"total": len(results)}
    for result in results:
        key = result.get("status", "error")
        summary[key] = summary.get(key, 0) + 1

    return {"results": results, "summary": summary}

# -------------------------------------------------------------------------
# Enterprise Risk (Organization-level SLE aggregation)
# -------------------------------------------------------------------------
@app.get("/enterprise-risk/{org_id}", tags=["Organizations"])
async def get_enterprise_risk(org_id: int, limit: int = Query(5000, description="Maximum number of rows to return")):
    """Get organization-level SLE risk exposure across all models and products.
    
    Aggregates top 5 Single Loss Exposure (SLE) threats across all models and products
    belonging to the specified organization. Unlike the model-specific /bigpicture endpoint,
    this view provides enterprise-wide risk exposure.
    
    Args:
        org_id (int): Organization ID
        limit (int): Maximum number of rows to return (default: 5000)
    
    Returns:
        dict: Organization metadata and risk data including:
            - org_metadata: Organization details
            - threats: All threats for the org (up to limit)
    
    Raises:
        404: If organization not found
    """
    pool = get_pg_pool()
    
    # Verify org exists
    async with pool.acquire() as conn:
        org = await conn.fetchrow(
            "SELECT id, name, size, tier, funding, estimated_annual_sales FROM public.orgs WHERE id = $1 AND deleted_at IS NULL",
            org_id
        )
    
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    
    # Fetch enterprise risk data
    async with pool.acquire() as conn:
        threats = await conn.fetch(
            """
            SELECT
                threat_id,
                model_id,
                model_name,
                product_id,
                product_name,
                threat_tag,
                threat_name,
                damage_description,
                threat_probability,
                affected_asset_count,
                gross_sle,
                current_sle,
                current_mitigation_pct,
                current_residual_exposure_pct,
                target_sle,
                target_mitigation_pct,
                target_residual_exposure_pct,
                sle,
                sle_after_mitigation,
                rank_in_org
            FROM "ENTERPRISE_RISK_TOP_5_SLE"
            WHERE org_id_link = $1
            ORDER BY rank_in_org ASC
            LIMIT $2
            """,
            org_id,
            limit
        )
    
    return {
        "org_metadata": dict(org),
        "threats": [dict(r) for r in threats]
    }

# -------------------------------------------------------------------------
# Model Risk (model-level SLE aggregation)
# -------------------------------------------------------------------------
@app.get("/model-risk/{model_id}", tags=["Models"])
async def get_model_risk(model_id: int):
    """Threat impact for the model named in the path.

    public."THRIM" is pinned to the single row in public.active_models, so it
    reports whichever model happens to be active rather than the one being
    viewed. This resolves the model from its argument instead, via
    threat.threat_impact(model_id) - which also carries sle and
    sle_after_mitigation, so the caller need not re-derive them.

    Args:
        model_id (int): Model id from the URL

    Returns:
        List[dict]: One row per threat of that model, heaviest gross SLE first

    Raises:
        404: If the model does not exist
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        exists = await conn.fetchval("SELECT id FROM threat.models WHERE id = $1", model_id)
        if not exists:
            raise HTTPException(status_code=404, detail=f"Model {model_id} not found")
        rows = await conn.fetch(
            "SELECT * FROM threat.threat_impact($1::integer) "
            "ORDER BY gross_sle DESC NULLS LAST",
            model_id,
        )
    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# Products CRUD (FDA-Cleared AI-Enabled Medical Devices)
# -------------------------------------------------------------------------
@app.get("/products", tags=["Products"])
async def get_products():
    """Get all FDA-cleared AI medical device products."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # threat.models.product_id -> products.id is meant to be 1:1 (see
        # backend/db/AGENTS.MD) but is not enforced, and the live data can hold
        # more than one model for a product. Pick the most recently updated
        # model so the join still returns exactly one row per product; a plain
        # join fans the row out and crashes the page's keyed {#each} on p.id.
        rows = await conn.fetch("""
            SELECT p.id, p.date_of_final_decision, p.submission_number, p.device, p.intended_use, p.indications_for_use, 
                   COALESCE(o.name, '') AS company, p.panel, 
                   p.primary_product_code, p.product_contact_1, p.product_contact_2, p.product_contact_3,
                   p.device_description, p.superiority, p.competitors, p.org_id, p.process_flag,
                   p.close_send_date, p.close_sent, p.tag, p.sle_after_mitigation,
                   m.id AS model_id,
                   p.created_at, p.updated_at
            FROM public.products p
            LEFT JOIN public.orgs o ON p.org_id = o.id
            LEFT JOIN LATERAL (
                SELECT m.id
                FROM threat.models m
                WHERE m.product_id = p.id
                ORDER BY m.updated_at DESC, m.id DESC
                LIMIT 1
            ) m ON TRUE
            WHERE p.deleted_at IS NULL
            ORDER BY p.created_at DESC
        """)
    return [dict(r) for r in rows]

@app.post("/products", tags=["Products"])
async def create_product(product: ProductCreate):
    """Create a new FDA-cleared AI medical device product."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # Verify org exists if org_id provided
        if product.org_id is not None:
            org_exists = await conn.fetchval(
                "SELECT id FROM public.orgs WHERE id = $1", product.org_id
            )
            if not org_exists:
                raise HTTPException(status_code=400, detail="Organization not found")
        
        row = await conn.fetchrow(
            """
            INSERT INTO public.products 
            (date_of_final_decision, submission_number, device, intended_use, indications_for_use, panel,
             primary_product_code, product_contact_1, product_contact_2, product_contact_3,
             device_description, superiority, competitors, org_id, process_flag,
             close_send_date, close_sent, tag)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18)
            RETURNING id, date_of_final_decision, submission_number, device, intended_use, indications_for_use, panel,
                      primary_product_code, product_contact_1, product_contact_2, product_contact_3,
                      device_description, superiority, competitors, org_id, process_flag,
                      close_send_date, close_sent, tag, sle_after_mitigation, created_at, updated_at
            """,
            product.date_of_final_decision,
            product.submission_number,
            product.device,
            product.intended_use,
            product.indications_for_use,
            product.panel,
            product.primary_product_code,
            product.product_contact_1,
            product.product_contact_2,
            product.product_contact_3,
            product.device_description,
            product.superiority,
            product.competitors,
            product.org_id,
            product.process_flag,
            product.close_send_date,
            product.close_sent,
            product.tag
        )
        return dict(row)

@app.get("/products/{product_id}", tags=["Products"])
async def get_product(product_id: int):
    """Get a single FDA-cleared AI medical device product."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT p.id, p.date_of_final_decision, p.submission_number, p.device, p.intended_use, p.indications_for_use, 
                   COALESCE(o.name, '') AS company, p.panel,
                   p.primary_product_code, p.product_contact_1, p.product_contact_2, p.product_contact_3,
                   p.device_description, p.superiority, p.competitors, p.org_id,
                   p.close_send_date, p.close_sent, p.tag, p.sle_after_mitigation,
                   p.created_at, p.updated_at
            FROM public.products p
            LEFT JOIN public.orgs o ON p.org_id = o.id
            WHERE p.id = $1 AND p.deleted_at IS NULL
            """,
            product_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Product not found")
    return dict(row)

@app.put("/products/{product_id}", tags=["Products"])
async def update_product(product_id: int, patch: ProductUpdate):
    """Update an FDA-cleared AI medical device product."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        # Verify org exists if updating org_id
        if patch.org_id is not None:
            org_exists = await conn.fetchval(
                "SELECT id FROM public.orgs WHERE id = $1", patch.org_id
            )
            if not org_exists:
                raise HTTPException(status_code=400, detail="Organization not found")
        
        row = await conn.fetchrow(
            """
            UPDATE public.products
            SET 
                date_of_final_decision = COALESCE($1, date_of_final_decision),
                submission_number = COALESCE($2, submission_number),
                device = COALESCE($3, device),
                intended_use = COALESCE($4, intended_use),
                indications_for_use = COALESCE($5, indications_for_use),
                panel = COALESCE($6, panel),
                primary_product_code = COALESCE($7, primary_product_code),
                product_contact_1 = COALESCE($8, product_contact_1),
                product_contact_2 = COALESCE($9, product_contact_2),
                product_contact_3 = COALESCE($10, product_contact_3),
                device_description = COALESCE($11, device_description),
                superiority = COALESCE($12, superiority),
                competitors = COALESCE($13, competitors),
                org_id = COALESCE($14, org_id),
                process_flag = COALESCE($15, process_flag),
                close_send_date = COALESCE($16, close_send_date),
                close_sent = COALESCE($17, close_sent),
                tag = COALESCE($18, tag),
                sle_after_mitigation = COALESCE($19, sle_after_mitigation),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $20 AND deleted_at IS NULL
            RETURNING id, date_of_final_decision, submission_number, device, intended_use, indications_for_use, panel,
                      primary_product_code, product_contact_1, product_contact_2, product_contact_3,
                      device_description, superiority, competitors, org_id, process_flag,
                      close_send_date, close_sent, tag, sle_after_mitigation, created_at, updated_at
            """,
            patch.date_of_final_decision,
            patch.submission_number,
            patch.device,
            patch.intended_use,
            patch.indications_for_use,
            patch.panel,
            patch.primary_product_code,
            patch.product_contact_1,
            patch.product_contact_2,
            patch.product_contact_3,
            patch.device_description,
            patch.superiority,
            patch.competitors,
            patch.org_id,
            patch.process_flag,
            patch.close_send_date,
            patch.close_sent,
            patch.tag,
            patch.sle_after_mitigation,
            product_id
        )
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")
        return dict(row)

@app.delete("/products/{product_id}", tags=["Products"])
async def delete_product(product_id: int):
    """Delete an FDA-cleared AI medical device product (soft delete)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.products SET deleted_at = CURRENT_TIMESTAMP WHERE id = $1",
            product_id
        )
        if result == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Product not found")
    return {"status": "ok", "deleted_id": product_id}

# -------------------------------------------------------------------------
# People CRUD (public.people) — Product workspace
# -------------------------------------------------------------------------
@app.get("/people", tags=["People"])
async def get_people():
    """Get all people (guests)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, name, description, linkedin_url, job_description, content_source,
                   org_id, post_id, content_url, email, company_url,
                   close_mail_send_date, close_mail_sent, created_at, updated_at
            FROM public.people
            WHERE deleted_at IS NULL
            ORDER BY name ASC
        """)
    return [dict(r) for r in rows]

@app.post("/people", tags=["People"])
async def create_person(person: PersonCreate):
    """Create a new person (guest).

    Raises 409 (with the existing record's id) when ``name`` is already taken,
    so the client can navigate to the existing person instead of surfacing a 500.
    """
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        if person.org_id is not None:
            org_exists = await conn.fetchval(
                "SELECT id FROM public.orgs WHERE id = $1", person.org_id
            )
            if not org_exists:
                raise HTTPException(status_code=400, detail="Organization not found")

        try:
            row = await conn.fetchrow(
                """
                INSERT INTO public.people
                (name, description, linkedin_url, job_description, content_source,
                 org_id, post_id, content_url, email, company_url,
                 close_mail_send_date, close_mail_sent)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                RETURNING id, name, description, linkedin_url, job_description, content_source,
                          org_id, post_id, content_url, email, company_url,
                          close_mail_send_date, close_mail_sent, created_at, updated_at
                """,
                person.name,
                person.description,
                person.linkedin_url,
                person.job_description,
                person.content_source,
                person.org_id,
                person.post_id,
                person.content_url,
                person.email,
                person.company_url,
                person.close_mail_send_date,
                person.close_mail_sent,
            )
        except asyncpg.UniqueViolationError:
            # people_name_unique: return the existing record so the client can
            # offer a link to it instead of crashing.
            existing = await conn.fetchrow(
                "SELECT id, name FROM public.people WHERE name = $1",
                person.name,
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"Person '{person.name}' already exists",
                    "person_id": existing["id"] if existing else None,
                    "name": person.name,
                },
            )
        return dict(row)

@app.get("/people/{person_id}", tags=["People"])
async def get_person(person_id: int):
    """Get a single person (guest)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, name, description, linkedin_url, job_description, content_source,
                   org_id, post_id, content_url, email, company_url,
                   close_mail_send_date, close_mail_sent, created_at, updated_at
            FROM public.people
            WHERE id = $1 AND deleted_at IS NULL
            """,
            person_id
        )
    if not row:
        raise HTTPException(status_code=404, detail="Person not found")
    return dict(row)

@app.put("/people/{person_id}", tags=["People"])
async def update_person(person_id: int, patch: PersonUpdate):
    """Update a person (guest)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        if patch.org_id is not None:
            org_exists = await conn.fetchval(
                "SELECT id FROM public.orgs WHERE id = $1", patch.org_id
            )
            if not org_exists:
                raise HTTPException(status_code=400, detail="Organization not found")

        row = await conn.fetchrow(
            """
            UPDATE public.people
            SET
                name = COALESCE($1, name),
                description = COALESCE($2, description),
                linkedin_url = COALESCE($3, linkedin_url),
                job_description = COALESCE($4, job_description),
                content_source = COALESCE($5, content_source),
                org_id = COALESCE($6, org_id),
                post_id = COALESCE($7, post_id),
                content_url = COALESCE($8, content_url),
                email = COALESCE($9, email),
                company_url = COALESCE($10, company_url),
                close_mail_send_date = COALESCE($11, close_mail_send_date),
                close_mail_sent = COALESCE($12, close_mail_sent),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $13 AND deleted_at IS NULL
            RETURNING id, name, description, linkedin_url, job_description, content_source,
                      org_id, post_id, content_url, email, company_url,
                      close_mail_send_date, close_mail_sent, created_at, updated_at
            """,
            patch.name,
            patch.description,
            patch.linkedin_url,
            patch.job_description,
            patch.content_source,
            patch.org_id,
            patch.post_id,
            patch.content_url,
            patch.email,
            patch.company_url,
            patch.close_mail_send_date,
            patch.close_mail_sent,
            person_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Person not found")
        return dict(row)

@app.delete("/people/{person_id}", tags=["People"])
async def delete_person(person_id: int):
    """Delete a person (guest) (soft delete)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.people SET deleted_at = CURRENT_TIMESTAMP WHERE id = $1",
            person_id
        )
        if result == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Person not found")
    return {"status": "ok", "deleted_id": person_id}

# -------------------------------------------------------------------------
# Experiments CRUD + activation (PAT-380: Send to Close)
# -------------------------------------------------------------------------
_EXPERIMENT_COLUMNS = (
    "id, name, description, hypothesis, target, arm, email_header, email_header_status, "
    "close_smart_view_id, created_at, updated_at"
)


def _experiment_read_from_inputs(row, steps, product_ids):
    """Build an ExperimentRead-shaped dict from an inserted/updated row + inputs."""
    row = dict(row)
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row.get("description"),
        "hypothesis": row.get("hypothesis"),
        "target": row.get("target"),
        "arm": row["arm"],
        "email_header": row.get("email_header"),
        "email_header_status": row["email_header_status"],
        "close_smart_view_id": row.get("close_smart_view_id"),
        "steps": [
            {
                "position": s.position,
                "channel": s.channel,
                "content_id": s.content_id,
                "content_rev": s.content_rev,
            }
            for s in steps
        ],
        "product_ids": list(product_ids),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _runs_read(run_rows, step_rows, target_rows, send_rows):
    """Build ExperimentRunRead-shaped dicts with nested steps/targets/sends."""
    steps_by_run = {}
    for raw in step_rows:
        step = dict(raw)
        steps_by_run.setdefault(step["run_id"], []).append({
            "position": step["position"],
            "content_id": step.get("content_id"),
            "content_rev": step.get("content_rev"),
        })
    sends_by_target = {}
    for raw in send_rows:
        send = dict(raw)
        sends_by_target.setdefault(send["target_id"], []).append({
            "position": send["position"],
            "state": send["state"],
            "external_id": send.get("external_id"),
            "handed_off_at": _iso(send.get("handed_off_at")),
            "sent_at": _iso(send.get("sent_at")),
        })
    targets_by_run = {}
    for raw in target_rows:
        target = dict(raw)
        targets_by_run.setdefault(target["run_id"], []).append({
            "id": target["id"],
            "person_id": target.get("person_id"),
            "company_id": target.get("company_id"),
            "contact_id": target.get("contact_id"),
            "sends": sends_by_target.get(target["id"], []),
        })
    return [
        {
            "id": run["id"],
            "experiment_id": run["experiment_id"],
            "product_id": run["product_id"],
            "model_id": run.get("model_id"),
            "email_header_sent": run.get("email_header_sent", False),
            "steps": steps_by_run.get(run["id"], []),
            "targets": targets_by_run.get(run["id"], []),
            "created_at": _iso(run.get("created_at")),
        }
        for run in run_rows
    ]


@app.get("/experiments", tags=["Experiments"])
async def get_experiments():
    """List active experiments with nested steps and product membership."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_EXPERIMENT_COLUMNS} FROM public.experiment "
            "WHERE deleted_at IS NULL ORDER BY created_at DESC"
        )
        ids = [dict(r)["id"] for r in rows]
        step_rows = []
        link_rows = []
        if ids:
            step_rows = await conn.fetch(
                "SELECT experiment_id, position, channel, content_id, content_rev "
                "FROM public.experiment_step WHERE experiment_id = ANY($1::bigint[]) "
                "ORDER BY experiment_id, position",
                ids,
            )
            link_rows = await conn.fetch(
                "SELECT experiment_id, product_id FROM public.experiment_product "
                "WHERE experiment_id = ANY($1::bigint[]) ORDER BY experiment_id, product_id",
                ids,
            )
    return [_experiment_read(row, step_rows, link_rows) for row in rows]


@app.post("/experiments", tags=["Experiments"])
async def create_experiment(experiment: ExperimentCreate):
    """Create an experiment with its steps and product membership in one transaction."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        if experiment.product_ids:
            await _validate_products(conn, experiment.product_ids)
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO public.experiment
                (name, description, hypothesis, target, arm, email_header, email_header_status)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING id, name, description, hypothesis, target, arm, email_header,
                          email_header_status, close_smart_view_id, created_at, updated_at
                """,
                experiment.name,
                experiment.description,
                experiment.hypothesis,
                experiment.target,
                experiment.arm,
                experiment.email_header,
                experiment.email_header_status,
            )
            for step in experiment.steps:
                await conn.execute(
                    "INSERT INTO public.experiment_step "
                    "(experiment_id, position, channel, content_id, content_rev) "
                    "VALUES ($1, $2, $3, $4, $5)",
                    row["id"], step.position, step.channel, step.content_id, step.content_rev,
                )
            for product_id in experiment.product_ids:
                await conn.execute(
                    "INSERT INTO public.experiment_product (experiment_id, product_id) "
                    "VALUES ($1, $2) ON CONFLICT DO NOTHING",
                    row["id"], product_id,
                )
    return _experiment_read_from_inputs(row, experiment.steps, experiment.product_ids)


@app.get("/experiments/{experiment_id}", tags=["Experiments"])
async def get_experiment(experiment_id: int):
    """Get a single experiment with nested steps and product ids."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_EXPERIMENT_COLUMNS} FROM public.experiment "
            "WHERE id = $1 AND deleted_at IS NULL",
            experiment_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
        step_rows = await conn.fetch(
            "SELECT experiment_id, position, channel, content_id, content_rev "
            "FROM public.experiment_step WHERE experiment_id = $1 ORDER BY position",
            experiment_id,
        )
        link_rows = await conn.fetch(
            "SELECT experiment_id, product_id FROM public.experiment_product "
            "WHERE experiment_id = $1 ORDER BY product_id",
            experiment_id,
        )
    return _experiment_read(row, step_rows, link_rows)


@app.put("/experiments/{experiment_id}", tags=["Experiments"])
async def update_experiment(experiment_id: int, patch: ExperimentUpdate):
    """Update an experiment; replaces steps/product membership when supplied."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        if patch.product_ids is not None:
            await _validate_products(conn, patch.product_ids)
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE public.experiment
                SET name = COALESCE($1, name),
                    description = COALESCE($2, description),
                    hypothesis = COALESCE($3, hypothesis),
                    target = COALESCE($4, target),
                    arm = COALESCE($5, arm),
                    email_header = COALESCE($6, email_header),
                    email_header_status = COALESCE($7, email_header_status),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = $8 AND deleted_at IS NULL
                RETURNING id, name, description, hypothesis, target, arm, email_header,
                          email_header_status, close_smart_view_id, created_at, updated_at
                """,
                patch.name,
                patch.description,
                patch.hypothesis,
                patch.target,
                patch.arm,
                patch.email_header,
                patch.email_header_status,
                experiment_id,
            )
            if not row:
                raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
            if patch.steps is not None:
                await conn.execute(
                    "DELETE FROM public.experiment_step WHERE experiment_id = $1", experiment_id
                )
                for step in patch.steps:
                    await conn.execute(
                        "INSERT INTO public.experiment_step "
                        "(experiment_id, position, channel, content_id, content_rev) "
                        "VALUES ($1, $2, $3, $4, $5)",
                        experiment_id, step.position, step.channel, step.content_id, step.content_rev,
                    )
            if patch.product_ids is not None:
                await conn.execute(
                    "DELETE FROM public.experiment_product WHERE experiment_id = $1", experiment_id
                )
                for product_id in patch.product_ids:
                    await conn.execute(
                        "INSERT INTO public.experiment_product (experiment_id, product_id) "
                        "VALUES ($1, $2) ON CONFLICT DO NOTHING",
                        experiment_id, product_id,
                    )
        step_rows = await conn.fetch(
            "SELECT experiment_id, position, channel, content_id, content_rev "
            "FROM public.experiment_step WHERE experiment_id = $1 ORDER BY position",
            experiment_id,
        )
        link_rows = await conn.fetch(
            "SELECT experiment_id, product_id FROM public.experiment_product "
            "WHERE experiment_id = $1 ORDER BY product_id",
            experiment_id,
        )
    return _experiment_read(row, step_rows, link_rows)


@app.delete("/experiments/{experiment_id}", tags=["Experiments"])
async def delete_experiment(experiment_id: int):
    """Soft-delete an experiment."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE public.experiment SET deleted_at = CURRENT_TIMESTAMP "
            "WHERE id = $1 AND deleted_at IS NULL",
            experiment_id,
        )
        if result == "UPDATE 0":
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
    return {"status": "ok", "deleted_id": experiment_id}


async def _activate_product(conn, exp, steps, product_id, claimed_orgs):
    """Activate one experiment run for a single product (all-or-nothing).

    Close company and contact work is per org rather than per product: the first
    product of each org claims it and is recorded in ``claimed_orgs``, so a
    selection containing several products of the same org yields one Close
    company and one set of contacts instead of one per product. Later products of
    that org still get their own run and pinned steps, but carry no targets —
    which also keeps ``experiment_run_send`` free of duplicate sends.
    """
    result = {
        "product_id": product_id,
        "status": "failed",
        "run_id": None,
        "model_id": None,
        "company_id": None,
        "steps_pinned": 0,
        "steps_refused": 0,
        "targets": 0,
        "error": None,
    }
    try:
        async with conn.transaction():
            product_row = await conn.fetchrow(
                """
                SELECT p.id, p.device, p.competitors, p.superiority, p.intended_use,
                       p.date_of_final_decision, p.sle_after_mitigation, p.org_id,
                       o.name AS org_name, o.estimated_annual_sales, o.size, o.arm
                FROM public.products p
                LEFT JOIN public.orgs o ON p.org_id = o.id
                WHERE p.id = $1 AND p.deleted_at IS NULL
                """,
                product_id,
            )
            if not product_row:
                raise ValueError(f"Product {product_id} not found")
            product = dict(product_row)

            model_row = await conn.fetchrow(
                "SELECT id FROM threat.models WHERE product_id = $1 ORDER BY id DESC LIMIT 1",
                product_id,
            )
            model_id = dict(model_row)["id"] if model_row else None

            run_row = await conn.fetchrow(
                "INSERT INTO public.experiment_run (experiment_id, product_id, model_id) "
                "VALUES ($1, $2, $3) RETURNING id",
                exp["id"], product_id, model_id,
            )
            run_id = dict(run_row)["id"]
            result["run_id"] = run_id
            result["model_id"] = model_id

            # Pin steps from Sanity briefs, refusing unapproved content.
            pinned_positions = []
            for step in steps:
                brief = sanity_service.get_brief(step.get("content_id"))
                if not sanity_service.is_approved(brief):
                    result["steps_refused"] += 1
                    continue
                await conn.execute(
                    "INSERT INTO public.experiment_run_step "
                    "(run_id, position, content_id, content_rev) VALUES ($1, $2, $3, $4)",
                    run_id, step["position"], step.get("content_id"), (brief or {}).get("_rev"),
                )
                pinned_positions.append(step["position"])
            result["steps_pinned"] = len(pinned_positions)

            # Close company and contacts are per org: only the first product of
            # each org creates them, and that product's run owns the targets.
            org_id = product.get("org_id")
            owns_org = bool(org_id) and org_id not in claimed_orgs

            if owns_org:
                custom_fields = close_service.build_company_custom_field_payload(exp, product, product)
                company_id = await close_service.find_or_create_company(
                    product.get("org_name"), custom_fields
                )
                result["company_id"] = company_id

                people_rows = await conn.fetch(
                    "SELECT id, name, email, linkedin_url, job_description FROM public.people "
                    "WHERE org_id = $1 AND deleted_at IS NULL ORDER BY id",
                    org_id,
                )

                # Resolve each person to a Close contact (deduped inside the client).
                for person_row in people_rows:
                    person = dict(person_row)
                    contact_id = await close_service.create_contact(company_id, person)
                    await conn.execute(
                        "INSERT INTO public.experiment_run_target "
                        "(run_id, person_id, company_id, contact_id) VALUES ($1, $2, $3, $4)",
                        run_id, person["id"], company_id, contact_id,
                    )
                    result["targets"] += 1

                # Stamp the org and its people once, not once per product.
                await conn.execute(
                    "UPDATE public.orgs SET close_sent = true, close_send_date = CURRENT_TIMESTAMP "
                    "WHERE id = $1",
                    org_id,
                )
                await conn.execute(
                    "UPDATE public.people SET close_mail_sent = true, "
                    "close_mail_send_date = CURRENT_TIMESTAMP WHERE org_id = $1",
                    org_id,
                )

            # Seed pending hand-off state for every (target, pinned step) of this
            # run. A run that does not own its org has no targets, so this is a
            # no-op for it.
            for position in pinned_positions:
                await conn.execute(
                    "INSERT INTO public.experiment_run_send (target_id, position, state) "
                    "SELECT id, $2, 'pending' FROM public.experiment_run_target WHERE run_id = $1",
                    run_id, position,
                )

            # Stamp Close send tracking on the product itself.
            await conn.execute(
                "UPDATE public.products SET close_sent = true, close_send_date = CURRENT_TIMESTAMP "
                "WHERE id = $1",
                product_id,
            )
        result["status"] = "success"
        if owns_org:
            claimed_orgs[org_id] = result["run_id"]
    except HTTPException:
        raise
    except Exception as e:
        result["error"] = str(e)
        logger.warning(f"Failed to activate experiment for product {product_id}: {e}")
    return result


@app.post("/experiments/{experiment_id}/start", tags=["Experiments"])
async def start_experiment(experiment_id: int, request: StartExperimentRequest):
    """Activate an experiment for the selected products (Send to Close)."""
    if not request.product_ids:
        raise HTTPException(status_code=400, detail="product_ids must not be empty")

    pool = get_pg_pool()
    async with pool.acquire() as conn:
        exp_row = await conn.fetchrow(
            "SELECT id, name, arm, close_smart_view_id FROM public.experiment "
            "WHERE id = $1 AND deleted_at IS NULL",
            experiment_id,
        )
        if not exp_row:
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
        exp = dict(exp_row)

        step_rows = await conn.fetch(
            "SELECT position, channel, content_id, content_rev FROM public.experiment_step "
            "WHERE experiment_id = $1 ORDER BY position",
            experiment_id,
        )
        steps = [dict(s) for s in step_rows]
        if not steps:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Experiment has no steps to activate. Add at least one step "
                    "on the experiment edit page."
                ),
            )

        existing = await conn.fetch(
            "SELECT id FROM public.products WHERE id = ANY($1::bigint[]) AND deleted_at IS NULL",
            list(request.product_ids),
        )
        found = {dict(r)["id"] for r in existing}
        missing = [pid for pid in request.product_ids if pid not in found]
        if missing:
            raise HTTPException(status_code=400, detail=f"Product(s) not found: {missing}")

        # The Close smart view belongs to the experiment, not to a run: create it
        # on first activation and reuse it afterwards, so re-running an experiment
        # does not pile up duplicate views. Persisting the id also means later
        # runs need no Close call at all.
        smart_view_id = exp.get("close_smart_view_id")
        smart_view_error = None
        if not smart_view_id:
            try:
                smart_view_query = close_service.build_experiment_smart_view_query(exp["name"])
                created_view_id = await close_service.create_smart_view(exp["name"], smart_view_query)
                await conn.execute(
                    "UPDATE public.experiment SET close_smart_view_id = $1 WHERE id = $2",
                    created_view_id, experiment_id,
                )
                smart_view_id = created_view_id
            except Exception as e:
                smart_view_error = str(e)
                logger.warning(f"Could not create Close smart view for experiment {experiment_id}: {e}")

        # Close work is per org: the first product of each org claims it, so a
        # selection containing several products of one org does not fan out
        # duplicate companies, contacts or pending sends.
        claimed_orgs: Dict[int, int] = {}
        results = []
        for product_id in request.product_ids:
            results.append(await _activate_product(conn, exp, steps, product_id, claimed_orgs))

    success_count = sum(1 for r in results if r["status"] == "success")
    failure_count = len(results) - success_count
    # One company per org and one target per person, so count the distinct
    # companies and sum the per-org target counts instead of per-product ones.
    company_count = len({r["company_id"] for r in results if r.get("company_id")})
    contact_count = sum(int(r.get("targets") or 0) for r in results)

    await log_event(
        pool,
        "CLOSE_SEND_COMPLETE",
        {
            "experiment_id": experiment_id,
            "experiment_name": exp["name"],
            "smart_view_id": smart_view_id,
            "success_count": success_count,
            "failure_count": failure_count,
            "company_count": company_count,
            "contact_count": contact_count,
            "product_ids": list(request.product_ids),
        },
    )

    return {
        "experiment_id": experiment_id,
        "smart_view_id": smart_view_id,
        "smart_view_error": smart_view_error,
        "success": success_count,
        "failed": failure_count,
        "companies": company_count,
        "contacts": contact_count,
        "results": results,
    }


@app.get("/experiments/{experiment_id}/runs", tags=["Experiments"])
async def get_experiment_runs(experiment_id: int):
    """List the runs (with steps, targets and sends) for an experiment."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        exp = await conn.fetchrow(
            "SELECT id FROM public.experiment WHERE id = $1 AND deleted_at IS NULL",
            experiment_id,
        )
        if not exp:
            raise HTTPException(status_code=404, detail=f"Experiment {experiment_id} not found")
        run_rows = await conn.fetch(
            "SELECT id, experiment_id, product_id, model_id, email_header_sent, created_at "
            "FROM public.experiment_run WHERE experiment_id = $1 ORDER BY id",
            experiment_id,
        )
        run_ids = [dict(r)["id"] for r in run_rows]
        step_rows = []
        target_rows = []
        send_rows = []
        if run_ids:
            step_rows = await conn.fetch(
                "SELECT run_id, position, content_id, content_rev FROM public.experiment_run_step "
                "WHERE run_id = ANY($1::bigint[]) ORDER BY run_id, position",
                run_ids,
            )
            target_rows = await conn.fetch(
                "SELECT id, run_id, person_id, company_id, contact_id "
                "FROM public.experiment_run_target WHERE run_id = ANY($1::bigint[]) "
                "ORDER BY run_id, id",
                run_ids,
            )
            target_ids = [dict(t)["id"] for t in target_rows]
            if target_ids:
                send_rows = await conn.fetch(
                    "SELECT target_id, position, state, external_id, handed_off_at, sent_at "
                    "FROM public.experiment_run_send WHERE target_id = ANY($1::bigint[]) "
                    "ORDER BY target_id, position",
                    target_ids,
                )
    return _runs_read(run_rows, step_rows, target_rows, send_rows)

# -------------------------------------------------------------------------
# Statuses (Organization lifecycle lookup)
# -------------------------------------------------------------------------
@app.get("/statuses", tags=["Organizations"])
async def get_statuses():
    """List organization lifecycle statuses (public.statuses)."""
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, name FROM public.statuses ORDER BY id ASC")
    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# GET /views  (Mode-aware view registry)
# -------------------------------------------------------------------------
@app.get("/views", tags=["Views"])
async def get_views(
    mode: str = Query('explore', description="Filter views by mode: 'explore' or 'model'"),
    limit: int = Query(200, description="Maximum number of views to return")
):
    """Get all registered views filtered by application mode.
    
    Returns metadata about materialized views from the views_registry table.
    Views are organized by mode to support different application workflows:
    - **explore**: Views for pattern analysis and data exploration
    - **model**: Views for threat modeling and risk analysis
    
    Args:
        mode (str): Filter views by mode ('explore' or 'model', default: 'explore')
        limit (int): Maximum number of views to return (default: 200)
    
    Returns:
        List[dict]: Array of view metadata objects with fields:
            - id: View ID in registry
            - name: Human-readable view name
            - table_name: SQL table/view name for use with /query endpoint
            - description: Human-readable rule description
            - mode: Application mode ('explore' or 'model')
            - created_at: Creation timestamp
            - updated_at: Last update timestamp
    
    Raises:
        400: If mode is not 'explore' or 'model'
    
    Example:
        GET /views?mode=explore&limit=50
        Returns: [{"id": 1, "name": "List Organizations", "table_name": "LIST_ORGS", "mode": "explore", ...}]
    """
    if mode not in ['explore', 'model']:
        raise HTTPException(status_code=400, detail="Invalid mode. Must be 'explore' or 'model'")
    
    pool = get_pg_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, name, table_name, description, mode, created_at, updated_at
            FROM public.views_registry
            WHERE mode = $1
            ORDER BY updated_at DESC
            LIMIT $2
            """,
            mode,
            limit
        )
    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# GET /query/{table}  (Universal table reader)
# -------------------------------------------------------------------------
@app.get("/query/{table}", tags=["Query"])
async def query_table(
    table: str,
    limit: int = Query(10000, description="Maximum number of rows to return (default: 10000, max: 100000)")
):
    """Execute a universal query against any table or view.
    
    Dynamically queries any table or registered view by name. This endpoint
    provides flexible access to materialized views and database tables without
    requiring specific API endpoints for each view.
    
    Registered views can be discovered via the /views endpoint. Common examples:
    - LIST_ORGS: All organizations
    - LIST_PATTERNS: All patterns
    - THRIM: Threat impact and risk mitigation data
    - WCRT: Threats in specific models
    
    Args:
        table (str): Table or view name (alphanumeric, underscore, and hyphen allowed)
            - For registered views: use the table_name from /views response
            - Tables outside views_registry are not reachable
        limit (int): Maximum number of rows to return (default: 10000, max: 100000)
    
    Returns:
        List[dict]: Array of row objects from the query with all columns
    
    Raises:
        400: If table name is invalid (contains SQL injection characters) or query fails
    
    Security Notes:
        - Only views registered in public.views_registry are reachable
        - Table names are validated to contain only alphanumeric characters, underscores, and hyphens
        - LIMIT clause is enforced server-side with maximum of 100000 rows to prevent abuse
        - All queries use prepared statements via asyncpg
    
    Examples:
        GET /query/LIST_ORGS
        Returns: All orgs (up to 10000 rows)
        
        GET /query/patterns?limit=500
        Returns: Up to 500 patterns
    """
    pool = get_pg_pool()
    
    # Enforce maximum limit to prevent abuse
    max_limit = 100000
    if limit > max_limit:
        limit = max_limit
    if limit < 1:
        limit = 10000

    # Basic sanitization to block SQL injection
    # Allow alphanumeric, underscores, and hyphens
    if not table.replace("_", "").replace("-", "").isalnum():
        raise HTTPException(
            status_code=400,
            detail="Invalid table name - must contain only alphanumeric characters, underscores, and hyphens"
        )

    async with pool.acquire() as conn:
        # Only registered views are reachable. The name validation above blocks
        # injection; this blocks enumeration of arbitrary tables, which is what
        # made the endpoint an exfiltration path.
        registered = await conn.fetchval(
            "SELECT 1 FROM public.views_registry WHERE table_name = $1", table
        )
        if not registered:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"'{table}' is not a registered view. "
                    "List them with GET /views."
                ),
            )

        try:
            # View names are rule_codes (e.g., LIST_ORGS, THRIM)
            rows = await conn.fetch(f'SELECT * FROM "{table}" LIMIT {limit}')
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Query failed: {str(e)}. Verify table/view exists: {table}"
            )

    return [dict(r) for r in rows]

# -------------------------------------------------------------------------
# WebSocket → Pitboss (Real-time Communication)
# -------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint for real-time Pitboss supervisor communication.
    
    Provides bidirectional communication for LLM-driven rule execution and
    agent coordination. Supports both modern Message Protocol v1.1 (envelope-based)
    and legacy run_rule format for backwards compatibility.
    
    **Message Protocol v1.1 (Recommended)**
    
    Request format:
    ```json
    {
        "type": "request",
        "version": "1.1",
        "session_id": "sess-...",
        "request_id": "req-...",
        "verb": "RULE" | "CONTENT" | "GENERIC",
        "nextAgent": "agent-name",
        "decision": "yes" | "no" | null,
        "confidence": 0.0-1.0,
        "reason": "explanation",
        "messageBody": { ... }
    }
    ```
    
    Response format:
    ```json
    {
        "type": "response",
        "version": "1.1",
        "session_id": "sess-...",
        "request_id": "req-...",
        "verb": "...",
        "nextAgent": "next-agent-name",
        "decision": "...",
        "confidence": 0.0-1.0,
        "returnCode": 0 | 1 | -1,
        "messageBody": { ... }
    }
    ```
    
    **Legacy Format (Backwards Compatible)**
    
    Request:
    ```json
    {
        "type": "run_rule",
        "rule_code": "RULE_NAME",
        "rule_id": "123"
    }
    ```
    
    Features:
    - **HITL (Human-In-The-Loop)**: When decision="no", frontend handles approval loop
    - **Stateless**: Put-and-take message pattern enables distributed execution
    - **Mode Switching**: Supports workflow transitions between agents
    - **Error Handling**: Structured error responses with returnCode=-1
    
    Returns:
        WebSocket connection that echoes structured JSON messages
    """
    # Authenticate before accepting. This socket builds a PitbossSupervisor bound
    # to the live pool and can run LLM workflows that write, so it requires the
    # execute-agents capability rather than merely a valid token.
    if auth.auth_enabled():
        token = websocket.query_params.get("token", "")
        if not token:
            # A browser cannot set headers on a WebSocket handshake, so the token
            # is also accepted as a query parameter.
            scheme, _, header_token = websocket.headers.get(
                "authorization", ""
            ).partition(" ")
            token = header_token if scheme.lower() == "bearer" else ""
        try:
            claims = auth.decode_access_token(token)
        except auth.TokenError as exc:
            logger.warning(f"🔒 WebSocket rejected: {exc}")
            await websocket.close(code=1008)
            return
        if not auth.has_capability(claims.get("perm"), "E"):
            logger.warning(
                "🔒 WebSocket rejected: the execute-agents capability is required"
            )
            await websocket.close(code=1008)
            return

    await websocket.accept()
    logger.info("🔌 WebSocket connected")

    # Create Pitboss instance
    pitboss = PitbossSupervisor(db_connection=get_pg_pool(), websocket=websocket)
    logger.info("🧠 Pitboss instance created for WebSocket")

    try:
        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)

            # Routing: Message Protocol (v1.1) vs legacy "run_rule"
            if msg.get("type") in ["request", "response", "error"]:
                # New envelope-based protocol
                logger.info(f"📨 Received envelope: verb={msg.get('verb')}, nextAgent={msg.get('nextAgent')}")
                await pitboss.process_envelope(msg)
            elif msg.get("type") == "run_rule":
                # Legacy rule execution (still supported for backwards compatibility)
                await pitboss.process_rule_request(
                    rule_code=msg.get("rule_code"),
                    rule_id=msg.get("rule_id")
                )
            else:
                await websocket.send_json({"type": "echo", "message": msg})

    except WebSocketDisconnect:
        logger.info("🔌 WebSocket disconnected")
    finally:
        try:
            await websocket.close()
        except:
            pass

# -------------------------------------------------------------------------
# POST /log (System Logging & Diagnostics)
# -------------------------------------------------------------------------
@app.post("/log", tags=["System"], deprecated=True)
async def write_log(
    event: str = Query(..., description="Event name (e.g., 'pattern_created', 'model_activated')"),
    context: str = Query("{}", description="Optional JSON context as string")
):
    """DEPRECATED: record a system event to the audit log.

    Retained for existing callers. New code should log server-side with
    `log_event()` from `backend/pitboss/logging_util.py`, which is the single
    supported path and avoids an unauthenticated HTTP round trip.
    
    Writes an event to the system_log table for auditing, debugging, and monitoring.
    Each log entry includes the event name, optional context data, and a server-side timestamp.
    
    Args:
        event (str): Human-readable event description (e.g., "pattern_created", "model_activated")
        context (str): Optional JSON context string (default: "{}")
    
    Returns:
        dict: Confirmation with fields:
            - status: "ok"
            - event: The logged event name
    
    Example:
        POST /log?event=user_action&context={"action":"export_pdf","user_id":42}
        Returns: {"status": "ok", "event": "user_action"}
    """
    pool = get_pg_pool()
    try:
        # Parse context as JSON string
        context_obj = json.loads(context) if context else {}
    except json.JSONDecodeError:
        context_obj = {}
    
    # Route through the shared helper rather than writing raw SQL, per
    # backend/AGENTS.md. log_event swallows its own errors and returns a bool,
    # so this endpoint reports the outcome instead of raising.
    ok = await log_event(pool, event, context_obj)
    return {"status": "ok" if ok else "error", "event": event}

# -------------------------------------------------------------------------
# Authentication endpoints (PAT-419)
# -------------------------------------------------------------------------
def _session_payload(user: auth.AuthenticatedUser, session: Dict) -> Dict:
    """Shape a login or refresh response: who you are, plus the token pair."""
    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "permission": user.permission,
        },
        **session,
    }


@app.post("/auth/login", tags=["Auth"])
async def login(payload: LoginRequest):
    """Exchange an email and local password for a session.

    The local password path exists only for the seeded admin account; ordinary
    users authenticate through Supabase or GitHub. Set a password with
    `cd backend && python -m services.auth set-password <email>`.
    """
    pool = get_pg_pool()
    record = await auth.get_user_by_email(pool, payload.email)

    # One message for an unknown account and a wrong password alike: telling
    # them apart would confirm which addresses exist.
    invalid = HTTPException(status_code=401, detail="Invalid email or password")
    if not record:
        raise invalid

    row = await pool.fetchrow(
        "SELECT password_hash FROM public.users WHERE id = $1", record["id"]
    )
    if not row or not auth.verify_password(payload.password, row["password_hash"]):
        raise invalid

    user = await auth.load_user(pool, str(record["id"]))
    if not user:
        raise invalid

    session = await auth.create_session(pool, user)
    await log_event(pool, "AUTH_LOGIN", {"user_id": user.id, "method": "password"})
    return _session_payload(user, session)


@app.post("/auth/refresh", tags=["Auth"])
async def refresh_session(payload: RefreshRequest):
    """Rotate a refresh token into a new access/refresh pair.

    The presented token is revoked as part of the same operation, so a replayed
    token fails the second time.
    """
    pool = get_pg_pool()
    try:
        user_id = await auth.consume_refresh_token(pool, payload.refresh_token)
    except auth.TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    user = await auth.load_user(pool, user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Account no longer exists")

    return _session_payload(user, await auth.create_session(pool, user))


@app.post("/auth/logout", tags=["Auth"])
async def logout(payload: RefreshRequest):
    """Revoke the presented refresh token. Idempotent."""
    await auth.revoke_refresh_token(get_pg_pool(), payload.refresh_token)
    return {"status": "ok"}


@app.post("/auth/github/callback", tags=["Auth"])
async def github_callback(payload: GithubCallbackRequest):
    """Exchange a GitHub OAuth code for a session.

    The code-to-token exchange runs here rather than in the browser, so the
    client secret never reaches the client.
    """
    pool = get_pg_pool()
    try:
        email = await auth.verify_github_code(payload.code)
    except auth.TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    user = await auth.upsert_federated_user(pool, email, "github")
    session = await auth.create_session(pool, user)
    await log_event(pool, "AUTH_LOGIN", {"user_id": user.id, "method": "github"})
    return _session_payload(user, session)


@app.post("/auth/supabase", tags=["Auth"])
async def supabase_exchange(payload: SupabaseTokenRequest):
    """Exchange a Supabase access token for an application session.

    Supabase signs its access tokens with the project JWT secret, so the
    signature is verified locally rather than by calling the provider.
    """
    pool = get_pg_pool()
    try:
        email = auth.verify_supabase_token(payload.access_token)
    except auth.TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    user = await auth.upsert_federated_user(pool, email, "supabase")
    session = await auth.create_session(pool, user)
    await log_event(pool, "AUTH_LOGIN", {"user_id": user.id, "method": "supabase"})
    return _session_payload(user, session)


@app.get("/auth/me", tags=["Auth"])
async def whoami(request: Request):
    """The identity carried by the presented access token.

    Gated by the middleware, which leaves the decoded claims on request.state.
    """
    if not auth.auth_enabled():
        return {
            "authenticated": False,
            "detail": "Authentication is disabled: JWT_SECRET is not set.",
        }

    claims = getattr(request.state, "user", None)
    if not claims:
        raise HTTPException(status_code=401, detail="Missing bearer token")

    user = await auth.load_user(get_pg_pool(), claims["sub"])
    if not user:
        raise HTTPException(status_code=401, detail="Account no longer exists")

    return {
        "authenticated": True,
        "id": user.id,
        "email": user.email,
        "permission": user.permission,
    }


# -------------------------------------------------------------------------
# Final banner
# -------------------------------------------------------------------------
logger.info(f"""
==========================================
🔥 Pattern Factory API Ready
🐘 Database: {redact_dsn(POSTGRES_DSN)}
🌐 CORS origins: {', '.join(CORS_ORIGINS) or 'none configured'}
🔐 Authentication: {'enabled' if auth.auth_enabled() else 'DISABLED'}
📡 WebSocket: /ws
🔍 Query: /query/{{table}}
📚 Patterns: /patterns
==========================================
""")
