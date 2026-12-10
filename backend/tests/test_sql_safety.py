"""Regression tests for the RULE-flow SQL execution hardening.

Guards the fix for the arbitrary-SQL-execution finding: a client could name
``tool.executeSQL`` directly as ``nextAgent`` in the message envelope and skip
``model.verifySQL``, which was the only approval gate. Three controls now stand
in the way:

1. ``WorkflowEngine.is_legal_resume_target`` rejects a ``nextAgent`` that is not
   a legal HITL resume point for the verb.
2. ``tool.executeSQL`` re-runs ``sql_safety_error`` before executing anything,
   so the sink does not depend on an earlier agent having run.
3. ``_safe_identifier`` stops a ``rule_code`` from breaking out of the quoted
   identifier in the ``DROP``/``CREATE VIEW`` statements.

These tests are pure unit tests: no database and no OpenAI key are required.
"""
from __future__ import annotations

import pytest

from backend.pitboss.agents import sql_safety_error
from backend.pitboss.tools import _safe_identifier
from backend.pitboss.workflow import WorkflowEngine


class TestSqlSafetyError:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1",
            "select id, name from public.patterns",
            "WITH x AS (SELECT 1 AS n) SELECT * FROM x",
            "SELECT count(*) AS c FROM threat.threats;",
            # Whole-word matching: an identifier such as created_at must not
            # trip the CREATE rule.
            "SELECT created_at, updated_at FROM threat.threats",
            # A string literal containing a keyword must not trip the rule.
            "SELECT * FROM public.patterns WHERE name = 'DROP TABLE'",
            # A commented-out statement is never executed, so it is allowed.
            "SELECT 1 -- ; DROP TABLE threat.threats",
        ],
    )
    def test_allows_read_only_statements(self, sql: str) -> None:
        assert sql_safety_error(sql) is None

    @pytest.mark.parametrize(
        "sql",
        [
            "",
            "   ",
            "DROP TABLE threat.threats",
            "DELETE FROM threat.threats",
            "INSERT INTO public.patterns (name) VALUES ('x')",
            "UPDATE threat.threats SET name = 'x'",
            "TRUNCATE threat.threats",
            "ALTER TABLE threat.threats ADD COLUMN x int",
            "GRANT ALL ON threat.threats TO PUBLIC",
            "CREATE TABLE x (id int)",
            # A data-modifying CTE still starts with WITH.
            "WITH d AS (DELETE FROM threat.threats RETURNING *) SELECT * FROM d",
            # Two statements in one string.
            "SELECT 1; DROP TABLE threat.threats",
            # The previous implementation skipped its keyword check entirely
            # whenever the SQL contained "--", which the client controls.
            "SELECT 1; DROP TABLE threat.threats; --",
            "DROP TABLE threat.threats --",
        ],
    )
    def test_rejects_writes_and_multi_statement(self, sql: str) -> None:
        assert sql_safety_error(sql) is not None


class TestSafeIdentifier:
    @pytest.mark.parametrize("name", ["LIST_ORGS", "THRIM", "my_view", "_x", "v1"])
    def test_accepts_plain_identifiers(self, name: str) -> None:
        assert _safe_identifier(name) == name

    @pytest.mark.parametrize(
        "name",
        [
            "",
            None,
            # The identifier-injection payload from the audit.
            'x" CASCADE; DROP TABLE threat.threats; --',
            'x"',
            "a b",
            "a;b",
            "1abc",
            "a-b",
            "a.b",
        ],
    )
    def test_rejects_injection_attempts(self, name) -> None:
        assert _safe_identifier(name) is None


class TestLegalResumeTargets:
    def setup_method(self) -> None:
        self.engine = WorkflowEngine()

    def test_rule_hitl_resume_is_allowed(self) -> None:
        # The legitimate HITL flow is model.verifySQL -> tool.executeSQL, so the
        # client naming tool.executeSQL has to stay allowed. The protection
        # against arbitrary SQL is the sink check, not this one.
        assert self.engine.is_legal_resume_target("RULE", "tool.executeSQL")
        assert self.engine.is_legal_resume_target("RULE", "sendMessageToChat")

    def test_unknown_agent_is_rejected(self) -> None:
        assert not self.engine.is_legal_resume_target("RULE", "tool.whatever")
        # A mid-workflow agent is not a resume point.
        assert not self.engine.is_legal_resume_target("RULE", "model.ruleToSQL")
        assert not self.engine.is_legal_resume_target("RULE", "")
        assert not self.engine.is_legal_resume_target("RULE", None)

    def test_generate_hitl_resume_is_allowed(self) -> None:
        # These were unreachable before, because the lookup keyed on the verb
        # "CARD" while the workflow table registers this flow as "GENERATE".
        assert self.engine.is_legal_resume_target(
            "GENERATE", "model.verifyUpsertRiskModel"
        )
        assert self.engine.is_legal_resume_target("GENERATE", "tool.executeSQL")

    def test_unknown_verb_has_no_resume_targets(self) -> None:
        assert not self.engine.is_legal_resume_target("NOT_A_VERB", "tool.executeSQL")
