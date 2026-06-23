"""Stage 4 — Execute the compiled binary and collect gcov data files."""
from __future__ import annotations

import signal
import subprocess
import time
import os
from pathlib import Path

from gtest_executor.models import CompiledBinary, ExecutionOutput, GeneratedFiles, StageResult, ValidatedInput

STAGE = "s4_execute"

# Exit code emitted by our harness on uncaught exception (see templates)
_HARNESS_EXCEPTION_EXIT = 2

# Signals that indicate a hard crash (not a logic failure)
_CRASH_SIGNALS = {
    signal.SIGSEGV,
    signal.SIGABRT,
    signal.SIGFPE,
    signal.SIGBUS,
    signal.SIGILL,
}


class S4_Execute:
    """
    Run the compiled binary and capture output + gcov data.

    Preconditions:
      - binary_path exists and is executable
      - gcno_path exists (proof that coverage instrumentation compiled in)

    Steps:
      1. Run binary within timeout
      2. Capture stdout, stderr, exit code
      3. Determine if execution was a logic failure vs a hard crash vs success
      4. Verify gcda file appeared (coverage was actually recorded)

    Postconditions:
      - ExecutionOutput has exit_code, timed_out, stdout, stderr, elapsed_ms
      - If not timed_out and not a crash signal: gcda_path is verified to exist
    """

    def run(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
    ) -> StageResult[ExecutionOutput]:
        errors = self._check_preconditions(cb)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors))

        output = self._execute(vi, gf, cb)

        post_errors = self._check_postconditions(output, cb)
        if post_errors:
            # Not a fatal pipeline failure — return the output but note coverage problems
            return StageResult.success(
                STAGE,
                output,
                evidence={
                    "exit_code": output.exit_code,
                    "timed_out": output.timed_out,
                    "elapsed_ms": output.elapsed_ms,
                    "gcda_found": output.gcda_path is not None,
                    "postcondition_warnings": post_errors,
                },
            )

        return StageResult.success(
            STAGE,
            output,
            evidence={
                "exit_code": output.exit_code,
                "timed_out": output.timed_out,
                "elapsed_ms": round(output.elapsed_ms, 1),
                "gcda_path": str(output.gcda_path) if output.gcda_path else None,
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(self, cb: CompiledBinary) -> list[str]:
        errors: list[str] = []
        if not cb.binary_path.exists():
            errors.append(f"Binary not found: {cb.binary_path}")
        elif not _is_executable(cb.binary_path):
            errors.append(f"Binary not executable: {cb.binary_path}")
        if not cb.gcno_path.exists():
            errors.append(
                f"Coverage notes file (.gcno) missing: {cb.gcno_path}. "
                "Compilation with coverage flags may have failed silently."
            )
        return errors

    # ── execution ────────────────────────────────────────────────────────────

    def _execute(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
    ) -> ExecutionOutput:
        t0 = time.monotonic()
        timed_out = False

        profraw_path = gf.tmp_dir / "test.profraw"
        env = os.environ.copy()
        if vi.toolchain.coverage_backend == "llvm":
            env["LLVM_PROFILE_FILE"] = str(profraw_path)

        try:
            proc = subprocess.run(
                [str(cb.binary_path)],
                capture_output=True,
                text=True,
                cwd=str(gf.tmp_dir),
                env=env,
                timeout=vi.timeout_sec,
            )
            exit_code = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = -1
            stdout = (exc.stdout or b"").decode("utf-8", errors="replace")
            stderr = (exc.stderr or b"").decode("utf-8", errors="replace")

        elapsed_ms = (time.monotonic() - t0) * 1000

        # Locate .gcda file (written by the gcov runtime after execution)
        gcda_path = cb.gcno_path.with_suffix(".gcda")
        if not gcda_path.exists():
            gcda_path = None  # type: ignore[assignment]

        return ExecutionOutput(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=timed_out,
            elapsed_ms=elapsed_ms,
            gcda_path=gcda_path if isinstance(gcda_path, Path) and gcda_path.exists() else None,
            profraw_path=profraw_path if profraw_path.exists() else None,
        )

    # ── postconditions ───────────────────────────────────────────────────────

    def _check_postconditions(
        self,
        output: ExecutionOutput,
        cb: CompiledBinary,
    ) -> list[str]:
        warnings: list[str] = []
        if output.timed_out:
            warnings.append(
                f"Binary timed out — coverage data may be incomplete or absent"
            )
        elif _is_crash_exit(output.exit_code):
            warnings.append(
                f"Binary terminated by signal {-output.exit_code} "
                f"({_signal_name(-output.exit_code)}) — coverage data may be partial"
            )
        if output.gcda_path is None and output.profraw_path is None:
            expected_gcda = cb.gcno_path.with_suffix(".gcda")
            warnings.append(
                f"Expected coverage data file not found after execution: {expected_gcda} or test.profraw. "
                "Coverage measurement will be unavailable."
            )
        return warnings


# ── helpers ───────────────────────────────────────────────────────────────────

def _is_executable(path: Path) -> bool:
    import stat
    mode = path.stat().st_mode
    return bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def _is_crash_exit(exit_code: int) -> bool:
    """True if exit code corresponds to a fatal signal (negative on Unix)."""
    if exit_code >= 0:
        return False
    sig = -exit_code
    try:
        return signal.Signals(sig) in _CRASH_SIGNALS
    except ValueError:
        return False


def _signal_name(sig_num: int) -> str:
    try:
        return signal.Signals(sig_num).name
    except ValueError:
        return str(sig_num)
