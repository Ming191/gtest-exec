"""Shared utilities for gtest-executor."""
from __future__ import annotations

import stat
from pathlib import Path


def is_executable(path: Path) -> bool:
    """Check if a file is executable."""
    mode = path.stat().st_mode
    return bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
