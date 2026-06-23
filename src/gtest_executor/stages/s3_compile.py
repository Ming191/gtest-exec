"""Stage 3 — Compile the unity-build harness (which includes the source) with gcov."""
from __future__ import annotations

import subprocess
from pathlib import Path

from gtest_executor.models import CompiledBinary, GeneratedFiles, StageResult, ValidatedInput

STAGE = "s3_compile"

# Coverage flags applied to the unity-build harness file
_COVERAGE_FLAGS = [
    "-fprofile-arcs",
    "-ftest-coverage",
    "-fprofile-abs-path",   # write .gcda next to .gcno → predictable location
]
_LLVM_COVERAGE_FLAGS = [
    "-fprofile-instr-generate",
    "-fcoverage-mapping",
]
_COMMON_FLAGS = ["-O0", "-g"]


class S3_Compile:
    """
    Single-step unity-build compilation with explicit pre/postcondition checks.

    The harness file already #includes the source under test (unity build), so
    internal types and file-scope functions are available to the test body.
    GCC tracks coverage per original source file even in unity builds, so
    `gcov source.cpp` correctly reports coverage after execution.

    Step — Compile harness (which includes source) with coverage instrumentation:
        g++ -O0 -g -fprofile-arcs -ftest-coverage -fprofile-abs-path
            harness.cpp -o test_binary
            -I<source_dir> -I<include_dirs...> [extra_flags]

    Preconditions:
      - harness_path exists with #include "source_filename"
      - source_copy exists in tmp_dir (so #include resolves)
      - tmp_dir is writable

    Postconditions:
      - binary exists and is executable
      - source.gcno exists in tmp_dir (proof gcov instrumentation compiled in)
    """

    def run(self, vi: ValidatedInput, gf: GeneratedFiles) -> StageResult[CompiledBinary]:
        errors = self._check_preconditions(vi, gf)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors))

        try:
            result = self._execute(vi, gf)
        except _CompileStepError as exc:
            return StageResult.failure(
                STAGE,
                str(exc),
                evidence={"step": exc.step, "stderr": exc.stderr, "returncode": exc.returncode},
            )

        post_errors = self._check_postconditions(result)
        if post_errors:
            return StageResult.failure(STAGE, "; ".join(post_errors))

        return StageResult.success(
            STAGE,
            result,
            evidence={
                "binary": str(result.binary_path),
                "gcno": str(result.gcno_path),
                "warnings": result.stderr_output[:500] if result.stderr_output else "",
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(self, vi: ValidatedInput, gf: GeneratedFiles) -> list[str]:
        errors: list[str] = []
        if not gf.source_copy.is_file():
            errors.append(f"Source copy missing: {gf.source_copy}")
        if not gf.harness_path.is_file():
            errors.append(f"Harness file missing: {gf.harness_path}")
        if not gf.tmp_dir.is_dir():
            errors.append(f"Temp directory missing: {gf.tmp_dir}")

        # Verify the harness actually includes the source file (unity build contract)
        try:
            harness_text = gf.harness_path.read_text(encoding="utf-8")
            expected_include = f'#include "{gf.source_copy.name}"'
            if expected_include not in harness_text:
                errors.append(
                    f"Harness does not contain unity-build include '{expected_include}'. "
                    "Template may be outdated."
                )
        except OSError as exc:
            errors.append(f"Cannot read harness file: {exc}")
        return errors

    # ── execution ────────────────────────────────────────────────────────────

    def _execute(self, vi: ValidatedInput, gf: GeneratedFiles) -> CompiledBinary:
        include_flags = [flag for d in vi.include_dirs for flag in ("-I", str(d))]
        extra = vi.extra_flags

        # Step A: compile project dependency sources WITHOUT coverage
        # Each is compiled to a .o in tmp_dir, then linked in step B.
        dep_objs: list[Path] = []
        for dep_src in vi.project_sources:
            dep_obj = gf.tmp_dir / f"__dep_{dep_src.stem}.o"
            _run_step(
                f"compile_dep_{dep_src.name}",
                [
                    vi.toolchain.compiler,
                    *_COMMON_FLAGS,
                    "-c", str(dep_src),
                    "-o", str(dep_obj),
                    *include_flags,
                    *extra,
                ],
                cwd=gf.tmp_dir,
            )
            _verify_file(dep_obj, f"dep_{dep_src.stem}.o", f"compile_dep_{dep_src.name}")
            dep_objs.append(dep_obj)

        # Step B: compile unity harness (which #includes the source) WITH coverage.
        # gcov generates source.gcno tracking coverage for the included source lines.
        harness_obj = gf.tmp_dir / f"{gf.harness_path.stem}.o"
        _run_step(
            "compile_unity",
            [
                vi.toolchain.compiler,
                *_COMMON_FLAGS,
                *_coverage_flags(vi),
                "-c", str(gf.harness_path),
                "-o", str(harness_obj),
                *include_flags,
                *extra,
            ],
            cwd=gf.tmp_dir,
        )
        _verify_file(harness_obj, "harness.o", "compile_unity")

        if vi.toolchain.coverage_backend == "gcov":
            # gcno file for the source (tracked by original filename in unity build)
            gcno_path = gf.tmp_dir / f"{gf.source_copy.stem}.gcno"
            if not gcno_path.exists():
                # Fallback: might be named after the harness file
                gcno_path = gf.harness_path.with_suffix(".gcno")
        else:
            # LLVM coverage has no .gcno; use harness object as artifact sentinel.
            gcno_path = harness_obj

        # Step C: link harness.o + dep objects → binary
        binary_path = gf.tmp_dir / "test_binary"
        warnings_stderr = _run_step(
            "link",
            [
                vi.toolchain.compiler,
                str(harness_obj),
                *[str(o) for o in dep_objs],
                *_link_coverage_flags(vi),
                "-o", str(binary_path),
                *extra,
            ],
            cwd=gf.tmp_dir,
        )
        _verify_file(binary_path, "test_binary", "link")

        dummy_obj = gf.tmp_dir / "combined.o"
        return CompiledBinary(
            binary_path=binary_path,
            source_obj=dummy_obj,
            harness_obj=harness_obj,
            gcno_path=gcno_path,
            stderr_output=warnings_stderr,
        )

    # ── postconditions ───────────────────────────────────────────────────────

    def _check_postconditions(self, cb: CompiledBinary) -> list[str]:
        errors: list[str] = []
        if not cb.binary_path.exists():
            errors.append(f"Binary not found: {cb.binary_path}")
        elif not _is_executable(cb.binary_path):
            errors.append(f"Binary exists but is not executable: {cb.binary_path}")
        if not cb.gcno_path.exists():
            errors.append(
                f"Coverage compile artifact not found: {cb.gcno_path}. "
                "Coverage instrumentation may not have been applied."
            )
        return errors


# ── helpers ───────────────────────────────────────────────────────────────────

class _CompileStepError(Exception):
    def __init__(self, step: str, message: str, stderr: str, returncode: int) -> None:
        super().__init__(message)
        self.step = step
        self.stderr = stderr
        self.returncode = returncode


def _run_step(step: str, cmd: list[str], cwd: Path) -> str:
    """
    Run a compilation step.  Returns stderr (may contain warnings).
    Raises _CompileStepError on non-zero exit.
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(cwd),
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise _CompileStepError(
            step, f"Compilation step '{step}' timed out after 120 s", "", -1
        ) from exc
    except OSError as exc:
        raise _CompileStepError(step, f"OS error running '{step}': {exc}", "", -1) from exc

    if proc.returncode != 0:
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        raise _CompileStepError(
            step,
            f"Step '{step}' failed (exit {proc.returncode}):\n{combined[:2000]}",
            proc.stderr,
            proc.returncode,
        )
    return proc.stderr  # non-fatal warnings


def _coverage_flags(vi: ValidatedInput) -> list[str]:
    if vi.toolchain.coverage_backend == "llvm":
        return _LLVM_COVERAGE_FLAGS
    return _COVERAGE_FLAGS


def _link_coverage_flags(vi: ValidatedInput) -> list[str]:
    if vi.toolchain.coverage_backend == "llvm":
        return _LLVM_COVERAGE_FLAGS
    return ["-fprofile-arcs", "-lgcov"]


def _verify_file(path: Path, name: str, step: str) -> None:
    if not path.exists():
        raise _CompileStepError(
            step,
            f"Step '{step}' succeeded (exit 0) but expected output '{name}' not found: {path}",
            "",
            0,
        )


def _is_executable(path: Path) -> bool:
    import stat
    mode = path.stat().st_mode
    return bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
