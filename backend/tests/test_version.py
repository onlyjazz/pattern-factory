"""Unit tests for the system version (PAT-168)."""

import asyncio

import pytest

from backend.pitboss import agents
from backend.pitboss import version as version_mod
from backend.pitboss.version import (
    format_version,
    next_version,
    parse_version,
    version_string,
)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0.80", "0.81"),
        ("0.98", "0.99"),
        ("0.99", "1.00"),
        ("4.99", "5.00"),
        ("1.00", "1.01"),
    ],
)
def test_next_version(value, expected):
    assert next_version(value) == expected


def test_minor_is_two_digits():
    assert next_version("1.9") == "1.10"
    assert format_version(2, 0) == "2.00"


@pytest.mark.parametrize("bad", ["", "1", "1.100", "abc", "1.x", "1.999"])
def test_parse_version_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_version(bad)


def test_version_string_reads_config(monkeypatch):
    monkeypatch.setattr(
        version_mod,
        "current_version",
        lambda: {"product": "Pattern Factory", "system_version": "0.80"},
    )
    assert version_string() == "Pattern Factory 0.80"


def test_release_notes_falls_back_when_git_missing(monkeypatch):
    def boom(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(version_mod.subprocess, "run", boom)
    assert "unavailable" in version_mod.release_notes().lower()


def test_answer_version_returns_version(monkeypatch):
    monkeypatch.setattr(agents, "version_string", lambda: "Pattern Factory 0.80")
    monkeypatch.setattr(agents, "release_notes", lambda limit=20: "notes")
    decision, _confidence, reason = asyncio.run(
        agents.tool_answer_version({"raw_text": "what version are you running?"})
    )
    assert decision == "yes"
    assert reason == "I'm running Pattern Factory 0.80."


def test_answer_version_returns_release_notes(monkeypatch):
    monkeypatch.setattr(agents, "release_notes", lambda limit=20: "abc123 subject line")
    decision, _confidence, reason = asyncio.run(
        agents.tool_answer_version({"raw_text": "what are the release notes?"})
    )
    assert decision == "yes"
    assert reason == "abc123 subject line"
