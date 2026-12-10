"""
Pitboss Agent Functions

Workflow agents for RULE and CONTENT pipelines.
- RULE flow: validate → verify → SQL → execute
- CONTENT flow: validate → verify → extract → verify upsert

Each agent returns: decision (yes/no), confidence (0.0-1.0), reason

Dependency Injection:
- ToolRegistry and ContextBuilder passed via message_body['_tools'] and message_body['_ctx']
"""

from typing import Tuple, Dict, Any, Optional
import logging
import json
import os
from urllib.parse import urlparse
import urllib.request
import re
import httpx
from openai import OpenAI

from .version import release_notes, version_string

logger = logging.getLogger(__name__)

# Load system prompt for LanguageCapo from YAML

def get_capo_system_prompt() -> str:
    """Load the Capo router system prompt from prompts/rules/CAPO.yaml."""
    try:
        import yaml
        yaml_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "prompts",
            "rules",
            "CAPO.yaml",
        )
        with open(yaml_path, "r", encoding="utf-8") as f:
            yaml_data = yaml.safe_load(f)
        capo_section = yaml_data.get("CAPO", [])
        if isinstance(capo_section, list):
            for entry in capo_section:
                if isinstance(entry, dict) and entry.get("rule_code") == "CAPO":
                    prompt = (entry.get("prompt") or "").strip()
                    # Remove surrounding quotes if present
                    if prompt.startswith('"') and prompt.endswith('"'):
                        prompt = prompt[1:-1]
                    if prompt:
                        return prompt
    except Exception as e:
        logger.warning(f"[LanguageCapo] Failed to load CAPO prompt from YAML: {e}")

    # Fallback prompt (used only when prompts/rules/CAPO.yaml cannot be read).
    # Keep in sync with the CAPO entry in that file.
    return """You are the Capo router for the Pattern Factory. Choose exactly one verb:
RULE, CONTENT, GENERATE, ENRICH, FEELGOOD, PROFILE, or COMPETITORS.
- RULE: query/build logical views (natural language -> SQL -> view); explicit form 'RUN <rule_code>'
- CONTENT: extract entities (orgs, guests, patterns, posts) from a URL; explicit form 'EXTRACT <url>'
- GENERATE: generate a risk model from a card URL; explicit forms 'GENERATE <url>' / 'CARD <url>'
- ENRICH: enrich an organization (funding, revenue, valuation); explicit form 'ENRICH <org_name>'
- FEELGOOD: extract a product competitive-advantage claim; explicit form 'FEELGOOD <product_id|submission_number>'
- PROFILE: extract an FDA device profile; explicit form 'PROFILE <product_id|submission_number>'
- COMPETITORS: find competing products for a device; explicit forms 'COMPETITOR <id>' / 'COMPETITORS <id>'
Return strict JSON only: { "decision": "yes"|"no", "verb": "RULE"|"CONTENT"|"GENERATE"|"ENRICH"|"FEELGOOD"|"PROFILE"|"COMPETITORS", "confidence": 0.0-1.0, "reason": "..." }.
If intent is unclear (<0.6 confidence), set decision to "no" and explain what is ambiguous."""


# ============================================================================
# Language Detection Agent (Pre-Workflow Stage)
# ============================================================================

async def agent_language_capo(message_body: Dict[str, Any]) -> Tuple[str, float, str, str]:
    """
    model.LanguageCapo
    Pre-workflow agent that determines if user is asking for RULE or CONTENT.
    
    RESPONSIBILITY: Route the message to the correct workflow (RULE or CONTENT).
    Does NOT validate anything - that's the job of downstream agents.
    
    Uses LLM if OPENAI_API_KEY is set, otherwise falls back to heuristics.
    Always returns decision="yes" with a RULE or CONTENT verb.
    
    Returns: (decision: yes|no, confidence: 0.0-1.0, reason: str, verb: str)
    """
    logger.info("🤖 [model.LanguageCapo] Routing message to RULE or CONTENT workflow...")

    text = (message_body.get("raw_text") or "").strip()

    # Fast-path: recognize explicit "run <SOMETHING>" syntax → route to RULE
    # (Do NOT validate if rule exists - downstream agent verifyRequest will do that)
    if text.upper().startswith("RUN "):
        code = text[4:].strip()
        reason = f"User wants to run rule: '{code}'"
        logger.info(f"  Detected 'RUN' syntax → routing to RULE workflow")
        return ("yes", 0.95, reason, "RULE")
    
    # Fast-path: recognize explicit "generate <URL>" or "card <URL>" syntax → route to GENERATE (risk model from card)
    if text.upper().startswith("GENERATE "):
        url = text[9:].strip()
        reason = f"User wants to generate risk model from: '{url}'"
        logger.info(f"  Detected 'GENERATE' syntax → routing to GENERATE workflow")
        return ("yes", 0.98, reason, "GENERATE")
    
    if text.upper().startswith("CARD "):
        url = text[5:].strip()
        reason = f"User wants to generate risk model from card: '{url}'"
        logger.info(f"  Detected 'CARD' syntax → routing to GENERATE workflow")
        return ("yes", 0.98, reason, "GENERATE")
    
    # Fast-path: recognize explicit "extract <URL>" syntax → route to CONTENT
    if text.upper().startswith("EXTRACT "):
        url = text[8:].strip()
        reason = f"User wants to extract from URL: '{url}'"
        logger.info(f"  Detected 'EXTRACT' syntax → routing to CONTENT workflow")
        return ("yes", 0.95, reason, "CONTENT")
    
    # Fast-path: recognize explicit "enrich <ORG>" syntax → route to ENRICH
    # Match 'enrich ' or 'enrich:' or 'enrich, ' variations
    text_upper = text.upper()
    if text_upper.startswith("ENRICH ") or text_upper.startswith("ENRICH:") or text_upper.startswith("ENRICH,"):
        # Extract org name after 'enrich'
        prefix_len = 7 if text_upper.startswith("ENRICH ") else 7  # All are 7 chars or less
        org_name = text[prefix_len:].strip()
        reason = f"User wants to enrich organization: '{org_name}'"
        logger.info(f"  Detected 'ENRICH' syntax → routing to ENRICH workflow")
        return ("yes", 0.95, reason, "ENRICH")
    
    # Fast-path: recognize explicit "profile <ID>" or "profile submission_number" syntax → route to PROFILE
    if text_upper.startswith("PROFILE "):
        product_ref = text[8:].strip()
        reason = f"User wants to profile FDA device: '{product_ref}'"
        logger.info(f"  Detected 'PROFILE' syntax → routing to PROFILE workflow")
        return ("yes", 0.95, reason, "PROFILE")
    
    # Fast-path: recognize explicit "feelgood <ID>" or "feelgood submission_number" syntax → route to FEELGOOD
    if text_upper.startswith("FEELGOOD "):
        product_ref = text[9:].strip()
        reason = f"User wants to extract competitive advantage for product: '{product_ref}'"
        logger.info(f"  Detected 'FEELGOOD' syntax → routing to FEELGOOD workflow")
        return ("yes", 0.95, reason, "FEELGOOD")
    
    # Fast-path: recognize explicit "competitor(s) <ID>" syntax → route to COMPETITORS
    if text_upper.startswith("COMPETITOR "):
        product_ref = text[11:].strip()
        reason = f"User wants to find competitors for product: '{product_ref}'"
        logger.info(f"  Detected 'COMPETITOR' syntax → routing to COMPETITORS workflow")
        return ("yes", 0.95, reason, "COMPETITORS")
    
    if text_upper.startswith("COMPETITORS "):
        product_ref = text[12:].strip()
        reason = f"User wants to find competitors for product: '{product_ref}'"
        logger.info(f"  Detected 'COMPETITORS' syntax → routing to COMPETITORS workflow")
        return ("yes", 0.95, reason, "COMPETITORS")

    # Fast-path: introspection - "help", "verbs", "what can you do?" → HELP
    stripped_text = text_upper.rstrip("?!. ")
    if (
        stripped_text in ("HELP", "VERBS", "CAPABILITIES", "WHAT CAN YOU DO", "WHAT VERBS")
        or stripped_text.startswith("WHAT CAN YOU DO")
        or stripped_text.startswith("WHAT VERBS")
        or stripped_text.startswith("WHICH VERBS")
        or stripped_text.startswith("HOW DO I CALL")
    ):
        reason = "User is asking what the agent can do"
        logger.info("  Detected HELP syntax → routing to HELP workflow")
        return ("yes", 0.97, reason, "HELP")

    # Fast-path: version / release notes → VERSION
    if (
        stripped_text in (
            "VERSION", "WHAT VERSION", "RELEASE NOTES", "RELEASE NOTE",
            "WHAT ARE THE RELEASE NOTES", "WHAT'S NEW", "WHATS NEW", "CHANGELOG",
        )
        or stripped_text.startswith("WHAT VERSION")
        or stripped_text.startswith("WHICH VERSION")
        or stripped_text.startswith("RELEASE NOTE")
        or stripped_text.startswith("WHAT ARE THE RELEASE NOTE")
        or stripped_text.startswith("WHAT'S NEW")
        or stripped_text.startswith("WHATS NEW")
    ):
        reason = "User is asking about the system version or release notes"
        logger.info("  Detected VERSION syntax → routing to VERSION workflow")
        return ("yes", 0.97, reason, "VERSION")

    # Try LLM-based classification first
    api_key = os.getenv("OPENAI_API_KEY")
    if api_key and text:
        try:
            client = OpenAI(api_key=api_key)
            system_prompt = get_capo_system_prompt()

            response = await _call_openai_async(
                client=client,
                system_prompt=system_prompt,
                user_message=f"Message: {text}",
                model="gpt-4o-mini",
                temperature=0.0,
                timeout=5.0,
            )

            data = json.loads(response)
            decision = data.get("decision", "no")
            verb = (data.get("verb", "") or "").strip().upper()
            # Default to RULE if empty or invalid
            if verb not in ("RULE", "CONTENT", "GENERATE", "ENRICH", "FEELGOOD", "PROFILE", "COMPETITORS", "HELP", "VERSION"):
                verb = "RULE"
            confidence = float(data.get("confidence", 0.55))
            reason = data.get("reason", "")

            logger.info(f"  LLM: Verb={verb}, decision={decision}, confidence={confidence:.2f}")
            return (decision, confidence, reason, verb)
        except Exception as e:
            logger.warning(f"[LanguageCapo] LLM classification failed, falling back to heuristics: {e}")

    # Fallback: heuristic classification
    logger.info("  Using heuristic classification")
    return _heuristic_language_capo(text)


