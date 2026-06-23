"""Structured error hierarchy for the gtest-executor pipeline."""
from __future__ import annotations


class GTestExecutorError(Exception):
    """Base for all gtest-executor errors."""


class InputError(GTestExecutorError):
    """Invalid or missing inputs detected before any compilation."""


class ToolchainError(GTestExecutorError):
    """Required tool (g++, gcov) missing or not executable."""

    def __init__(self, tool: str, detail: str = "") -> None:
        self.tool = tool
        super().__init__(f"Required tool '{tool}' not available{': ' + detail if detail else '.'}")


class GenerationError(GTestExecutorError):
    """Test harness file generation failed."""


class CompileError(GTestExecutorError):
    """Compilation of source or harness failed."""

    def __init__(self, message: str, stderr: str = "", returncode: int = 1) -> None:
        super().__init__(message)
        self.stderr = stderr
        self.returncode = returncode


class ExecutionError(GTestExecutorError):
    """Binary ran but terminated abnormally (signal, timeout)."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = -1,
        timed_out: bool = False,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.stdout = stdout
        self.stderr = stderr


class CoverageError(GTestExecutorError):
    """gcov data missing, unparseable, or internally inconsistent."""
