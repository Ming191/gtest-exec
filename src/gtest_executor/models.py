"""Immutable data-transfer objects that flow between pipeline stages."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

T = TypeVar("T")

Language = Literal["c", "cpp"]
CoverageBackend = Literal["gcov", "llvm"]


# ──────────────────────────────────────────────────────────────────────────────
# Stage result envelope
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StageResult(Generic[T]):
    """Outcome of one pipeline stage — carries value on success, evidence always."""

    ok: bool
    value: T | None
    error: str
    stage: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.ok and self.value is None:
            raise ValueError(f"Stage {self.stage}: ok=True but value is None")
        if not self.ok and not self.error:
            raise ValueError(f"Stage {self.stage}: ok=False but error is empty")

    @classmethod
    def success(cls, stage: str, value: T, evidence: dict[str, Any] | None = None) -> "StageResult[T]":
        return cls(ok=True, value=value, error="", stage=stage, evidence=evidence or {})

    @classmethod
    def failure(cls, stage: str, error: str, evidence: dict[str, Any] | None = None) -> "StageResult[T]":
        return cls(ok=False, value=None, error=error, stage=stage, evidence=evidence or {})


# ──────────────────────────────────────────────────────────────────────────────
# Stage 1 output: validated input
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Toolchain:
    compiler: str   # e.g. "g++" or "gcc"
    gcov: str       # e.g. "gcov"
    coverage_backend: CoverageBackend
    llvm_profdata: str
    llvm_cov: str
    compiler_version: str
    gcov_version: str
    llvm_profdata_version: str = ""
    llvm_cov_version: str = ""


@dataclass(frozen=True)
class ValidatedInput:
    source_path: Path
    function_signature: str     # e.g. "Hjson::_fromUtf8(...)"
    namespace: str              # e.g. "Hjson", empty string if none
    test_body: str
    test_name: str
    language: Language
    toolchain: Toolchain
    include_dirs: list[Path]
    extra_flags: list[str]
    project_sources: list[Path]  # additional .cpp files linked without coverage
    timeout_sec: float


# ──────────────────────────────────────────────────────────────────────────────
# Stage 2 output: generated test harness
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GeneratedFiles:
    tmp_dir: Path
    source_copy: Path       # copy/symlink of original source in tmp dir
    harness_path: Path
    extracted_includes: list[str]
    namespace: str


# ──────────────────────────────────────────────────────────────────────────────
# Stage 3 output: compiled binary
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CompiledBinary:
    binary_path: Path
    source_obj: Path
    harness_obj: Path
    gcno_path: Path         # gcov notes file (from source compilation)
    stderr_output: str      # warnings, if any (compilation succeeded)


# ──────────────────────────────────────────────────────────────────────────────
# Stage 4 output: execution result
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ExecutionOutput:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    elapsed_ms: float
    gcda_path: Path | None  # populated if gcda was found after execution
    profraw_path: Path | None = None  # populated for LLVM coverage backend


# ──────────────────────────────────────────────────────────────────────────────
# Stage 5 output: raw coverage data from gcov
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class LineCoverage:
    line_no: int
    count: int              # 0 = not executed, >=1 = executed N times
    is_statement: bool      # False for blank/comment lines


@dataclass(frozen=True)
class BranchCoverage:
    line_no: int
    branch_index: int
    taken: int              # execution count; 0 = not taken


@dataclass(frozen=True)
class FunctionScope:
    start_line: int
    end_line: int


@dataclass(frozen=True)
class RawCoverage:
    source_path: Path
    lines: list[LineCoverage]
    branches: list[BranchCoverage]
    function_scope: FunctionScope | None    # None if detection failed (full-file coverage used)
    total_lines_in_file: int
    source_lines: tuple[str, ...] = ()  # 1-based indexed source text for statement labels


# ──────────────────────────────────────────────────────────────────────────────
# Stage 6 output: ExecuteResult-compatible dict
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CoverageSummary:
    visited: int
    total: int

    @property
    def progress(self) -> float:
        return self.visited / self.total if self.total > 0 else 0.0


@dataclass(frozen=True)
class UnvisitedStatement:
    line_in_function: int
    statement_text: str


@dataclass(frozen=True)
class UnvisitedBranch:
    line_in_function: int
    branch_index: int
    true_visited: bool = False
    false_visited: bool = False
    condition: str = ""


@dataclass(frozen=True)
class GTestExecuteResult:
    """Drop-in replacement payload for covxplore.api_client.ExecuteResult."""

    test_name: str
    status: str                         # PASSED | COMPILE_ERROR | RUNTIME_ERROR | FAILED
    execute_log: str
    statement_coverage: CoverageSummary
    branch_coverage: CoverageSummary
    unvisited_statements: list[UnvisitedStatement]
    unvisited_branches: list[UnvisitedBranch]
    elapsed_ms: float

    @property
    def raw(self) -> dict[str, Any]:
        """Return a dict that matches AkaUT's ExecuteResult.raw shape exactly."""
        return {
            "testName": self.test_name,
            "status": self.status,
            "executeLog": self.execute_log,
            "statementCoverage": {
                "visited": self.statement_coverage.visited,
                "total": self.statement_coverage.total,
                "progress": self.statement_coverage.progress,
            },
            "branchCoverage": {
                "visited": self.branch_coverage.visited,
                "total": self.branch_coverage.total,
                "progress": self.branch_coverage.progress,
            },
            # MC/DC not available from gcov alone — return empty sentinel
            "mcdcCoverage": {"visited": 0, "total": 0, "progress": 0.0},
            "unvisitedMcdcConditions": [],
            "conditionTrace": [],
            "traceSummary": None,
            "unvisitedStatements": [
                {
                    # Use line number as synthetic node id so covxplore can
                    # intersect unvisited sets across tests (gcov has no CFG ids).
                    "nodeId": s.line_in_function,
                    "statement": s.statement_text,
                    "lineInFunction": s.line_in_function,
                    "startOffsetInFunction": None,
                    "endOffsetInFunction": None,
                }
                for s in self.unvisited_statements
            ],
            "unvisitedBranches": [
                {
                    "nodeId": b.line_in_function,
                    "condition": b.condition or f"branch[{b.branch_index}]",
                    "trueVisited": b.true_visited,
                    "falseVisited": b.false_visited,
                    "lineInFunction": b.line_in_function,
                    "startOffsetInFunction": None,
                    "endOffsetInFunction": None,
                }
                for b in self.unvisited_branches
            ],
        }


