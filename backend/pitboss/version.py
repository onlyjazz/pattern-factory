"""
System version for Pattern Factory (PAT-168).

The version is ``major.minor`` where minor is always two digits (00-99); the
successor of ``4.99`` is ``5.00``. The current value lives in
prompts/rules/VERSION.yaml and is read through the shared mtime-cached loader,
so an edit takes effect without a restart.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Any, Dict, Optional, Tuple

from .yaml_cache import invalidate, load_yaml_section, rules_path

logger = logging.getLogger(__name__)

VERSION_FILE = "VERSION.yaml"

# "major.minor" with a one- or two-digit minor (stored zero-padded).
_VERSION_RE = re.compile(r"^\s*(\d+)\.(\d{1,2})\s*$")

# Release dates are written into VERSION.yaml, so they are validated rather than
# interpolated as free text.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Control characters other than newline and tab. git log output is
# author-controlled text that ends up rendered in the chat client.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_MAX_NOTES_CHARS = 4000
_MAX_NOTES_LINES = 50


def sanitize_text(
    text: str,
    max_chars: int = _MAX_NOTES_CHARS,
    max_lines: int = _MAX_NOTES_LINES,
) -> str:
    """Strip control characters and bound the length of untrusted text.

    Release notes come from git history, which is author-controlled, and are
    rendered in the chat UI. Control characters are removed, trailing whitespace
    is trimmed, and the result is capped so a long history cannot flood the
    transcript.
    """
    cleaned = _CONTROL_CHAR_RE.sub("", text or "")
    lines = [line.rstrip() for line in cleaned.splitlines()][:max_lines]
    joined = "\n".join(lines).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "\n..."
    return joined

# Repo root: backend/pitboss/version.py -> backend/pitboss -> backend -> <root>.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DEFAULT_PRODUCT = "Pattern Factory"
_DEFAULT_VERSION = "0.00"


def parse_version(value: str) -> Tuple[int, int]:
    """Parse ``major.minor`` into (major, minor). Raises ValueError if malformed."""
    match = _VERSION_RE.match(value or "")
    if not match:
        raise ValueError(f"Invalid version {value!r}; expected MAJOR.MINOR (minor 00-99)")
    return int(match.group(1)), int(match.group(2))


def format_version(major: int, minor: int) -> str:
    """Format as ``major.minor`` with a two-digit minor."""
    return f"{major}.{minor:02d}"


def next_version(value: str) -> str:
    """Next version: minor+1, rolling 99 over to the next major (``4.99`` -> ``5.00``)."""
    major, minor = parse_version(value)
    if minor >= 99:
        return format_version(major + 1, 0)
    return format_version(major, minor + 1)


def current_version() -> Dict[str, Any]:
    """The VERSION section of prompts/rules/VERSION.yaml (mtime-cached)."""
    return load_yaml_section(VERSION_FILE, "VERSION")


def version_string() -> str:
    """Human-readable version line, e.g. ``Pattern Factory 0.80``."""
    config = current_version()
    product = str(config.get("product") or _DEFAULT_PRODUCT).strip()
    version = str(config.get("system_version") or _DEFAULT_VERSION).strip()
    return f"{product} {version}"


def release_header() -> str:
    """``Pattern Factory 0.80 (released 2026-12-03)`` - version plus release date."""
    config = current_version()
    product = str(config.get("product") or _DEFAULT_PRODUCT).strip()
    version = str(config.get("system_version") or _DEFAULT_VERSION).strip()
    date = config.get("date")
    return f"{product} {version} (released {date})" if date else f"{product} {version}"


def release_notes(limit: int = 20) -> str:
    """Version header + read-only ``git log`` (newest first) from the repo root.

    Returns a friendly message instead of raising when git is unavailable, so
    the chat agent never errors.
    """
    header = release_header()

    # Coerce and clamp before use: `limit` is concatenated into an argv element
    # below, so a non-integer must never reach the command line.
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        logger.warning(f"[version] ignoring non-integer limit {limit!r}")
        limit = 20
    limit = max(1, min(limit, 200))

    try:
        result = subprocess.run(
            [
                "git", "log", "--no-merges", "--date=short",
                "--pretty=format:%h %ad %s", f"-n{limit}",
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"[version] git log unavailable: {e}")
        return f"{header}\n\nRelease notes are unavailable (git is not accessible from the server)."
    if result.returncode != 0:
        logger.warning(f"[version] git log failed: {(result.stderr or '').strip()[:200]}")
        return f"{header}\n\nRelease notes are unavailable (git log failed)."
    notes = sanitize_text(result.stdout or "")
    return f"{header}\n\n{notes}" if notes else f"{header}\n\nNo release notes found."


def set_version(new_version: str, today: Optional[str] = None) -> str:
    """Rewrite ``system_version`` (and optionally ``date``) in VERSION.yaml.

    Line-targeted so the file's comments and layout survive. Returns the new
    version and invalidates the cache entry so the next read sees it.
    """
    parse_version(new_version)  # validate before touching the file
    if today is not None and not _DATE_RE.match(today):
        # `today` is written straight into the YAML, so it is validated rather
        # than trusted.
        raise ValueError(f"Invalid date {today!r}; expected YYYY-MM-DD")
    path = rules_path(VERSION_FILE)
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    # Function replacements, so the substituted values are never interpreted as
    # regex backreferences.
    updated, replaced = re.subn(
        r"(?m)^(\s*system_version:\s*).*$",
        lambda m: f'{m.group(1)}"{new_version}"',
        text,
    )
    if replaced != 1:
        raise RuntimeError(f"VERSION.yaml is missing a system_version line: {path}")
    if today:
        updated = re.sub(
            r"(?m)^(\s*date:\s*).*$",
            lambda m: f"{m.group(1)}{today}",
            updated,
        )

    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)
    invalidate(VERSION_FILE)
    return new_version