async def _call_openai_async(*, client: OpenAI, system_prompt: str, user_message: str, model: str, temperature: float, timeout: float) -> str:
    """Call OpenAI chat.completions in a background thread, return JSON content string."""
    import asyncio

    def _call_sync() -> str:
        resp = client.chat.completions.create(
            model=model,
            temperature=temperature,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            response_format={"type": "json_object"},
            timeout=timeout,
        )
        return resp.choices[0].message.content

    return await asyncio.to_thread(_call_sync)


def _heuristic_language_capo(text: str) -> Tuple[str, float, str, str]:
    """Heuristic-based language classification (keyword scoring). Fallback when LLM is unavailable."""
    text_lower = text.lower()

    # Introspection questions are exact/phrasal, so match them before keyword scoring
    # (a bare "help" should never be scored as a RULE query).
    stripped = text_lower.strip().rstrip("?!. ")
    if stripped in ("help", "verbs", "capabilities", "what can you do", "what verbs") or stripped.startswith(
        ("what can you do", "what verbs", "which verbs", "how do i call")
    ):
        return ("yes", 0.9, "User is asking what the agent can do", "HELP")

    if stripped in (
        "version", "what version", "release notes", "release note",
        "what's new", "whats new", "changelog",
    ) or stripped.startswith(
        ("what version", "which version", "release note", "what are the release note", "what's new", "whats new")
    ):
        return ("yes", 0.9, "User is asking about the system version or release notes", "VERSION")

    # Heuristics for RULE vs CONTENT
    rule_keywords = [
        "show",
        "find",
        "list",
        "get",
        "query",
        "pattern",
        "view",
        "select",
        "where",
        "group",
        "having",
        "order",
        "sql",
        "guests",
        "organizations",
        "posts",
        "orgs",
    ]

    content_keywords = [
        "extract",
        "analyze",
        "parse",
        "read",
        "import",
        "ingest",
        "newsletter",
        "podcast",
        "transcript",
        "article",
        "content",
        "url",
        "link",
        "upload",
        "entities",
        "entity",
    ]
    
    enrich_keywords = [
        "enrich",
        "funding",
        "revenue",
        "annual sales",
        "annual revenue",
        "valuation",
    ]
    
    feelgood_keywords = [
        "feelgood",
        "superiority",
        "competitive advantage",
        "advantage",
    ]
    
    profile_keywords = [
        "profile",
        "fda",
        "device description",
        "intended use",
        "indications for use",
    ]

    competitors_keywords = [
        "competitor",
        "competitors",
        "competing",
        "rivals",
        "alternative products",
    ]

    rule_score = sum(1 for kw in rule_keywords if kw in text_lower)
    content_score = sum(1 for kw in content_keywords if kw in text_lower)
    enrich_score = sum(1 for kw in enrich_keywords if kw in text_lower)
    feelgood_score = sum(1 for kw in feelgood_keywords if kw in text_lower)
    profile_score = sum(1 for kw in profile_keywords if kw in text_lower)
    competitors_score = sum(1 for kw in competitors_keywords if kw in text_lower)

    # Determine highest score
    scores = {
        "ENRICH": enrich_score,
        "FEELGOOD": feelgood_score,
        "PROFILE": profile_score,
        "COMPETITORS": competitors_score,
        "RULE": rule_score,
        "CONTENT": content_score,
    }
    max_score = max(scores.values())

    # Product-scoped verbs win when their keywords are present
    if competitors_score == max_score and competitors_score > 0:
        verb = "COMPETITORS"
        confidence = min(0.95, 0.5 + (competitors_score * 0.1))
        reason = f"User is asking for competitor analysis (detected {competitors_score} COMPETITORS keywords)"
        return ("yes", confidence, reason, verb)
    
    # If FEELGOOD or PROFILE wins, return that
    if feelgood_score == max_score and feelgood_score > 0:
        verb = "FEELGOOD"
        confidence = min(0.95, 0.5 + (feelgood_score * 0.1))
        reason = f"User is asking for competitive advantage analysis (detected {feelgood_score} FEELGOOD keywords)"
        return ("yes", confidence, reason, verb)
    
    if profile_score == max_score and profile_score > 0:
        verb = "PROFILE"
        confidence = min(0.95, 0.5 + (profile_score * 0.1))
        reason = f"User is asking for FDA device profile (detected {profile_score} PROFILE keywords)"
        return ("yes", confidence, reason, verb)

    if enrich_score > rule_score and enrich_score > content_score:
        verb = "ENRICH"
        confidence = min(0.95, 0.5 + (enrich_score * 0.1))
        reason = f"User is asking for organization enrichment (detected {enrich_score} ENRICH keywords)"
    elif rule_score > content_score:
        verb = "RULE"
        confidence = min(0.95, 0.5 + (rule_score * 0.1))
        reason = f"User is asking for data query/view (detected {rule_score} RULE keywords)"
    elif content_score > rule_score:
        verb = "CONTENT"
        confidence = min(0.95, 0.5 + (content_score * 0.1))
        reason = f"User is asking for content extraction (detected {content_score} CONTENT keywords)"
    else:
        # Default to RULE if ambiguous
        verb = "RULE"
        confidence = 0.55
        reason = "Ambiguous intent, defaulting to RULE workflow"

    return ("yes", confidence, reason, verb)


def _extract_rule_code_inline(raw_text: str) -> Optional[str]:
    """Extract rule code from 'run <RULE_CODE>' syntax.
    Returns the rule code string if user typed 'RUN <something>', else None.
    Does NOT validate if the rule exists in YAML - that's verifyRequest's job.
    """
    if not raw_text:
        return None

    text = raw_text.strip()
    text_upper = text.upper()

    # If user typed "RUN <something>", extract the code
    if text_upper.startswith("RUN "):
        code = text_upper[4:].strip()
        return code if code else None

    return None


# ============================================================================
# RULE Flow Agents
# ============================================================================

async def agent_capo_rule(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.Capo (RULE flow entry point)
    Validates the message envelope structure.
    
    Checks:
    - Envelope has required fields (session_id, request_id, messageBody with raw_text)
    - Message is not empty
    
    Returns: (decision: yes|no, confidence: 0.0-1.0, reason: str)
    """
    logger.info("🤖 [model.Capo] Validating message envelope...")
    
    # Check if message has content
    raw_text = message_body.get("raw_text", "").strip()
    
    if not raw_text:
        reason = "Message is empty. Please type something."
        logger.info(f"  Decision: no (confidence: 1.0) - {reason}")
        return ("no", 1.0, reason)
    
    # Envelope is valid - message is ready for processing
    decision = "yes"
    confidence = 1.0
    reason = "Message envelope is valid and ready for processing"
    
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
    return (decision, confidence, reason)


async def agent_verify_request_generate(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifyRequest (GENERATE flow)
    Validate that the card URL is present and valid.
    
    Checks:
    - Card URL is provided (from message_body["raw_text"] after GENERATE prefix stripped)
    - URL is valid format (http:// or https://)
    - URL contains /cards/{card_id}/story path structure
    
    NOTE: model_id extraction is deferred to agent_request_to_extract_risk_model.
    """
    logger.info("🤖 [model.verifyRequest] Validating card generation request...")
    
    # The URL was already extracted by agent_language_capo and stored in raw_text
    # or we can extract it again from the message
    url = message_body.get("url", "").strip()
    raw_text = message_body.get("raw_text", "").strip()
    
    if not url and raw_text.upper().startswith("GENERATE "):
        url = raw_text[9:].strip()
    
    if not url:
        reason = "No card URL provided. Usage: generate <card_url>"
        logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)
    
    # Basic URL validation
    if not url.startswith("http://") and not url.startswith("https://"):
        reason = f"Invalid URL format: {url}. Must start with http:// or https://"
        logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)
    
    # Validate URL contains /cards/{card_id}/story path structure
    if "/cards/" not in url or "/story" not in url:
        reason = f"Invalid card URL path. Expected format: /cards/{{card_id}}/story, got: {url}"
        logger.info(f"  Decision: no (confidence: 0.90) - {reason}")
        return ("no", 0.90, reason)
    
    # Store URL in message body for next agent
    message_body["card_url"] = url
    
    decision = "yes"
    confidence = 0.99
    reason = f"Card URL is valid: {url}"
    
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f}) - {reason}")
    return (decision, confidence, reason)


