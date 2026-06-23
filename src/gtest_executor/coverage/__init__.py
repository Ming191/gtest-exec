"""Coverage backend implementations."""
from __future__ import annotations

from gtest_executor.coverage.base import CoverageBackend, CoverageError, get_backend

__all__ = ["CoverageBackend", "CoverageError", "get_backend"]
