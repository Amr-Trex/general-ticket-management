"""Pytest configuration adding matcher/ to sys.path."""

from __future__ import annotations

from pathlib import Path
import sys

MATCHER_ROOT = Path(__file__).resolve().parent.parent
if str(MATCHER_ROOT) not in sys.path:
    sys.path.insert(0, str(MATCHER_ROOT))
