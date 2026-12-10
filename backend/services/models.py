"""
services/models.py
Pydantic request models for the Pattern Factory API.

All Create/Update request bodies used by the FastAPI endpoints in
services/api.py are defined here to keep api.py focused on routing
and database logic. When adding or altering database tables, update
the corresponding models in this file (see backend/db/AGENTS.md).
"""

from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


# -------------------------------------------------------------------------
# Authentication (PAT-419)
# -------------------------------------------------------------------------
class LoginRequest(BaseModel):
    """Exchange a local email and password for a session (POST /auth/login).

    The local password path exists only for the seeded admin account; ordinary
    users authenticate through Supabase or GitHub.
    """
    email: str
    password: str


class RefreshRequest(BaseModel):
    """Rotate or revoke a refresh token (POST /auth/refresh, POST /auth/logout)."""
    refresh_token: str


class GithubCallbackRequest(BaseModel):
    """Exchange a GitHub OAuth code for a session (POST /auth/github/callback)."""
    code: str


class SupabaseTokenRequest(BaseModel):
    """Exchange a Supabase access token for a session (POST /auth/supabase)."""
    access_token: str


# -------------------------------------------------------------------------
# Organizations
# -------------------------------------------------------------------------
class OrgCreate(BaseModel):
    """Create a new organization."""
    name: str
    name_before_acquisition: str | None = None
    description: str | None = None
    stage: str | None = None
    funding: float | None = None
    date_funded: datetime | None = None
    date_founded: datetime | None = None
    linkedin_company_url: str | None = None
    content_source: str | None = None
    category_id: int | None = None
    content_url: str | None = None
    estimated_annual_sales: float | None = None
    employees: int | None = None
    headquarters: str | None = None
    size: int | None = None
    tier: int | None = None
    arm: int | None = None
    study_arm: str | None = None
    randomization_seed: int | None = None
    randomized_at: str | None = None
    close_send_date: datetime | None = None
    close_sent: bool = False
    status_id: int = 1

    @field_validator("date_funded", "date_founded", mode="before")
    @classmethod
    def _blank_date_to_none(cls, value: object) -> object:
        """Treat empty/whitespace date strings as NULL."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("date_funded", "date_founded")
    @classmethod
    def _normalize_date_timezone(cls, value: datetime | None) -> datetime | None:
        """Convert aware datetimes to UTC-naive values for timestamp columns."""
        if value is not None and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value


class OrgUpdate(BaseModel):
    """Update an organization."""
    name: str | None = None
    name_before_acquisition: str | None = None
    description: str | None = None
    stage: str | None = None
    funding: float | None = None
    date_funded: datetime | None = None
    date_founded: datetime | None = None
    linkedin_company_url: str | None = None
    content_source: str | None = None
    category_id: int | None = None
    content_url: str | None = None
    estimated_annual_sales: float | None = None
    employees: int | None = None
    headquarters: str | None = None
    size: int | None = None
    tier: int | None = None
    arm: int | None = None
    study_arm: str | None = None
    randomization_seed: int | None = None
    randomized_at: str | None = None
    close_send_date: datetime | None = None
    close_sent: bool | None = None
    status_id: int | None = None

    @field_validator("date_funded", "date_founded", mode="before")
    @classmethod
    def _blank_date_to_none(cls, value: object) -> object:
        """Treat empty/whitespace date strings as NULL."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("date_funded", "date_founded")
    @classmethod
    def _normalize_date_timezone(cls, value: datetime | None) -> datetime | None:
        """Convert aware datetimes to UTC-naive values for timestamp columns."""
        if value is not None and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value


class OrgStatusUpdateRequest(BaseModel):
    """Resolve org lifecycle status via the Exa agent (POST /orgs/update-status)."""
    org_ids: list[int]
    confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    dry_run: bool = False


class OrgMergeRequest(BaseModel):
    """Merge duplicate organizations into a single target (POST /orgs/merge).

    ``source_org_ids`` are the duplicate orgs that get reassigned to
    ``target_org_id`` and then hard-deleted.
    """
    target_org_id: int
    source_org_ids: list[int]


# -------------------------------------------------------------------------
# Patterns
# -------------------------------------------------------------------------
class PatternCreate(BaseModel):
    name: str
    description: str
    kind: str
    story: str | None = None
    taxonomy: str | None = None


class PatternUpdate(BaseModel):
    """Pattern update request body (all fields optional)."""
    name: str | None = None
    description: str | None = None
    kind: str | None = None
    story: str | None = None
    taxonomy: str | None = None


# -------------------------------------------------------------------------
# Cards
# -------------------------------------------------------------------------
class CardCreate(BaseModel):
    name: str
    description: str
    pattern_id: int
    story: str | None = None
    order_index: int | None = 0
    domain: str | None = None
    audience: str | None = None
    maturity: str | None = None


class CardUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    pattern_id: int | None = None
    story: str | None = None
    order_index: int | None = None
    domain: str | None = None
    audience: str | None = None
    maturity: str | None = None


# -------------------------------------------------------------------------
# Paths
# -------------------------------------------------------------------------
class PathNode(BaseModel):
    id: str
    type: str  # assumption, decision, state
    label: str
    serial: Optional[int] = None
    optionality: Optional[dict] = None  # {collapses: bool, reason: str}


class PathEdge(BaseModel):
    from_node: str  # node id
    to_node: str    # node id
    reason: str


class PathCreate(BaseModel):
    name: str
    nodes: list[PathNode] = []
    edges: list[PathEdge] = []


class PathUpdate(BaseModel):
    name: Optional[str] = None
    nodes: Optional[list[PathNode]] = None
    edges: Optional[list[PathEdge]] = None
    youAreHere: Optional[int] = None


# -------------------------------------------------------------------------
# Threats
# -------------------------------------------------------------------------
class ThreatCreate(BaseModel):
    name: str
    description: str
    domain: str | None = None
    tag: str | None = None
    probability: int | None = None
    damage_description: str | None = None
    spoofing: bool = False
    tampering: bool = False
    repudiation: bool = False
    information_disclosure: bool = False
    denial_of_service: bool = False
    elevation_of_privilege: bool = False
    mitigation_level: int = 0
    disabled: bool = False
    model_id: int = 1
    card_id: str | None = None


class ThreatUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    domain: str | None = None
    tag: str | None = None
    probability: int | None = None
    damage_description: str | None = None
    spoofing: bool | None = None
    tampering: bool | None = None
    repudiation: bool | None = None
    information_disclosure: bool | None = None
    denial_of_service: bool | None = None
    elevation_of_privilege: bool | None = None
    mitigation_level: int | None = None
    disabled: bool | None = None
    card_id: str | None = None

# -------------------------------------------------------------------------
# Basis threat extraction provenance
# -------------------------------------------------------------------------
class BasisRunRecord(BaseModel):
    id: int
    model_id: int
    card_id: str
    arms: list[int]
    sample_per_arm: int
    llm_model: str
    prompt_version: str
    status: str
    candidate_threat_count: int
    run_unique_candidate_threat_count: int
    new_basis_threat_count: int
    existing_basis_threat_count: int
    started_at: str
    finished_at: str | None = None
    error: str | None = None


class ThreatProvenanceRecord(BaseModel):
    id: int
    run_id: int
    threat_id: int
    product_id: int
    model_id: int
    basis_version: int
    generated_name: str
    generated_payload: dict[str, object]
    match_type: str
    match_score: float | None = None
    llm_model: str
    prompt_version: str
    source_profile_hash: str
    source_token_estimate: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    created_at: str


# -------------------------------------------------------------------------
# Models
# -------------------------------------------------------------------------
class ModelCreate(BaseModel):
    name: str
    version: str | None = None
    author: str | None = None
    company: str | None = None
    category: str | None = None
    keywords: str | None = None
    description: str | None = None


class ModelUpdate(BaseModel):
    name: str | None = None
    version: str | None = None
    author: str | None = None
    company: str | None = None
    category: str | None = None
    keywords: str | None = None
    description: str | None = None


# -------------------------------------------------------------------------
# Assets
# -------------------------------------------------------------------------
class AssetCreate(BaseModel):
    name: str
    description: str
    tag: str | None = None
    version: str | None = None
    fixed_value: float = 0
    fixed_value_period: int = 12
    recurring_value: float = 0
    include_fixed_value: bool = True
    include_recurring_value: bool = True
    disabled: bool = False
    model_id: int = 1


class AssetUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    tag: str | None = None
    version: str | None = None
    fixed_value: float | None = None
    fixed_value_period: int | None = None
    recurring_value: float | None = None
    include_fixed_value: bool | None = None
    include_recurring_value: bool | None = None
    disabled: bool | None = None


# -------------------------------------------------------------------------
# Vulnerabilities
# -------------------------------------------------------------------------
class VulnerabilityCreate(BaseModel):
    name: str
    description: str
    disabled: bool = False
    model_id: int = 1


class VulnerabilityUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    disabled: bool | None = None


# -------------------------------------------------------------------------
# Countermeasures
# -------------------------------------------------------------------------
class CountermeasureCreate(BaseModel):
    name: str
    description: str
    fixed_implementation_cost: int = 0
    fixed_cost_period: int = 12
    recurring_implementation_cost: int = 0
    include_fixed_cost: bool = True
    include_recurring_cost: bool = True
    implemented: bool = False
    disabled: bool = False
    model_id: int = 1
    implementation_notes: str | None = None
    effectiveness: str | None = None
    mitigation_level: int | None = None


class CountermeasureUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    fixed_implementation_cost: int | None = None
    fixed_cost_period: int | None = None
    recurring_implementation_cost: int | None = None
    include_fixed_cost: bool | None = None
    include_recurring_cost: bool | None = None
    implemented: bool | None = None
    disabled: bool | None = None
    implementation_notes: str | None = None
    effectiveness: str | None = None
    mitigation_level: int | None = None


# -------------------------------------------------------------------------
# Countermeasure Classes (PAT-330: Control Types)
# -------------------------------------------------------------------------
class CountermeasureClassCreate(BaseModel):
    """Create a new countermeasure control class (PAT-330)."""
    class_name: str  # e.g., "Patient Safety / Physical Harm"
    tag: str  # e.g., "PATIENT_SAFETY_PHYSICAL_HARM"
    description: str | None = None


class CountermeasureClassUpdate(BaseModel):
    """Update a countermeasure control class."""
    class_name: str | None = None
    tag: str | None = None
    description: str | None = None


class CountermeasureClassRead(BaseModel):
    """Read response for countermeasure control class."""
    id: int
    class_name: str
    tag: str
    description: str | None = None


# -------------------------------------------------------------------------
# Products (FDA-Cleared AI-Enabled Medical Devices)
# -------------------------------------------------------------------------
class ProductCreate(BaseModel):
    """Create a new FDA-cleared AI medical device product."""
    submission_number: str  # FDA 510(k) submission number (required, unique)
    device: str  # Device name (required)
    date_of_final_decision: datetime | None = None
    intended_use: str | None = None  # FDA-approved general function/purpose of device
    indications_for_use: str | None = None  # Specific medical conditions the device treats/diagnoses
    company: str | None = None  # Manufacturer company name
    panel: str | None = None  # FDA regulatory panel
    primary_product_code: str | None = None  # FDA product code
    product_contact_1: str | None = None  # LinkedIn profile URL
    product_contact_2: str | None = None  # LinkedIn profile URL
    product_contact_3: str | None = None  # LinkedIn profile URL
    device_description: str | None = None  # Device description from OpenFDA
    superiority: str | None = None  # Competitive advantage claims from FEELGOOD flow
    competitors: str | None = None  # Comma-separated list of competitor company names
    org_id: int | None = None  # Foreign key to organizations
    process_flag: bool = False  # True after the device is processed for basis-threat generation
    close_send_date: datetime | None = None  # When this product was handed to Close CRM
    close_sent: bool = False  # True once this product has been sent to Close CRM
    tag: str | None = None  # Free-text label used to select tagged products for an experiment

    @field_validator("date_of_final_decision", mode="before")
    @classmethod
    def _blank_date_to_none(cls, value: object) -> object:
        """Treat empty/whitespace date strings as NULL."""
        if isinstance(value, str) and not value.strip():
            return None
        return value


class ProductUpdate(BaseModel):
    """Update an FDA-cleared AI medical device product."""
    submission_number: str | None = None
    device: str | None = None
    date_of_final_decision: datetime | None = None
    intended_use: str | None = None  # FDA-approved general function/purpose of device
    indications_for_use: str | None = None  # Specific medical conditions the device treats/diagnoses
    company: str | None = None
    panel: str | None = None
    primary_product_code: str | None = None  # FDA product code
    product_contact_1: str | None = None  # LinkedIn profile URL
    product_contact_2: str | None = None  # LinkedIn profile URL
    product_contact_3: str | None = None  # LinkedIn profile URL
    device_description: str | None = None  # Device description from OpenFDA
    superiority: str | None = None  # Competitive advantage claims from FEELGOOD flow
    competitors: str | None = None  # Comma-separated list of competitor company names
    org_id: int | None = None
    process_flag: bool | None = None
    close_send_date: datetime | None = None
    close_sent: bool | None = None
    tag: str | None = None  # Free-text label used to select tagged products for an experiment
    # Derived total exposure after mitigation, backfilled from
    # public.product_sle_after_mitigation (see
    # backend/db/20261020-pat-398-products-tag-sle-after-mitigation.sql).
    sle_after_mitigation: float | None = None

    @field_validator("date_of_final_decision", mode="before")
    @classmethod
    def _blank_date_to_none(cls, value: object) -> object:
        """Treat empty/whitespace date strings as NULL."""
        if isinstance(value, str) and not value.strip():
            return None
        return value