async def agent_verify_request(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifyRequest (RULE flow)
    Validate basic structure of the rule request.
    
    Checks:
    - Rule code exists in YAML (if provided)
    - Rule has logic
    - Message envelope is valid
    
    NOTE: We do NOT validate rule logic or table references here.
    The LLM (model.ruleToSQL) will handle semantic validation when generating SQL.
    This keeps the system simple and avoids brittleness from string matching.
    """
    logger.info("🤖 [model.verifyRequest] Validating rule structure...")
    
    rule_code = message_body.get("rule_code", "").strip()
    rule_logic = message_body.get("rule_logic", "").strip()
    
    # Validate rule logic is present
    if not rule_logic:
        reason = "Rule has no logic defined"
        logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)
    
    # Validate rule code if provided
    if rule_code:
        context_builder = message_body.get("_ctx")
        if context_builder and hasattr(context_builder, 'yaml_data'):
            rules = context_builder.yaml_data.get("RULES", [])
            rule_codes = [r.get("rule_code") for r in rules]
            
            if rule_code not in rule_codes:
                reason = f"Rule '{rule_code}' not found in YAML. Available rules: {', '.join(rule_codes[:5])}"
                logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
                return ("no", 0.98, reason)
    
    # Basic validation passed - let LLM handle semantic validation
    decision = "yes"
    confidence = 0.95
    reason = f"Rule structure valid. LLM will generate SQL."
    
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
    return (decision, confidence, reason)


async def agent_rule_to_sql(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.ruleToSQL (RULE flow)
    Convert rule definition into SQL using LLM.
    
    Uses:
    - ToolRegistry (message_body['_tools'])
    - ContextBuilder (message_body['_ctx'])
    - Rule logic from message_body['rule_logic']
    
    Stores SQL in message_body['sql_query'] for downstream agents.
    """
    logger.info("🤖 [model.ruleToSQL] Converting rule to SQL...")
    
    try:
        # Extract dependencies
        tool_registry = message_body.get("_tools")
        context_builder = message_body.get("_ctx")
        rule_logic = message_body.get("rule_logic", "").strip()
        
        if not tool_registry:
            reason = "ToolRegistry not available in message_body"
            logger.error(f"  ❌ {reason}")
            return ("no", 0.1, reason)
        
        if not context_builder:
            reason = "ContextBuilder not available in message_body"
            logger.error(f"  ❌ {reason}")
            return ("no", 0.1, reason)
        
        # Build context for LLM
        context = context_builder.build_context(rule_code=rule_logic)
        messages = [
            {"role": "system", "content": context["system"]},
            {"role": "user", "content": rule_logic}
        ]
        
        # DEBUG: Log complete prompt being sent to LLM
        logger.info("\n" + "="*80)
        logger.info("[model.ruleToSQL] COMPLETE PROMPT BEING SENT TO LLM")
        logger.info("="*80)
        logger.info(f"\nSYSTEM PROMPT ({len(context['system'])} chars):\n{context['system']}\n")
        logger.info(f"\nUSER PROMPT ({len(rule_logic)} chars):\n{rule_logic}\n")
        logger.info("="*80 + "\n")
        print("\n" + "="*80)
        print("[model.ruleToSQL] COMPLETE PROMPT BEING SENT TO LLM")
        print("="*80)
        print(f"\nSYSTEM PROMPT ({len(context['system'])} chars) - FULL CONTENT:")
        print(context['system'])
        print(f"\nUSER PROMPT ({len(rule_logic)} chars):\n{rule_logic}\n")
        print("="*80 + "\n")
        
        # Call LLM via sql_pitboss tool
        sql_result = await tool_registry.execute("sql_pitboss", messages=messages)
        
        if sql_result["status"] != "success":
            reason = f"LLM SQL generation failed: {sql_result.get('error', 'unknown error')}"
            logger.warning(f"  ❌ {reason}")
            return ("no", 0.3, reason)
        
        sql_query = sql_result.get("sql", "").strip()
        if not sql_query:
            reason = "LLM returned empty SQL"
            logger.warning(f"  ❌ {reason}")
            return ("no", 0.4, reason)
        
        # Store SQL in message_body for next agent
        message_body["sql_query"] = sql_query
        message_body["sql_raw_response"] = sql_result.get("raw", "")
        
        decision = "yes"
        confidence = 0.91
        reason = f"Generated SQL ({len(sql_query)} chars) from rule"
        
        logger.info(f"  Decision: {decision} (confidence: {confidence:.2f}) - {reason}")
        logger.info(f"  SQL: {sql_query[:100]}...")
        return (decision, confidence, reason)
        
    except Exception as e:
        reason = f"SQL generation crashed: {str(e)}"
        logger.error(f"  ❌ {reason}", exc_info=True)
        return ("no", 0.0, reason)


# ---------------------------------------------------------------------------
# SQL safety
# ---------------------------------------------------------------------------
#
# The RULE flow turns generated SQL into a view definition, so only a single
# read-only statement is ever legitimate. sql_safety_error is applied in two
# places: model.verifySQL, which asks a human to approve, and tool.executeSQL,
# which actually executes. The second call is what makes the control
# unavoidable, because a client can route straight to tool.executeSQL.

_ALLOWED_SQL_PREFIXES = ("SELECT", "WITH")

# Statement-initiating keywords that must never appear in a view definition.
# These are reserved words in Postgres, so they cannot be used as an unquoted
# column or function name, which keeps false positives out.
_FORBIDDEN_SQL_KEYWORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE",
    "GRANT", "REVOKE", "CREATE", "COPY", "CALL", "EXECUTE",
    "VACUUM", "REINDEX", "CLUSTER", "LOCK", "DISCARD",
    "LISTEN", "NOTIFY", "DO", "COMMENT", "REASSIGN",
})

_SQL_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_SQL_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")
_SQL_WORD_RE = re.compile(r"[A-Za-z_]+")


def sql_safety_error(sql_query: str) -> Optional[str]:
    """Return why `sql_query` is unsafe to execute, or None when it is fine.

    Structural rather than a blocklist over the raw text. Comments and string
    literals are removed first, so appending "--" can no longer suppress the
    keyword check the way it did before, and a literal such as 'DROP' cannot
    trip it. Keywords are matched as whole words, so an identifier such as
    created_at does not match the CREATE rule.
    """
    if not sql_query or not sql_query.strip():
        return "SQL is empty"

    # Remove comments and string literals before inspecting anything. The
    # previous implementation skipped its injection check entirely whenever the
    # SQL contained "--", which the client controls.
    stripped = _SQL_COMMENT_RE.sub(" ", sql_query)
    stripped = _SQL_LITERAL_RE.sub("''", stripped).strip()

    if not stripped.upper().startswith(_ALLOWED_SQL_PREFIXES):
        return "Only SELECT and WITH statements are allowed"

    # Exactly one statement. A single trailing semicolon is fine.
    body = stripped.rstrip().rstrip(";").rstrip()
    if ";" in body:
        return "Only a single statement is allowed"

    words = {w.upper() for w in _SQL_WORD_RE.findall(stripped)}
    found = sorted(words & _FORBIDDEN_SQL_KEYWORDS)
    if found:
        return f"SQL contains disallowed keyword(s): {', '.join(found)}"

    return None


async def agent_verify_sql(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifySQL (RULE flow)
    Validate SQL safety, then request human approval.

    Checks (see sql_safety_error):
    - SQL is not empty
    - A single statement starting with SELECT or WITH
    - No statement-initiating keyword such as DROP, DELETE or ALTER

    If validation passes: returns NO to trigger HITL for human approval.
    The frontend shows the SQL for the user to approve or amend, then re-sends.

    If validation fails: returns NO with the rejection reason (not HITL).
    """
    logger.info("🤖 [model.verifySQL] Validating SQL safety and syntax...")

    sql_query = message_body.get("sql_query", "").strip()

    error = sql_safety_error(sql_query)
    if error:
        reason = f"SQL rejected: {error}"
        logger.warning(f"  ❌ {reason}")
        return ("no", 0.98, reason)  # High confidence - reject, not HITL

    # SQL passed validation - now request human approval via HITL
    decision = "no"  # Trigger HITL (human-in-the-loop)
    confidence = 0.92
    reason = f"SQL validation passed. Please review and approve:\n\n{sql_query}"

    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
    logger.info(f"  SQL ready for human approval:\n{sql_query}")
    return (decision, confidence, reason)


async def agent_execute_sql(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    tool.executeSQL — Terminal agent for RULE, CONTENT, and CARD flows
    
    RULE flow:
    1. Execute SQL via data_table tool (creates VIEW)
    2. Register view metadata in views_registry
    
    CONTENT flow:
    1. Extract validated entity payload from message_body
    2. Call upsert_pattern_factory_entities procedure
    
    CARD flow:
    1. Extract validated risk model payload from message_body
    2. Call threat.upsert_risk_model procedure
    
    Stores:
    - For RULE: table_name (view name), row_count
    - For CONTENT: upsert_result status
    - For CARD: upsert_result status, risk model summary
    """
    logger.info("🤖 [tool.executeSQL] Executing operation based on verb...")
    
    try:
        # Extract dependencies
        tool_registry = message_body.get("_tools")
        verb = message_body.get("_verb", "RULE").upper()
        
        if not tool_registry:
            reason = "ToolRegistry not available"
            logger.error(f"  ❌ {reason}")
            return ("no", 0.05, reason)
        
        # Branch: GENERATE flow (risk model upsert)
        if verb == "GENERATE":
            logger.info(f"  [GENERATE flow] Executing threat.upsert_risk_model procedure...")
            
            extracted_entities = message_body.get("extracted_entities", {})
            model_id = extracted_entities.get("model_id")
            card_id = extracted_entities.get("card_id")
            
            if not extracted_entities:
                reason = "No extracted_entities in message_body"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.15, reason)
            
            # Call the risk model upsert procedure
            logger.info(f"  Step 1: Calling threat.upsert_risk_model procedure...")
            upsert_res = await tool_registry.execute(
                "execute_risk_model_upsert",
                jsonb_payload=extracted_entities
            )
            
            if upsert_res["status"] != "success":
                reason = f"Risk model upsert procedure failed: {upsert_res.get('error')}"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.3, reason)
            
            logger.info(f"    ✅ Risk model upsert completed: {upsert_res.get('message')}")
            message_body["upsert_status"] = "success"
            message_body["model_id"] = model_id
            message_body["card_id"] = card_id
            message_body["risk_model_summary"] = upsert_res.get("summary", {})
            
            # Success
            decision = "yes"
            confidence = 0.96
            reason = f"Risk model generation and upsert complete: model_id={model_id}, card_id={card_id}"
            
            logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
            logger.info(f"  🌟 CARD flow complete: {reason}")
            return (decision, confidence, reason)
        
        # Branch: CONTENT flow (upsert entities)
        elif verb == "CONTENT":
            logger.info(f"  [CONTENT flow] Executing upsert_pattern_factory_entities procedure...")
            
            extracted_entities = message_body.get("extracted_entities", {})
            url = message_body.get("url", "")
            
            if not extracted_entities:
                reason = "No extracted_entities in message_body"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.15, reason)
            
            # Call the upsert procedure
            logger.info(f"  Step 1: Calling upsert_pattern_factory_entities procedure...")
            upsert_res = await tool_registry.execute(
                "execute_upsert",
                jsonb_payload=extracted_entities
            )
            
            if upsert_res["status"] != "success":
                reason = f"Upsert procedure failed: {upsert_res.get('error')}"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.3, reason)
            
            logger.info(f"    ✅ Upsert completed: {upsert_res.get('message')}")
            message_body["upsert_status"] = "success"
            message_body["url"] = url
            
            # Success
            decision = "yes"
            confidence = 0.96
            reason = f"Content extraction and upsert complete: {url}"
            
            logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
            logger.info(f"  🌟 CONTENT flow complete: {reason}")
            return (decision, confidence, reason)
        
        # Branch: RULE flow (create view)
        else:
            logger.info(f"  [RULE flow] Creating materialized view...")
            
            sql_query = message_body.get("sql_query", "").strip()
            rule_code = message_body.get("rule_code", "").strip()
            rule_name = message_body.get("rule_name", rule_code).strip()
            rule_description = message_body.get("rule_description", "").strip()
            rule_logic = message_body.get("rule_logic", "").strip()
            
            if not sql_query:
                reason = "No SQL query in message_body to execute"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.15, reason)

            # Re-check here as well as in model.verifySQL. A client can route
            # straight to this agent, so the sink must not depend on an earlier
            # agent having run.
            error = sql_safety_error(sql_query)
            if error:
                reason = f"Refusing to execute SQL: {error}"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.98, reason)

            if not rule_name:
                reason = "No rule_name to use for view creation"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.2, reason)
            
            # Step 1: Create materialized view
            logger.info(f"  Step 1: Creating materialized view...")
            table_res = await tool_registry.execute(
                "data_table",
                sql_query=sql_query,
                rule_name=rule_name,
                rule_code=rule_code
            )
            
            if table_res["status"] != "success":
                reason = f"Failed to create materialized view: {table_res.get('error')}"
                logger.error(f"  ❌ {reason}")
                return ("no", 0.25, reason)
            
            table_name = table_res.get("table_name")
            row_count = table_res.get("row_count", 0)
            
            logger.info(f"    ✅ View created: {table_name} ({row_count} rows)")
            message_body["table_name"] = table_name
            message_body["row_count"] = row_count
            
            # Step 2: Register view metadata in views_registry
            logger.info(f"  Step 2: Registering view metadata in views_registry...")
            view_res = await tool_registry.execute(
                "register_view",
                table_name=table_name,
                name=rule_name,
                description=rule_description,
                sql_query=sql_query
            )
            
            if view_res["status"] != "success":
                logger.warning(f"  ⚠️ View registration failed: {view_res.get('error')}")
                # Continue anyway; table exists
            else:
                logger.info(f"    ✅ View registered: {table_name}")
            
            # Success
            decision = "yes"
            confidence = 0.97
            reason = f"Rule executed: view '{table_name}' with {row_count} rows"
            
            logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
            logger.info(f"  🌟 RULE flow complete: {reason}")
            return (decision, confidence, reason)
        
    except Exception as e:
        reason = f"SQL execution crashed: {str(e)}"
        logger.error(f"  ❌ {reason}", exc_info=True)
        return ("no", 0.0, reason)