# ──────────────────────────────────────────────────────────────────────────────
# Input specification (entry point for the pipeline)
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ExecutionRequest:
    """Public input to GTestExecutor.execute()."""

    absolute_path: str          # AkaUT-format: "file.cpp\\Namespace::func(...)"
    test_body: str
    test_name: str | None = None
    include_dirs: list[str] = field(default_factory=list)
    extra_compile_flags: list[str] = field(default_factory=list)
    # Additional project source files compiled WITHOUT coverage and linked in.
    # Use for multi-file projects where the target source depends on other .cpp files.
    # Example: ["hjson_value.cpp", "hjson_decode.cpp"] for testing hjson_parsenumber.cpp
    project_sources: list[str] = field(default_factory=list)
    timeout_sec: float = 30.0
    compiler: str = "clang++"
    gcov_tool: str = "gcov"
    coverage_backend: CoverageBackend = "llvm"
    llvm_profdata: str = "llvm-profdata"
    llvm_cov: str = "llvm-cov"

    def source_file(self) -> str:
        """Extract the file path portion from absolute_path."""
        file_part, _ = _split_akaut_path(self.absolute_path)
        return file_part

    def function_signature(self) -> str:
        """Extract the function signature portion from absolute_path."""
        _, sig = _split_akaut_path(self.absolute_path)
        return sig

    def resolved_test_name(self) -> str:
        if self.test_name:
            return self.test_name
        sig = self.function_signature()
        # Make a safe identifier from the signature
        safe = re.sub(r"[^a-zA-Z0-9]", "_", sig)
        return f"tc_{safe[:40]}"


_SOURCE_EXTENSIONS = (".cpp", ".cxx", ".cc", ".c", ".C")


def _synthetic_branch_node_id(line_in_function: int, branch_index: int) -> int:
    """Stable id for a gcov branch arc within a function."""
    return line_in_function * 1000 + branch_index


def _split_akaut_path(absolute_path: str) -> tuple[str, str]:
    """
    Split an AkaUT function path into (source_file, function_signature).

    Supports:
      - file.cpp\\Namespace::func(args)   (documented backslash form)
      - file.cpp/Hjson/_toUtf8(args)      (forward-slash form used in covxplore JSON)
    """
    backslash = absolute_path.find("\\")
    if backslash != -1:
        return absolute_path[:backslash], absolute_path[backslash + 1:]

    lower = absolute_path.lower()
    for ext in _SOURCE_EXTENSIONS:
        marker = ext + "/"
        idx = lower.find(marker)
        if idx != -1:
            split_at = idx + len(ext)
            return absolute_path[:split_at], absolute_path[split_at + 1:]

    return absolute_path, ""
