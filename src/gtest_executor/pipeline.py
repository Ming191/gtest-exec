"""
Verified six-stage pipeline for local C/C++ test execution with gcov coverage.

Each stage runs preconditions → execute → postconditions.
The pipeline stops at the first stage that cannot produce a valid output and
returns a COMPILE_ERROR or RUNTIME_ERROR GTestExecuteResult rather than
raising an exception — so the caller (GTestExecutor) always gets a result.

Stage order:
  S1  ValidateInput      — check inputs + toolchain
  S2  GenerateTestFile   — render test harness from template
  S3  Compile            — g++ source.o + harness.o → binary
  S4  Execute            — run binary, collect .gcda
  S5  ParseCoverage      — gcov → RawCoverage
  S6  MapResult          — RawCoverage → GTestExecuteResult
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from gtest_executor.models import (
    CompiledBinary,
    CoverageSummary,
    ExecutionOutput,
    ExecutionRequest,
    GeneratedFiles,
    GTestExecuteResult,
    RawCoverage,
    StageResult,
    ValidatedInput,
)
from gtest_executor.stages import (
    S1_ValidateInput,
    S2_GenerateTestFile,
    S3_Compile,
    S4_Execute,
    S5_ParseCoverage,
    S6_MapResult,
)

logger = logging.getLogger(__name__)


class Pipeline:
    """Orchestrates the six verification stages end-to-end."""

    def __init__(self) -> None:
        self._s1 = S1_ValidateInput()
        self._s2 = S2_GenerateTestFile()
        self._s3 = S3_Compile()
        self._s4 = S4_Execute()
        self._s5 = S5_ParseCoverage()
        self._s6 = S6_MapResult()

    def run(self, req: ExecutionRequest) -> GTestExecuteResult:
        """
        Execute the full pipeline.  Always returns a GTestExecuteResult.
        On stage failure, returns a synthetic COMPILE_ERROR / RUNTIME_ERROR result
        with the failure reason in execute_log.
        """
        tmp_dir: Path | None = None

        try:
            # ── Stage 1: validate ──────────────────────────────────────────
            r1: StageResult[ValidatedInput] = self._s1.run(req)
            _log_stage(r1)
            if not r1.ok:
                return _error_result(
                    req.resolved_test_name(),
                    "COMPILE_ERROR",
                    f"[S1_VALIDATE] {r1.error}",
                )

            vi = r1.value

            # ── Stage 2: generate ──────────────────────────────────────────
            r2: StageResult[GeneratedFiles] = self._s2.run(vi)
            _log_stage(r2)
            if not r2.ok:
                return _error_result(vi.test_name, "COMPILE_ERROR", f"[S2_GENERATE] {r2.error}")

            gf = r2.value
            tmp_dir = gf.tmp_dir

            # ── Stage 3: compile ───────────────────────────────────────────
            r3: StageResult[CompiledBinary] = self._s3.run(vi, gf)
            _log_stage(r3)
            if not r3.ok:
                compile_log = r3.evidence.get("stderr", r3.error)
                return _error_result(
                    vi.test_name,
                    "COMPILE_ERROR",
                    f"[S3_COMPILE] {r3.error}\n\n{compile_log}",
                )

            cb = r3.value

            # Baseline gcov structure (gcno-only) for stable per-function totals
            baseline_rc = self._s5.parse_baseline(vi, gf, cb)

            # ── Stage 4: execute ───────────────────────────────────────────
            r4: StageResult[ExecutionOutput] = self._s4.run(vi, gf, cb)
            _log_stage(r4)
            if not r4.ok:
                return _error_result(vi.test_name, "RUNTIME_ERROR", f"[S4_EXECUTE] {r4.error}")

            eo = r4.value

            # ── Stage 5: parse coverage ────────────────────────────────────
            r5: StageResult[RawCoverage] = self._s5.run(vi, gf, cb, eo, baseline_rc)
            _log_stage(r5)
            if not r5.ok:
                # Coverage parsing failed but execution may have succeeded;
                # return a result with zero coverage rather than an error status.
                status = _execution_status(eo)
                log = f"[S5_COVERAGE] Coverage unavailable: {r5.error}\n{_execution_log(eo)}"
                return _zero_coverage_result(vi.test_name, status, log, eo.elapsed_ms)

            rc = r5.value

            # ── Stage 6: map result ────────────────────────────────────────
            r6: StageResult[GTestExecuteResult] = self._s6.run(vi, gf, cb, eo, rc)
            _log_stage(r6)
            if not r6.ok:
                status = _execution_status(eo)
                log = f"[S6_MAP] Result mapping failed: {r6.error}\n{_execution_log(eo)}"
                return _zero_coverage_result(vi.test_name, status, log, eo.elapsed_ms)

            return r6.value

        finally:
            # Always clean up temp directory after pipeline completes
            if tmp_dir is not None and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
                logger.debug("Cleaned up temp dir: %s", tmp_dir)


# ── helpers ───────────────────────────────────────────────────────────────────

def _log_stage(result: StageResult) -> None:
    if result.ok:
        logger.debug("[%s] OK — %s", result.stage, result.evidence)
    else:
        logger.warning("[%s] FAILED — %s", result.stage, result.error)


def _error_result(test_name: str, status: str, log: str) -> GTestExecuteResult:
    return GTestExecuteResult(
        test_name=test_name,
        status=status,
        execute_log=log,
        statement_coverage=CoverageSummary(visited=0, total=0),
        branch_coverage=CoverageSummary(visited=0, total=0),
        unvisited_statements=[],
        unvisited_branches=[],
        elapsed_ms=0.0,
    )


def _zero_coverage_result(
    test_name: str, status: str, log: str, elapsed_ms: float
) -> GTestExecuteResult:
    return GTestExecuteResult(
        test_name=test_name,
        status=status,
        execute_log=log,
        statement_coverage=CoverageSummary(visited=0, total=0),
        branch_coverage=CoverageSummary(visited=0, total=0),
        unvisited_statements=[],
        unvisited_branches=[],
        elapsed_ms=elapsed_ms,
    )


def _execution_status(eo: ExecutionOutput) -> str:
    if eo.timed_out or eo.exit_code < 0:
        return "RUNTIME_ERROR"
    if eo.exit_code == 0:
        return "PASSED"
    return "FAILED"


def _execution_log(eo: ExecutionOutput) -> str:
    parts: list[str] = []
    if eo.stdout.strip():
        parts.append(f"stdout: {eo.stdout.strip()}")
    if eo.stderr.strip():
        parts.append(f"stderr: {eo.stderr.strip()}")
    return "\n".join(parts)