# ============================================================================
# CONTENT Flow Agents
# ============================================================================

async def agent_capo_content(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.Capo (CONTENT flow)
    Initial validation of extraction request.
    Deterministically pass when the user typed 'extract <url>'.
    """
    logger.info("🤖 [model.Capo] Validating extraction request...")

    text = (message_body.get("raw_text") or "").strip().lower()
    if text.startswith("extract "):
        return ("yes", 0.99, "Recognized 'extract <url>' command")

    # Fallback: could not recognize extraction format
    decision = "no"
    confidence = 0.92
    reason = "Could not recognize extraction format. Usage: extract <url>"
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f}) - {reason}")
    return (decision, confidence, reason)


async def agent_verify_request_content(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifyRequest (CONTENT flow)
    Validate that user is asking for entity extraction and that a URL is present.
    """
    logger.info("🤖 [model.verifyRequest] Validating extraction semantics...")

    text = (message_body.get("raw_text") or "").strip()
    url = (message_body.get("url") or "").strip() or _parse_url_from_text(text)

    if url:
        return ("yes", 0.96, "URL detected for extraction")

    # If no URL yet, ask for one via HITL
    reason = "Please provide a URL. Usage: extract <url>"
    logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
    return ("no", 0.98, reason)


def _parse_url_from_text(text: str) -> Optional[str]:
    """Extract URL from text matching 'extract <url>' pattern; returns URL or None."""
    if not text:
        return None
    parts = text.strip().split()
    if len(parts) >= 2 and parts[0].lower() == "extract":
        return parts[1]
    return None


async def _http_get_text(url: str, timeout: float = 8.0) -> Tuple[str, int, str]:
    """Fetch URL content as text using stdlib in a background thread.
    Returns (text, status_code, content_type)."""
    import asyncio

    def _fetch():
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "PatternFactoryBot/1.0 (+https://example.local)",
                "Accept": "text/html, text/plain;q=0.9, */*;q=0.8",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", "")
                raw = resp.read(512_000)  # cap to 512KB for preview stage
                # Try charset from header
                charset = "utf-8"
                if "charset=" in ctype:
                    try:
                        charset = ctype.split("charset=")[-1].split(";")[0].strip()
                    except Exception:
                        pass
                try:
                    text = raw.decode(charset, errors="replace")
                except Exception:
                    text = raw.decode("utf-8", errors="replace")
                return text, status, ctype
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = str(e)
            return body, getattr(e, "code", 500), e.headers.get("Content-Type", "") if hasattr(e, "headers") else ""
        except Exception as e:
            return str(e), 0, ""

    return await asyncio.to_thread(_fetch)


def _extract_post_title_and_subtitle(html: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract post title and subtitle from HTML.

    Patterns:
    - Title: <h1 ... class="post-title ...">TITLE</h1>
    - Subtitle: <h3 ... class="subtitle ...">SUBTITLE</h3>

    Returns: (title, subtitle) or (None, None) if not found
    """
    title = None
    subtitle = None

    # Extract title from h1 with post-title class
    title_match = re.search(
        r'<h1[^>]*class="[^"]*post-title[^"]*"[^>]*>(.+?)</h1>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if title_match:
        title = title_match.group(1).strip()
        # Remove any remaining HTML tags
        title = re.sub(r'<[^>]+>', '', title).strip()

    # Extract subtitle from h3 with subtitle class
    subtitle_match = re.search(
        r'<h3[^>]*class="[^"]*subtitle[^"]*"[^>]*>(.+?)</h3>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if subtitle_match:
        subtitle = subtitle_match.group(1).strip()
        subtitle = re.sub(r'<[^>]+>', '', subtitle).strip()

    return (title, subtitle)


def _extract_published_date(html: str) -> Optional[str]:
    """
    Extract published date from HTML like 'Oct 24, 2025'.
    Returns the matched date string or None if not found.
    """
    # Prefer dates inside likely meta/publish elements but fall back to any match
    patterns = [
        r'<(?:div|span)[^>]*class="[^"]*(meta|publish|date)[^"]*"[^>]*>\s*([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\s*</',
        r'\b([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\b',
    ]
    for pat in patterns:
        m = re.search(pat, html, re.IGNORECASE | re.DOTALL)
        if m:
            # If grouped, last group is the date
            return (m.group(2) if m.lastindex and m.lastindex >= 2 else m.group(1)).strip()
    return None

def _preprocess_html_for_extraction(html: str) -> str:
    """
    Preprocess HTML to clean text for LLM extraction.
    Removes scripts, styles, and HTML tags while preserving readability.
    
    This makes pattern headings and article content much more visible to the LLM
    by removing CSS classes, nested divs, spans, and other HTML noise.
    """
    if not html:
        return ""
    
    # Remove script and style tags and their content
    text = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.IGNORECASE | re.DOTALL)
    
    # Replace common block elements with newlines for readability
    text = re.sub(r'</(?:div|p|section|article|header|footer|main)[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</(?:h[1-6])[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</li[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</blockquote[^>]*>', '\n', text, flags=re.IGNORECASE)
    
    # Remove all HTML tags (including attributes)
    text = re.sub(r'<[^>]+>', '', text)
    
    # Decode common HTML entities
    text = text.replace('&nbsp;', ' ')
    text = text.replace('&lt;', '<')
    text = text.replace('&gt;', '>')
    text = text.replace('&amp;', '&')
    text = text.replace('&quot;', '"')
    text = text.replace('&apos;', "'")
    
    # Clean up excessive whitespace
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    text = '\n'.join(lines)
    
    # Remove excessive blank lines (more than 2 in a row)
    while '\n\n\n' in text:
        text = text.replace('\n\n\n', '\n\n')
    
    return text


def _get_extract_content_system_prompt(context_builder) -> Optional[str]:
    """
    Load the EXTRACT_CONTENT system prompt from pattern-factory.yaml CONTENT section.
    Returns the prompt string or None if not found.
    """
    try:
        yaml_data = context_builder.yaml_data if hasattr(context_builder, 'yaml_data') else {}
        content_rules = yaml_data.get("CONTENT", [])
        for rule in content_rules:
            if rule.get("rule_code") == "EXTRACT_CONTENT":
                prompt = rule.get("prompt", "").strip()
                if prompt:
                    return prompt
    except Exception as e:
        logger.warning(f"[getExtractContentPrompt] Failed to load prompt from YAML: {e}")
    return None


async def agent_request_to_extract_entities(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.requestToExtractEntities (CONTENT flow)
    Generalized entity extraction agent.
    
    Behavior:
    - User types: 'extract <url>'
    - Agent performs HTTP GET
    - Calls LLM with EXTRACT_CONTENT system prompt from YAML
    - Returns decision="no" with JSON structure (posts, patterns, orgs, guests, links) for human review
    """
    logger.info("🤖 [model.requestToExtractEntities] Fetching and extracting entities...")

    # IMPORTANT: Clear stale metadata from previous extraction
    message_body.pop("url", None)
    message_body.pop("post_title", None)
    message_body.pop("post_subtitle", None)
    message_body.pop("published_at", None)
    message_body.pop("content_summary", None)
    message_body.pop("http_status", None)
    message_body.pop("content_type", None)
    message_body.pop("content_preview", None)
    message_body.pop("extracted_entities", None)

    raw_text = (message_body.get("raw_text") or "").strip()
    # Prioritize URL from raw_text
    url: Optional[str] = _parse_url_from_text(raw_text)
    if not url:
        url = (message_body.get("url") or "").strip() or None

    if not url:
        reason = "No URL provided. Usage: extract <url>"
        logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
        return ("no", 0.98, reason)

    # Normalize URL
    parsed = urlparse(url)
    if not parsed.scheme:
        url = f"https://{url}"
        parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        reason = f"Invalid URL: {url}"
        logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
        return ("no", 0.98, reason)

    # Fetch HTML
    text, status, ctype = await _http_get_text(url)
    message_body["url"] = url
    message_body["http_status"] = status
    message_body["content_type"] = ctype
    message_body["content_preview"] = (text or "").replace("\n", " ").replace("\r", " ")[:80]

    if status != 200:
        reason = f"HTTP {status} fetching {url}"
        logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)

    # Load system prompt from YAML
    context_builder = message_body.get("_ctx")
    system_prompt = _get_extract_content_system_prompt(context_builder) if context_builder else None

    if not system_prompt:
        reason = "Could not load EXTRACT_CONTENT system prompt from YAML"
        logger.warning(f"  Decision: no (confidence: 0.70) - {reason}")
        return ("no", 0.70, reason)

    # Call LLM to extract entities (posts, patterns, orgs, guests, links)
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        reason = "No OPENAI_API_KEY set; cannot extract entities"
        logger.warning(f"  Decision: no (confidence: 0.70) - {reason}")
        return ("no", 0.70, reason)

    try:
        # Detect content source (Stories or Substack)
        content_source = "substack"
        normalized_url = url
        
        if "/cards/" in url:
            # Stories URL - normalize to /cards/view/story/{uuid} format
            content_source = "stories"
            # Extract UUID from URL (pattern: /cards/{uuid}/story or /cards/{uuid}/story/...)
            match = re.search(r'/cards/([a-f0-9\-]+)(?:/story)?', url)
            if match:
                uuid = match.group(1)
                # Extract base URL (scheme + netloc)
                parsed = urlparse(url)
                base_url = f"{parsed.scheme}://{parsed.netloc}"
                normalized_url = f"{base_url}/cards/view/story/{uuid}"
                logger.info(f"  [Content Detection] Detected Stories source, normalized URL: {normalized_url}")
        
        client = OpenAI(api_key=api_key)
        
        # Preprocess HTML to clean text: remove scripts, styles, and tags
        # This makes pattern headings and article content much more visible to the LLM
        clean_text = _preprocess_html_for_extraction(text or "")
        
        # Provide input in the exact structure the prompt expects
        max_chars = 200000
        input_payload = {
            "url": normalized_url,
            "markup": clean_text[:max_chars],
            "content_source": content_source,
        }
        user_message = json.dumps(input_payload, ensure_ascii=False)
        
        logger.info(f"  [LLM Call] Sending payload: url len={len(normalized_url)}, cleaned markup len={len(input_payload['markup'])}, source={content_source}")
        logger.info(f"  [LLM Call] System prompt length: {len(system_prompt)} chars")
        logger.debug(f"  [LLM Call] System prompt (first 1000 chars): {system_prompt[:1000]}")
        
        response = await _call_openai_async(
            client=client,
            system_prompt=system_prompt,
            user_message=user_message,
            model="gpt-4o-mini",
            temperature=0.2,
            timeout=30.0,
        )

        logger.info(f"  [LLM Response] Received {len(response)} chars")
        logger.debug(f"  [LLM Response] First 500 chars: {response[:500]}")

        # Parse LLM response
        try:
            llm_obj = json.loads(response)
        except json.JSONDecodeError as e:
            logger.error(f"  [LLM Response] Failed to parse JSON: {e}")
            logger.error(f"  [LLM Response] Raw response: {response[:1000]}")
            raise
        
        logger.info(f"  [Extraction] Parsed JSON successfully")
        if isinstance(llm_obj, dict):
            logger.info(f"  [Extraction] Top-level keys: {list(llm_obj.keys())}")
            if isinstance(llm_obj.get("messageBody"), dict):
                patterns = llm_obj["messageBody"].get("patterns", [])
                if patterns:
                    logger.info(f"  [DEBUG] Raw patterns from LLM: {json.dumps(patterns, indent=2)[:1000]}")
        
        # Accept both envelope-style and bare-payload outputs
        extracted_data = None
        if isinstance(llm_obj, dict):
            if all(k in llm_obj for k in ["orgs", "guests", "posts", "patterns", "pattern_post_link", "pattern_org_link", "pattern_guest_link"]):
                extracted_data = llm_obj
            elif isinstance(llm_obj.get("messageBody"), dict):
                extracted_data = llm_obj.get("messageBody")
                logger.info("  [Extraction] Using messageBody payload from LLM envelope")
        
        if extracted_data is None or not isinstance(extracted_data, dict):
            logger.warning("  [Extraction] LLM did not return expected structure; initializing empty payload")
            extracted_data = {}
        
        # Validate and normalize structure
        required_keys = ["orgs", "guests", "posts", "patterns", "pattern_post_link", "pattern_org_link", "pattern_guest_link"]
        for key in required_keys:
            if key not in extracted_data:
                logger.warning(f"  [Extraction] Missing key: {key}")
                extracted_data[key] = []
            elif not isinstance(extracted_data[key], list):
                logger.warning(f"  [Extraction] {key} is not a list: {type(extracted_data[key])}")
                extracted_data[key] = []
            else:
                logger.info(f"  [Extraction] {key}: {len(extracted_data[key])} items")
        
        # Deterministic fallback: ensure at least one post from H1/H3 if available
        if len(extracted_data.get("posts", [])) == 0:
            title, subtitle = _extract_post_title_and_subtitle(text or "")
            published = _extract_published_date(text or "")
            if title:
                logger.info("  [Fallback] Creating post from H1/H3 extraction")
                # Keywords via LLM (fallback to heuristic)
                preview_for_llm = (text or "")[:4000]
                extracted_data["posts"].append({
                    "name": title,
                    "description": subtitle,
                    "content_url": normalized_url,
                    "content_source": content_source,
                    "published_at": published,
                })
        
        # Store extracted entities in message_body for next agent
        message_body["extracted_entities"] = extracted_data
        
        # Build user-friendly summary (don't expose full JSON)
        posts = extracted_data.get("posts", [])
        post_summary = ""
        if posts:
            first_post = posts[0]
            post_name = first_post.get("name", "Unknown")
            published_at = first_post.get("published_at", "Unknown date")
            post_summary = f"Post: '{post_name}' ({published_at})"
        
        # Build summary of entities
        orgs = extracted_data.get("orgs", [])
        guests = extracted_data.get("guests", [])
        patterns = extracted_data.get("patterns", [])
        
        summary_lines = []
        if post_summary:
            summary_lines.append(post_summary)
        if orgs:
            org_names = ", ".join([o.get("name", "") for o in orgs if o.get("name")])
            summary_lines.append(f"Organizations: {org_names}")
        if guests:
            guest_names = ", ".join([g.get("name", "") for g in guests if g.get("name")])
            summary_lines.append(f"Guests: {guest_names}")
        if patterns:
            pattern_names = ", ".join([p.get("name", "") for p in patterns if p.get("name")])
            summary_lines.append(f"Patterns: {pattern_names}")
        
        reason = "\n".join(summary_lines) if summary_lines else "Extraction complete (no entities found)"
        
        logger.info(f"  Decision: yes (confidence: 0.96) - Extraction complete")
        logger.info(f"  [Extraction] {reason}")
        return ("yes", 0.96, reason)

    except json.JSONDecodeError as e:
        reason = f"LLM response is not valid JSON: {str(e)}"
        logger.warning(f"  Decision: no (confidence: 0.60) - {reason}")
        return ("no", 0.60, reason)
    except Exception as e:
        reason = f"Entity extraction failed: {str(e)}"
        logger.error(f"  Decision: no (confidence: 0.60) - {reason}", exc_info=True)
        return ("no", 0.60, reason)


async def agent_verify_upsert(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifyUpsert (CONTENT flow)
    Validate the entity extraction payload before passing to PostgreSQL upsert.
    
    Responsibilities:
    1. STRUCTURAL VALIDITY: All required arrays exist, valid JSON
    2. REQUIRED FIELDS: Orgs/Guests/Posts have name; Patterns have name+kind
    3. LINK TABLE CONSISTENCY: References match extracted entities
    4. SAFETY VALIDATION: No SQL injection, unescaped characters
    5. SEMANTIC CHECKS: URL/source consistency, valid timestamps
    
    Returns decision="yes" to route to tool.executeSQL if valid.
    Returns decision="no" with error details for human review if invalid.
    """
    logger.info("🤖 [model.verifyUpsert] Verifying upsert payload structure and referential integrity...")
    
    # Extract the payload from message_body
    # It should be stored from agent_request_to_extract_entities
    extracted_entities = message_body.get("extracted_entities", {})
    url = message_body.get("url", "")
    
    if not extracted_entities:
        reason = "No extracted entities found in message_body"
        logger.warning(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)
    
    # Validate structural validity
    required_keys = ["orgs", "guests", "posts", "patterns", "pattern_post_link", "pattern_org_link", "pattern_guest_link"]
    missing_keys = [k for k in required_keys if k not in extracted_entities]
    
    if missing_keys:
        reason = f"Missing required array keys: {', '.join(missing_keys)}"
        logger.warning(f"  Decision: no (confidence: 0.92) - {reason}")
        return ("no", 0.92, reason)
    
    # Validate all values are lists
    for key in required_keys:
        if not isinstance(extracted_entities.get(key), list):
            reason = f"Field '{key}' must be an array, got {type(extracted_entities[key]).__name__}"
            logger.warning(f"  Decision: no (confidence: 0.91) - {reason}")
            return ("no", 0.91, reason)
    
    # Validate required fields for each entity type
    
    # ORGS: name must exist and be non-empty
    for i, org in enumerate(extracted_entities.get("orgs", [])):
        if not isinstance(org, dict):
            reason = f"Org at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not org.get("name") or not isinstance(org.get("name"), str) or not org.get("name").strip():
            reason = f"Org at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # GUESTS: name must exist and be non-empty
    for i, guest in enumerate(extracted_entities.get("guests", [])):
        if not isinstance(guest, dict):
            reason = f"Guest at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not guest.get("name") or not isinstance(guest.get("name"), str) or not guest.get("name").strip():
            reason = f"Guest at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # POSTS: name must exist and be non-empty
    for i, post in enumerate(extracted_entities.get("posts", [])):
        if not isinstance(post, dict):
            reason = f"Post at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not post.get("name") or not isinstance(post.get("name"), str) or not post.get("name").strip():
            reason = f"Post at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # PATTERNS: name and kind must exist
    for i, pattern in enumerate(extracted_entities.get("patterns", [])):
        if not isinstance(pattern, dict):
            reason = f"Pattern at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not pattern.get("name") or not isinstance(pattern.get("name"), str) or not pattern.get("name").strip():
            reason = f"Pattern at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not pattern.get("kind") or not isinstance(pattern.get("kind"), str) or not pattern.get("kind").strip():
            reason = f"Pattern at index {i} missing or empty 'kind' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # Validate link table consistency
    
    # Build sets of entity names for referential integrity checks
    org_names = {org.get("name", "").strip() for org in extracted_entities.get("orgs", []) if org.get("name")}
    guest_names = {guest.get("name", "").strip() for guest in extracted_entities.get("guests", []) if guest.get("name")}
    post_names = {post.get("name", "").strip() for post in extracted_entities.get("posts", []) if post.get("name")}
    pattern_names = {pattern.get("name", "").strip() for pattern in extracted_entities.get("patterns", []) if pattern.get("name")}
    
    # pattern_post_link: post_name must match an extracted post.name
    for i, link in enumerate(extracted_entities.get("pattern_post_link", [])):
        if not isinstance(link, dict):
            reason = f"pattern_post_link at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        post_name = link.get("post_name", "").strip()
        if not post_name:
            reason = f"pattern_post_link at index {i} missing 'post_name'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        if post_name not in post_names:
            reason = f"pattern_post_link references non-existent post '{post_name}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # pattern_org_link: org_name must match an extracted org.name
    for i, link in enumerate(extracted_entities.get("pattern_org_link", [])):
        if not isinstance(link, dict):
            reason = f"pattern_org_link at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        org_name = link.get("org_name", "").strip()
        if not org_name:
            reason = f"pattern_org_link at index {i} missing 'org_name'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        if org_name not in org_names:
            reason = f"pattern_org_link references non-existent org '{org_name}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # pattern_guest_link: guest_name must match an extracted guest.name
    for i, link in enumerate(extracted_entities.get("pattern_guest_link", [])):
        if not isinstance(link, dict):
            reason = f"pattern_guest_link at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        guest_name = link.get("guest_name", "").strip()
        if not guest_name:
            reason = f"pattern_guest_link at index {i} missing 'guest_name'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        if guest_name not in guest_names:
            reason = f"pattern_guest_link references non-existent guest '{guest_name}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # Safety validation: check for SQL injection patterns and unescaped characters
    # This is a simple heuristic check; full escaping is done by the database
    dangerous_patterns = [";", "--", "/*", "*/", "xp_", "sp_"]
    
    for org in extracted_entities.get("orgs", []):
        for value in org.values():
            if isinstance(value, str):
                for pattern in dangerous_patterns:
                    if pattern in value.lower():
                        # "--" is OK in names, but not as part of actual SQL
                        if pattern == "--" and value.strip().endswith("--"):
                            continue
                        if pattern != "--":  # Allow dashes in names
                            reason = f"Org name contains suspicious pattern: {value[:50]}"
                            logger.warning(f"  Decision: no (confidence: 0.85) - {reason}")
                            return ("no", 0.85, reason)
    
    # Semantic checks: URL and source consistency
    # All extracted entities should have the same content_url and content_source
    expected_source = "substack"  # From the extraction request
    
    for post in extracted_entities.get("posts", []):
        if post.get("content_source") and post.get("content_source") != expected_source:
            logger.warning(f"  Post source mismatch: expected {expected_source}, got {post.get('content_source')}")
    
    # Validate timestamps (if present) are valid ISO format or null
    for post in extracted_entities.get("posts", []):
        pub_date = post.get("published_at")
        if pub_date and not isinstance(pub_date, (str, type(None))):
            reason = f"Post published_at must be a string (ISO format) or null, got {type(pub_date).__name__}"
            logger.warning(f"  Decision: no (confidence: 0.87) - {reason}")
            return ("no", 0.87, reason)
    
    # All validations passed
    decision = "yes"
    confidence = 0.94
    entity_summary = f"orgs={len(extracted_entities.get('orgs', []))} guests={len(extracted_entities.get('guests', []))} posts={len(extracted_entities.get('posts', []))} patterns={len(extracted_entities.get('patterns', []))}"
    reason = f"Payload validation passed: {entity_summary}"
    
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
    logger.info(f"  ✅ All structural, referential, and safety checks passed")
    return (decision, confidence, reason)


# ============================================================================
# CARD Flow Agents (Risk Model Extraction from Card Markdown)
# ============================================================================

def _get_gen_risk_model_system_prompt(context_builder) -> Optional[str]:
    """
    Load the GEN_RISK_MODEL system prompt from pattern-factory.yaml CONTENT section.
    Returns the prompt string or None if not found.
    """
    try:
        yaml_data = context_builder.yaml_data if hasattr(context_builder, 'yaml_data') else {}
        content_rules = yaml_data.get("CONTENT", [])
        for rule in content_rules:
            if rule.get("rule_code") == "GEN_RISK_MODEL":
                prompt = rule.get("prompt", "").strip()
                if prompt:
                    return prompt
    except Exception as e:
        logger.warning(f"[getGenRiskModelPrompt] Failed to load prompt from YAML: {e}")
    return None


def _get_verify_upsert_risk_model_system_prompt(context_builder) -> Optional[str]:
    """
    Load the VERIFY_UPSERT_RISK_MODEL system prompt from pattern-factory.yaml CONTENT section.
    Returns the prompt string or None if not found.
    """
    try:
        yaml_data = context_builder.yaml_data if hasattr(context_builder, 'yaml_data') else {}
        content_rules = yaml_data.get("CONTENT", [])
        for rule in content_rules:
            if rule.get("rule_code") == "VERIFY_UPSERT_RISK_MODEL":
                prompt = rule.get("prompt", "").strip()
                if prompt:
                    return prompt
    except Exception as e:
        logger.warning(f"[getVerifyUpsertRiskModelPrompt] Failed to load prompt from YAML: {e}")
    return None


async def agent_request_to_extract_risk_model(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.requestToExtractRiskModel (CARD flow)
    Extract threats, vulnerabilities, countermeasures from card markdown.
    
    Behavior:
    - Receives card URL from message_body["card_url"] (set by verifyRequest_generate)
    - Fetches markdown from the card URL
    - Extracts model_id and card_id from URL parameters
    - Calls LLM with GEN_RISK_MODEL system prompt from YAML
    - Returns decision="no" with JSON structure for human review (HITL pattern)
    - Stores extracted payload in message_body["extracted_entities"]
    """
    logger.info("🤖 [model.requestToExtractRiskModel] Extracting risk model from card markdown...")

    # Clear stale metadata from previous extraction
    message_body.pop("extracted_entities", None)

    card_url = message_body.get("card_url", "").strip()
    if not card_url:
        reason = "No card URL provided. Expected card_url in message_body (set by verifyRequest_generate)."
        logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
        return ("no", 0.98, reason)

    # Fetch the markdown from the card URL
    logger.info(f"  [Fetch] Fetching markdown from: {card_url}")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(card_url)
            response.raise_for_status()
            story = response.text.strip()
    except Exception as e:
        reason = f"Failed to fetch card markdown from URL: {str(e)}"
        logger.error(f"  Decision: no (confidence: 0.60) - {reason}")
        return ("no", 0.60, reason)

    if not story:
        reason = "Fetched card story is empty."
        logger.info(f"  Decision: no (confidence: 0.98) - {reason}")
        return ("no", 0.98, reason)

    logger.info(f"  [Fetch] Successfully fetched {len(story)} chars of markdown")

    # Extract card_id from the card URL
    # URL format: http://localhost:5173/cards/{card_id}/story
    # model_id will be fetched from public.active_models table
    
    try:
        parsed_url = urlparse(card_url)
        path_parts = parsed_url.path.strip("/").split("/")
        
        # Extract card_id from path (format: cards/{card_id}/story)
        card_id = None
        if len(path_parts) >= 2 and path_parts[0] == "cards":
            card_id = path_parts[1]
        
        logger.info(f"  [URL Parse] card_id={card_id}")
        
        if not card_id:
            reason = "Could not extract card_id from URL. Expected format: /cards/{card_id}/story"
            logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
            return ("no", 0.95, reason)
    except Exception as e:
        reason = f"Failed to parse card URL: {str(e)}"
        logger.error(f"  Decision: no (confidence: 0.90) - {reason}")
        return ("no", 0.90, reason)
    
    # Get model_id from /active-model API endpoint
    api_base = os.getenv("API_BASE", "http://localhost:8000")
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{api_base}/active-model")
            response.raise_for_status()
            data = response.json()
            model_id = data.get("model_id")
            
            if not model_id:
                reason = "No active model found. Please activate a model first."
                logger.info(f"  Decision: no (confidence: 0.95) - {reason}")
                return ("no", 0.95, reason)
            
            logger.info(f"  [API Call] Retrieved model_id={model_id} from /active-model endpoint")
    except Exception as e:
        reason = f"Failed to fetch active model from API: {str(e)}"
        logger.error(f"  Decision: no (confidence: 0.60) - {reason}")
        return ("no", 0.60, reason)

    # Load system prompt from YAML
    context_builder = message_body.get("_ctx")
    system_prompt = _get_gen_risk_model_system_prompt(context_builder) if context_builder else None

    if not system_prompt:
        reason = "Could not load GEN_RISK_MODEL system prompt from YAML"
        logger.warning(f"  Decision: no (confidence: 0.70) - {reason}")
        return ("no", 0.70, reason)

    # Call LLM to extract risk model entities
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        reason = "No OPENAI_API_KEY set; cannot extract risk model"
        logger.warning(f"  Decision: no (confidence: 0.70) - {reason}")
        return ("no", 0.70, reason)

    try:
        client = OpenAI(api_key=api_key)
        
        # Provide input in the exact structure the prompt expects
        max_chars = 60000
        input_payload = {
            "story": (story)[:max_chars],
            "model_id": str(model_id),
            "card_id": str(card_id),
        }
        user_message = json.dumps(input_payload, ensure_ascii=False)
        
        logger.info(f"  [LLM Call] Sending payload: story len={len(input_payload['story'])}, model_id={model_id}, card_id={card_id}")
        logger.info(f"  [LLM Call] System prompt length: {len(system_prompt)} chars")
        
        response = await _call_openai_async(
            client=client,
            system_prompt=system_prompt,
            user_message=user_message,
            model="gpt-5.5",  # Using GPT-5.5 for superior structured extraction
            temperature=1.0,  # gpt-5.5 only supports temperature=1.0 (default)
            timeout=300.0,  # 5-minute timeout for large payload processing
        )

        logger.info(f"  [LLM Response] Received {len(response)} chars")
        logger.debug(f"  [LLM Response] First 500 chars: {response[:500]}")

        # Parse LLM response
        try:
            llm_obj = json.loads(response)
        except json.JSONDecodeError as e:
            logger.error(f"  [LLM Response] Failed to parse JSON: {e}")
            logger.error(f"  [LLM Response] Raw response: {response[:1000]}")
            raise
        
        logger.info(f"  [Extraction] Parsed JSON successfully")
        if isinstance(llm_obj, dict):
            logger.info(f"  [Extraction] Top-level keys: {list(llm_obj.keys())}")
        
        # Accept both envelope-style and bare-payload outputs
        extracted_data = None
        if isinstance(llm_obj, dict):
            if all(k in llm_obj for k in ["assets", "threats", "vulnerabilities", "countermeasures", "asset_threat", "vulnerability_threat", "countermeasure_threat"]):
                extracted_data = llm_obj
            elif isinstance(llm_obj.get("messageBody"), dict):
                extracted_data = llm_obj.get("messageBody")
                logger.info("  [Extraction] Using messageBody payload from LLM envelope")
        
        if extracted_data is None or not isinstance(extracted_data, dict):
            logger.warning("  [Extraction] LLM did not return expected structure; initializing empty payload")
            extracted_data = {}
        
        # Validate and normalize structure
        required_keys = ["assets", "threats", "vulnerabilities", "countermeasures", "asset_threat", "vulnerability_threat", "countermeasure_threat"]
        for key in required_keys:
            if key not in extracted_data:
                logger.warning(f"  [Extraction] Missing key: {key}")
                extracted_data[key] = []
            elif not isinstance(extracted_data[key], list):
                logger.warning(f"  [Extraction] {key} is not a list: {type(extracted_data[key])}")
                extracted_data[key] = []
            else:
                logger.info(f"  [Extraction] {key}: {len(extracted_data[key])} items")
        
        # Add model_id and card_id to extracted data (required by upsert procedure)
        extracted_data["model_id"] = str(model_id)
        extracted_data["card_id"] = str(card_id)
        
        # Store extracted entities in message_body for next agent
        message_body["extracted_entities"] = extracted_data
        
        # Build user-friendly summary
        assets = extracted_data.get("assets", [])
        threats = extracted_data.get("threats", [])
        vulns = extracted_data.get("vulnerabilities", [])
        cms = extracted_data.get("countermeasures", [])
        
        summary_lines = []
        if assets:
            asset_names = ", ".join([a.get("name", "") for a in assets if a.get("name")])
            summary_lines.append(f"Assets: {asset_names}")
        if threats:
            threat_names = ", ".join([t.get("name", "") for t in threats if t.get("name")])
            summary_lines.append(f"Threats: {threat_names}")
        if vulns:
            vuln_names = ", ".join([v.get("name", "") for v in vulns if v.get("name")])
            summary_lines.append(f"Vulnerabilities: {vuln_names}")
        if cms:
            cm_names = ", ".join([c.get("name", "") for c in cms if c.get("name")])
            summary_lines.append(f"Countermeasures: {cm_names}")
        
        reason = "\n".join(summary_lines) if summary_lines else "Extraction complete (no entities found)"
        
        logger.info(f"  Decision: yes (confidence: 0.96) - Extraction complete")
        logger.info(f"  [Extraction] {reason}")
        return ("yes", 0.96, reason)

    except json.JSONDecodeError as e:
        reason = f"LLM response is not valid JSON: {str(e)}"
        logger.warning(f"  Decision: no (confidence: 0.60) - {reason}")
        return ("no", 0.60, reason)
    except Exception as e:
        reason = f"Risk model extraction failed: {str(e)}"
        logger.error(f"  Decision: no (confidence: 0.60) - {reason}", exc_info=True)
        return ("no", 0.60, reason)


async def agent_verify_upsert_risk_model(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    model.verifyUpsertRiskModel (CARD flow)
    Validate the risk model extraction payload before passing to PostgreSQL upsert.
    
    Responsibilities:
    1. STRUCTURAL VALIDITY: All required arrays exist, valid JSON
    2. REQUIRED FIELDS: Threats have tag/name/domain/probability; Vulns/CMs have name
    3. LINK TABLE CONSISTENCY: References match extracted entities, no orphans
    4. SAFETY VALIDATION: No SQL injection, unescaped characters
    5. SEMANTIC CHECKS: model_id and card_id present and valid
    
    Returns decision="yes" to route to tool.executeSQL if valid.
    Returns decision="no" with error details for human review if invalid.
    """
    logger.info("🤖 [model.verifyUpsertRiskModel] Verifying risk model payload structure and referential integrity...")
    
    # Extract the payload from message_body
    extracted_entities = message_body.get("extracted_entities", {})
    model_id = extracted_entities.get("model_id")
    card_id = extracted_entities.get("card_id")
    
    if not extracted_entities:
        reason = "No extracted entities found in message_body"
        logger.warning(f"  Decision: no (confidence: 0.95) - {reason}")
        return ("no", 0.95, reason)
    
    # Validate model_id and card_id
    if not model_id:
        reason = "model_id is missing from extracted entities"
        logger.warning(f"  Decision: no (confidence: 0.93) - {reason}")
        return ("no", 0.93, reason)
    
    if not card_id:
        reason = "card_id is missing from extracted entities"
        logger.warning(f"  Decision: no (confidence: 0.93) - {reason}")
        return ("no", 0.93, reason)
    
    # Validate structural validity
    required_keys = ["assets", "threats", "vulnerabilities", "countermeasures", "asset_threat", "vulnerability_threat", "countermeasure_threat"]
    missing_keys = [k for k in required_keys if k not in extracted_entities]
    
    if missing_keys:
        reason = f"Missing required array keys: {', '.join(missing_keys)}"
        logger.warning(f"  Decision: no (confidence: 0.92) - {reason}")
        return ("no", 0.92, reason)
    
    # Validate all values are lists
    for key in required_keys:
        if not isinstance(extracted_entities.get(key), list):
            reason = f"Field '{key}' must be an array, got {type(extracted_entities[key]).__name__}"
            logger.warning(f"  Decision: no (confidence: 0.91) - {reason}")
            return ("no", 0.91, reason)
    
    # Validate required fields for each entity type
    
    # ASSETS: tag, name, fixed_value, recurring_value required; asset tags must be unique
    asset_tags = set()
    for i, asset in enumerate(extracted_entities.get("assets", [])):
        if not isinstance(asset, dict):
            reason = f"Asset at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        
        # Check required fields
        for req_field in ["tag", "name"]:
            if not asset.get(req_field) or not isinstance(asset.get(req_field), str) or not asset.get(req_field).strip():
                reason = f"Asset at index {i} missing or empty required field '{req_field}'"
                logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
                return ("no", 0.89, reason)
        
        # Check numeric fields
        for num_field in ["fixed_value", "recurring_value"]:
            val = asset.get(num_field)
            if not isinstance(val, (int, float)) or val < 0:
                reason = f"Asset at index {i} field '{num_field}' must be numeric >= 0, got {val}"
                logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
                return ("no", 0.89, reason)
        
        # Check tag uniqueness
        tag = asset.get("tag", "").strip()
        if tag in asset_tags:
            reason = f"Asset tag '{tag}' is not unique (duplicate at index {i})"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        asset_tags.add(tag)
    
    # THREATS: tag, name, domain, probability required; threat tags must be unique
    threat_tags = set()
    for i, threat in enumerate(extracted_entities.get("threats", [])):
        if not isinstance(threat, dict):
            reason = f"Threat at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        
        for req_field in ["tag", "name", "domain", "probability"]:
            if not threat.get(req_field):
                reason = f"Threat at index {i} missing required field '{req_field}'"
                logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
                return ("no", 0.89, reason)
        
        tag = threat.get("tag", "").strip()
        if tag in threat_tags:
            reason = f"Threat tag '{tag}' is not unique (duplicate at index {i})"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        threat_tags.add(tag)
    
    # VULNERABILITIES: name required
    for i, vuln in enumerate(extracted_entities.get("vulnerabilities", [])):
        if not isinstance(vuln, dict):
            reason = f"Vulnerability at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not vuln.get("name") or not isinstance(vuln.get("name"), str) or not vuln.get("name").strip():
            reason = f"Vulnerability at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # COUNTERMEASURES: name required
    for i, cm in enumerate(extracted_entities.get("countermeasures", [])):
        if not isinstance(cm, dict):
            reason = f"Countermeasure at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
        if not cm.get("name") or not isinstance(cm.get("name"), str) or not cm.get("name").strip():
            reason = f"Countermeasure at index {i} missing or empty 'name' field"
            logger.warning(f"  Decision: no (confidence: 0.89) - {reason}")
            return ("no", 0.89, reason)
    
    # Validate link table consistency
    
    # Build sets of entity identifiers for referential integrity checks
    vuln_names = {v.get("name", "").strip() for v in extracted_entities.get("vulnerabilities", []) if v.get("name")}
    cm_tags = {c.get("tag", "").strip() for c in extracted_entities.get("countermeasures", []) if c.get("tag")}
    
    # asset_threat: asset_tag and threat_tag must reference valid tags
    for i, link in enumerate(extracted_entities.get("asset_threat", [])):
        if not isinstance(link, dict):
            reason = f"asset_threat at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        asset_tag = link.get("asset_tag", "").strip()
        threat_tag = link.get("threat_tag", "").strip()
        
        if asset_tag not in asset_tags:
            reason = f"asset_threat at index {i} references non-existent asset tag '{asset_tag}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        if threat_tag not in threat_tags:
            reason = f"asset_threat at index {i} references non-existent threat tag '{threat_tag}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # vulnerability_threat: vulnerability_name and threat_tag must reference valid entities
    for i, link in enumerate(extracted_entities.get("vulnerability_threat", [])):
        if not isinstance(link, dict):
            reason = f"vulnerability_threat at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        vuln_name = link.get("vulnerability_name", "").strip()
        threat_tag = link.get("threat_tag", "").strip()
        
        if vuln_name not in vuln_names:
            reason = f"vulnerability_threat at index {i} references non-existent vulnerability '{vuln_name}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        if threat_tag not in threat_tags:
            reason = f"vulnerability_threat at index {i} references non-existent threat tag '{threat_tag}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # countermeasure_threat: countermeasure_tag and threat_tag must reference valid entities
    for i, link in enumerate(extracted_entities.get("countermeasure_threat", [])):
        if not isinstance(link, dict):
            reason = f"countermeasure_threat at index {i} is not an object"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        cm_tag = link.get("countermeasure_tag", "").strip()
        threat_tag = link.get("threat_tag", "").strip()
        
        if cm_tag not in cm_tags:
            reason = f"countermeasure_threat at index {i} references non-existent countermeasure tag '{cm_tag}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
        
        if threat_tag not in threat_tags:
            reason = f"countermeasure_threat at index {i} references non-existent threat tag '{threat_tag}'"
            logger.warning(f"  Decision: no (confidence: 0.88) - {reason}")
            return ("no", 0.88, reason)
    
    # Safety validation: check for SQL injection patterns
    dangerous_patterns = [";", "--", "/*", "*/", "xp_", "sp_"]
    
    for threat in extracted_entities.get("threats", []):
        for value in threat.values():
            if isinstance(value, str):
                for pattern in dangerous_patterns:
                    if pattern in value.lower() and pattern != "--":
                        reason = f"Threat contains suspicious pattern: {value[:50]}"
                        logger.warning(f"  Decision: no (confidence: 0.85) - {reason}")
                        return ("no", 0.85, reason)
    
    # All validations passed
    decision = "yes"
    confidence = 0.94
    entity_summary = f"assets={len(extracted_entities.get('assets', []))} threats={len(extracted_entities.get('threats', []))} vulns={len(extracted_entities.get('vulnerabilities', []))} cms={len(extracted_entities.get('countermeasures', []))}"
    reason = f"Payload validation passed: {entity_summary}"
    
    logger.info(f"  Decision: {decision} (confidence: {confidence:.2f})")
    logger.info(f"  ✅ All structural, referential, and safety checks passed")
    return (decision, confidence, reason)


# ============================================================================
# HELP Flow Agents (introspection: describe the available verbs)
# ============================================================================

# Fallback catalogue, used only when the VERBS entry in CAPO.yaml cannot be read.
# Keep in sync with prompts/rules/CAPO.yaml.
_FALLBACK_VERB_CATALOGUE = [
    {"verb": "RULE", "summary": "Query or build logical views over the database (natural language -> SQL -> materialized view).", "invoke": "RUN <rule_code>", "example": "show me the top 10 organizations by funding"},
    {"verb": "CONTENT", "summary": "Extract entities (organizations, guests, patterns, posts) from a URL.", "invoke": "EXTRACT <url>", "example": "extract https://example.substack.com/p/some-post"},
    {"verb": "GENERATE", "summary": "Generate a risk model (assets, threats, vulnerabilities, countermeasures) from a card story URL.", "invoke": "GENERATE <url>  (alias: CARD <url>)", "example": "generate http://localhost:5173/cards/<card_id>/story"},
    {"verb": "ENRICH", "summary": "Research and update an organization's funding, revenue or valuation.", "invoke": "ENRICH <org_name>", "example": "enrich acme corp"},
    {"verb": "FEELGOOD", "summary": "Extract a product's competitive-advantage (superiority) claim.", "invoke": "FEELGOOD <product_id|submission_number>", "example": "feelgood 42"},
    {"verb": "PROFILE", "summary": "Extract an FDA device profile (intended use, indications for use, device description).", "invoke": "PROFILE <product_id|submission_number>", "example": "profile 42"},
    {"verb": "COMPETITORS", "summary": "Find the top competing products for a device.", "invoke": "COMPETITOR <id>  (alias: COMPETITORS <id>)", "example": "competitors 42"},
    {"verb": "HELP", "summary": "Describe the available verbs, what they do, and how to call them.", "invoke": "HELP  (alias: VERBS)", "example": "what can you do?"},
]


def _get_verb_catalogue(context_builder) -> Optional[list]:
    """Load the VERBS catalogue (rule_code: VERBS) from CAPO.yaml, or None if unavailable."""
    try:
        yaml_data = context_builder.yaml_data if hasattr(context_builder, "yaml_data") else {}
        for entry in yaml_data.get("CAPO", []):
            if isinstance(entry, dict) and entry.get("rule_code") == "VERBS":
                verbs = entry.get("verbs")
                if isinstance(verbs, list) and verbs:
                    return verbs
    except Exception as e:
        logger.warning(f"[describeVerbs] Failed to load verb catalogue from YAML: {e}")
    return None


def format_verb_catalogue(verbs: list) -> str:
    """Render the verb catalogue as readable chat text."""
    lines = ["Pattern Agent - available verbs", ""]
    for entry in verbs:
        verb = str(entry.get("verb") or "").strip()
        if not verb:
            continue
        lines.append(f"{verb} - {str(entry.get('summary') or '').strip()}")
        invoke = str(entry.get("invoke") or "").strip()
        if invoke:
            lines.append(f"    Call it with: {invoke}")
        example = str(entry.get("example") or "").strip()
        if example:
            lines.append(f"    Example: {example}")
        lines.append("")
    lines.append('Any of these can also be triggered in plain language, e.g. "who competes with device 42?".')
    return "\n".join(lines).rstrip() + "\n"


async def tool_describe_verbs(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    tool.describeVerbs (HELP flow)

    Describe the available workflow verbs, what they do and how to call them.
    The catalogue is read from CAPO.yaml (rule_code: VERBS) so the answer cannot
    drift from the router prompt; a hardcoded catalogue is used only if the YAML
    entry is unavailable.
    """
    logger.info("🤖 [tool.describeVerbs] Describing available verbs...")
    context_builder = message_body.get("_ctx")
    verbs = _get_verb_catalogue(context_builder) or _FALLBACK_VERB_CATALOGUE
    text = format_verb_catalogue(verbs)
    return ("yes", 0.99, text)


# ============================================================================
# VERSION Flow Agents (system version + release notes)
# ============================================================================

_VERSION_NOTES_TERMS = (
    "release note", "release notes", "what's new", "whats new",
    "changelog", "change log", "what changed", "what's changed",
)


async def tool_answer_version(message_body: Dict[str, Any]) -> Tuple[str, float, str]:
    """
    tool.answerVersion (VERSION flow)

    Answer "what version are you running?" and "what are the release notes?".
    The version comes from prompts/rules/VERSION.yaml (mtime-cached); release
    notes are a read-only git log.
    """
    logger.info("🤖 [tool.answerVersion] Answering version question...")
    raw_text = (message_body.get("raw_text") or "").lower()
    if any(term in raw_text for term in _VERSION_NOTES_TERMS):
        return ("yes", 0.97, release_notes())
    return ("yes", 0.99, f"I'm running {version_string()}.")


# ============================================================================
# Agent Registry
# ============================================================================
# Import enrichment agents
from .enrichment import (
    agent_validate_org_name,
    agent_search_for_enrichment_data,
    agent_verify_extraction_results,
    agent_enrich_org_database,
)

# Import feelgood agents
from .feelgood import (
    agent_validate_product_id,  # Shared: used by both FEELGOOD and PROFILE
    agent_search_for_superiority,
    agent_extract_superiority_claim,
    tool_update_product_superiority,
)

# Import profile agents
from .profile import (
    agent_search_fda_database,
    agent_extract_device_profile,
    tool_update_product_profile,
)

# Import competitors agents
from .competitors import (
    agent_search_for_competitors,
    agent_upsert_competitors,
)

AGENT_REGISTRY = {
    # Pre-workflow language capo
    "model.LanguageCapo": agent_language_capo,

    # RULE flow
    "model.Capo_rule": agent_capo_rule,
    "model.verifyRequest": agent_verify_request,
    "model.ruleToSQL": agent_rule_to_sql,
    "model.verifySQL": agent_verify_sql,
    "tool.executeSQL": agent_execute_sql,
    
    # CONTENT flow
    "model.Capo_content": agent_capo_content,
    "model.verifyRequest_content": agent_verify_request_content,
    "model.requestToExtractEntities": agent_request_to_extract_entities,
    "model.verifyUpsert": agent_verify_upsert,
    
    # CARD/GENERATE flow
    "model.verifyRequest_generate": agent_verify_request_generate,
    "model.requestToExtractRiskModel": agent_request_to_extract_risk_model,
    "model.verifyUpsertRiskModel": agent_verify_upsert_risk_model,
    
    # ENRICH flow
    "model.validateOrgName": agent_validate_org_name,
    "model.searchForEnrichmentData": agent_search_for_enrichment_data,
    "model.verifyExtractionResults": agent_verify_extraction_results,
    "tool.enrichOrgDatabase": agent_enrich_org_database,
    
    # FEELGOOD flow (product superiority)
    "model.validateProductId": agent_validate_product_id,  # Shared with PROFILE
    "model.searchForSuperiority": agent_search_for_superiority,
    "model.extractSuperiorityClaim": agent_extract_superiority_claim,
    "tool.updateProductSuperiority": tool_update_product_superiority,
    
    # PROFILE flow (FDA device profiling)
    # Uses shared agent_validate_product_id above
    "model.searchFDADatabase": agent_search_fda_database,
    "model.extractDeviceProfile": agent_extract_device_profile,
    "tool.updateProductProfile": tool_update_product_profile,
    
    # COMPETITORS flow (product competition intelligence)
    # Uses shared agent_validate_product_id above
    "model.searchForCompetitors": agent_search_for_competitors,
    "tool.upsertCompetitors": agent_upsert_competitors,

    # HELP flow (introspection: describe the available verbs)
    "tool.describeVerbs": tool_describe_verbs,

    # VERSION flow (system version + release notes)
    "tool.answerVersion": tool_answer_version,
}


def _get_agent_for_verb(agent_name: str, verb: str):
    """
    Route to correct agent based on verb.
    
    Verbs:
    - RULE: rule extraction flow
    - CONTENT: content extraction from URLs flow  
    - CARD: risk model generation from card flow
    - GENERATE: alias for CARD
    """
    # Normalize GENERATE to CARD
    if verb == "GENERATE":
        verb = "CARD"
    
    match verb:
        case "RULE":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case "model.verifyRequest":
                    return agent_verify_request
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "CONTENT":
            match agent_name:
                case "model.Capo":
                    return agent_capo_content
                case "model.verifyRequest":
                    return agent_verify_request_content
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "CARD":
            # CARD flow - dedicated agents for risk model generation
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case "model.verifyRequest":
                    return agent_verify_request_generate  # Validate card URL
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "ENRICH":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "FEELGOOD":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "PROFILE":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case "COMPETITORS":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)

        case "HELP":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)

        case "VERSION":
            match agent_name:
                case "model.Capo":
                    return agent_capo_rule
                case _:
                    return AGENT_REGISTRY.get(agent_name)
        
        case _:
            logger.warning(f"Unknown verb: {verb}")
            return None


async def call_agent(agent_name: str, verb: str, message_body: Dict[str, Any]):
    """
    Call an agent by name and verb.
    
    Args:
        agent_name: Agent name (e.g., "model.Capo" or "model.LanguageCapo")
        verb: Workflow verb (RULE, CONTENT, CARD, or GENERATE). For LanguageCapo, verb is ignored.
        message_body: Message body
    
    Returns:
        - For normal agents: (decision, confidence, reason)
        - For model.LanguageCapo: (decision, confidence, reason, verb)
    """
    # Special-case language capo (pre-workflow classification)
    if agent_name == "model.LanguageCapo":
        try:
            return await agent_language_capo(message_body)
        except Exception as e:
            logger.error(f"❌ Agent {agent_name} crashed: {e}", exc_info=True)
            return ("no", 0.0, f"Agent error: {str(e)}", "RULE")

    # Route to correct agent based on verb
    agent_fn = _get_agent_for_verb(agent_name, verb)
    
    if not agent_fn:
        logger.error(f"❌ Unknown agent: {agent_name}")
        return ("no", 0.0, f"Unknown agent: {agent_name}")
    
    # Call agent
    try:
        decision, confidence, reason = await agent_fn(message_body)
        return (decision, confidence, reason)
    except Exception as e:
        logger.error(f"❌ Agent {agent_name} crashed: {e}", exc_info=True)
        return ("no", 0.0, f"Agent error: {str(e)}")
