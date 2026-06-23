"""Coverage backend implementations."""
from __future__ import annotations

from gtest_executor.coverage.base import CoverageBackend, CoverageError, get_backend

# Import backends to register them
from gtest_executor.coverage import gcov  # noqa: F401
from gtest_executor.coverage import llvm  # noqa: F401

__all__ = ["CoverageBackend", "CoverageError", "get_backend"]
