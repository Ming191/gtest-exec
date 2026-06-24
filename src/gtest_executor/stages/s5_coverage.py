"""Stage 5 — Run selected coverage backend and parse target source coverage."""
from __future__ import annotations

from gtest_executor.coverage import CoverageError, get_backend
from gtest_executor.coverage.base import verify_coverage_consistency
from gtest_executor.models import CompiledBinary, ExecutionOutput, GeneratedFiles, RawCoverage, StageResult, ValidatedInput

STAGE = "s5_coverage"


class S5_ParseCoverage:
    """Invoke configured coverage backend and return RawCoverage."""

    def run(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
        eo: ExecutionOutput,
        baseline: RawCoverage | None = None,
    ) -> StageResult[RawCoverage]:
        errors = self._check_preconditions(vi, gf, cb, eo)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors))

        backend = get_backend(vi)
        try:
            coverage = backend.run(vi, gf, cb, eo, baseline)
        except CoverageError as exc:
            return StageResult.failure(STAGE, str(exc), evidence={f"{backend.name}_stderr": exc.stderr})

        post_errors = verify_coverage_consistency(coverage.lines, coverage.branches)
        if post_errors:
            return StageResult.failure(STAGE, "; ".join(post_errors))

        stmt_total = sum(1 for line in coverage.lines if line.is_statement)
        stmt_visited = sum(1 for line in coverage.lines if line.is_statement and line.count > 0)
        scope = coverage.function_scope
        return StageResult.success(
            STAGE,
            coverage,
            evidence={
                "backend": backend.name,
                "total_lines": len(coverage.lines),
                "total_branches": len(coverage.branches),
                "stmt_visited": stmt_visited,
                "stmt_total": stmt_total,
                "function_scope": f"{scope.start_line}–{scope.end_line}" if scope else "full-file",
            },
        )

    def _check_preconditions(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
        eo: ExecutionOutput,
    ) -> list[str]:
        errors: list[str] = []
        if vi.toolchain.coverage_backend == "gcov":
            if eo.gcda_path is None or not eo.gcda_path.exists():
                errors.append(
                    "No .gcda file found — binary did not produce coverage data. "
                    "Statement and branch coverage will be reported as zero."
                )
        elif eo.profraw_path is None or not eo.profraw_path.exists():
            errors.append(
                "No LLVM .profraw file found — binary did not produce coverage data. "
                "Statement and branch coverage will be reported as zero."
            )
        if not cb.gcno_path.exists():
            errors.append(f"Coverage compile artifact missing: {cb.gcno_path}")
        if not gf.source_copy.exists():
            errors.append(f"Source copy missing: {gf.source_copy}")
        return errors

    def parse_baseline(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
    ) -> RawCoverage | None:
        return get_backend(vi).parse_baseline(vi, gf, cb)
