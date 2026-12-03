"""
Shared, mtime-cached loader for the prompt YAML files under prompts/rules/.

ContextBuilder already hot-reloads its component files (SYSTEM/DATA/RULES/CAPO/
CONTENT), but the other prompt files (SEARCH.yaml, CLOSE.yaml, ...) were each
read by a hand-rolled per-module cache - several near-identical copies of the
same mtime dance. This module is the single implementation: parse once, re-parse
whenever the file's mtime changes, and fall back to the caller's default when
the file or section is missing.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Absolute path to prompts/rules/, resolved from this file
# (backend/pitboss/yaml_cache.py -> <project_root>/prompts/rules).
_RULES_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "prompts", "rules")
)

# filename -> (mtime, parsed top-level mapping)
_CACHE: Dict[str, Tuple[Optional[float], Dict[str, Any]]] = {}


def rules_path(filename: str) -> str:
    """Absolute path to a file in prompts/rules/."""
    return os.path.join(_RULES_DIR, filename)


def load_yaml_file(filename: str) -> Dict[str, Any]:
    """Parse a prompts/rules/ YAML file, re-reading it when its mtime changes.

    Returns the top-level mapping, or {} if the file is missing or unparsable.
    On a read/parse error any previously loaded value is kept and the cached
    mtime is left untouched so the next call retries.
    """
    try:
        mtime: Optional[float] = os.path.getmtime(rules_path(filename))
    except OSError as e:
        cached = _CACHE.get(filename)
        if cached is None:
            logger.warning(f"  Could not stat {filename}, using defaults: {e}")
            _CACHE[filename] = (None, {})
        return _CACHE[filename][1]

    cached = _CACHE.get(filename)
    if cached is not None and cached[0] == mtime:
        return cached[1]

    try:
        import yaml

        with open(rules_path(filename), "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        parsed = data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"  Could not load {filename}, using defaults: {e}")
        # Keep any previously loaded value; leave mtime untouched so we retry.
        if cached is None:
            _CACHE[filename] = (None, {})
        return _CACHE[filename][1]

    _CACHE[filename] = (mtime, parsed)
    return parsed


def invalidate(filename: str) -> None:
    """Drop the cached parse for a file (e.g. after rewriting it in place)."""
    _CACHE.pop(filename, None)


def load_yaml_section(
    filename: str, section: str, default: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Return a top-level mapping section from a prompts/rules/ YAML file.

    mtime-cached via load_yaml_file; falls back to ``default`` (or {}) when the
    section is absent or not a mapping.
    """
    value = load_yaml_file(filename).get(section)
    if isinstance(value, dict):
        return value
    return {} if default is None else default