# -------------------------------------------------------------------------
# People (Guests)
# -------------------------------------------------------------------------
class PersonCreate(BaseModel):
    """Create a new person (guest)."""
    name: str
    description: str | None = None
    linkedin_url: str | None = None
    job_description: str | None = None
    content_source: str | None = None
    org_id: int | None = None
    post_id: int | None = None
    content_url: str | None = None
    email: str | None = None
    company_url: str | None = None
    close_mail_send_date: datetime | None = None  # When this person was mailed via Close CRM
    close_mail_sent: bool = False  # True once this person has been handed to Close CRM


class PersonUpdate(BaseModel):
    """Update a person (guest)."""
    name: str | None = None
    description: str | None = None
    linkedin_url: str | None = None
    job_description: str | None = None
    content_source: str | None = None
    org_id: int | None = None
    post_id: int | None = None
    content_url: str | None = None
    email: str | None = None
    company_url: str | None = None
    close_mail_send_date: datetime | None = None
    close_mail_sent: bool | None = None


# -------------------------------------------------------------------------
# Competitors (Product Competition Intelligence)
# -------------------------------------------------------------------------
class CompetitorCreate(BaseModel):
    """Create a new competitor relationship between organizations."""
    company_id: int  # Product owner (org_id)
    competitor_id: int  # Competing organization (org_id)
    product_id: int | None = None  # Optional: specific product being compared
    rank: int | None = None  # 1-3 for top 3 competitors
    rationale: str | None = None  # Why this is a competitor


class CompetitorUpdate(BaseModel):
    """Update a competitor relationship."""
    company_id: int | None = None
    competitor_id: int | None = None
    product_id: int | None = None
    rank: int | None = None
    rationale: str | None = None


class CompetitorRead(BaseModel):
    """Read response for a competitor relationship."""
    id: int
    company_id: int
    competitor_id: int
    product_id: int | None
    rank: int | None
    rationale: str | None
    created_at: str
    updated_at: str


# -------------------------------------------------------------------------
# Experiments (PAT-380: Send to Close)
# -------------------------------------------------------------------------
ExperimentArm = Literal["social", "risk-then-superiority", "superiority-then-risk"]
ExperimentChannel = Literal["buffer", "email"]
ExperimentContentStatus = Literal["draft", "approved"]
ExperimentSendState = Literal["pending", "handedOff", "rejected", "failed"]


class ExperimentStepModel(BaseModel):
    """One ordered channel step in an experiment."""
    position: int
    channel: ExperimentChannel
    content_id: str | None = None  # Sanity document _id
    content_rev: str | None = None  # Sanity document _rev


class ExperimentCreate(BaseModel):
    """Create a new experiment."""
    name: str
    description: str | None = None
    hypothesis: str | None = None
    target: str | None = None
    arm: ExperimentArm
    email_header: str | None = None
    email_header_status: ExperimentContentStatus = "draft"
    steps: list[ExperimentStepModel] = []
    product_ids: list[int] = []  # many-to-many product membership


class ExperimentUpdate(BaseModel):
    """Update an experiment (all fields optional)."""
    name: str | None = None
    description: str | None = None
    hypothesis: str | None = None
    target: str | None = None
    arm: ExperimentArm | None = None
    email_header: str | None = None
    email_header_status: ExperimentContentStatus | None = None
    steps: list[ExperimentStepModel] | None = None
    product_ids: list[int] | None = None


class ExperimentRead(BaseModel):
    """Read response for an experiment with nested steps and product ids."""
    id: int
    name: str
    description: str | None = None
    hypothesis: str | None = None
    target: str | None = None
    arm: str
    email_header: str | None = None
    email_header_status: str
    # Close smart view created on first activation; reused by later runs.
    close_smart_view_id: str | None = None
    steps: list[ExperimentStepModel] = []
    product_ids: list[int] = []
    created_at: str | None = None
    updated_at: str | None = None


class StartExperimentRequest(BaseModel):
    """Activate an experiment for a set of products (POST /experiments/{id}/start)."""
    product_ids: list[int]


class ExperimentRunStepRead(BaseModel):
    """Pinned step on an experiment run."""
    position: int
    content_id: str | None = None
    content_rev: str | None = None


class ExperimentRunSendRead(BaseModel):
    """Per-step hand-off state for a run target."""
    position: int
    state: str
    external_id: str | None = None
    handed_off_at: str | None = None
    sent_at: str | None = None


class ExperimentRunTargetRead(BaseModel):
    """Close company/contact resolved for a run."""
    id: int
    person_id: int | None = None
    company_id: str | None = None
    contact_id: str | None = None
    sends: list[ExperimentRunSendRead] = []


class ExperimentRunRead(BaseModel):
    """Read response for an experiment run."""
    id: int
    experiment_id: int
    product_id: int
    model_id: int | None = None
    email_header_sent: bool = False
    steps: list[ExperimentRunStepRead] = []
    targets: list[ExperimentRunTargetRead] = []
    created_at: str | None = None
