"""Stage 1 — Validate inputs and toolchain before touching the filesystem."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from gtest_executor.errors import InputError, ToolchainError
from gtest_executor.models import (
    ExecutionRequest,
    Language,
    StageResult,
    Toolchain,
    ValidatedInput,
)

STAGE = "s1_validate"
_C_EXTENSIONS = {".c"}
_CPP_EXTENSIONS = {".cpp", ".cxx", ".cc", ".C"}


class S1_ValidateInput:
    """
    Verify inputs and toolchain before any filesystem work.

    Preconditions checked:
      - absolute_path and test_body are non-empty
      - source file portion of absolute_path resolves to an existing file
      - compiler and coverage-tool binaries are on PATH and executable
      - source file extension is a recognised C or C++ extension

    Postconditions verified:
      - Toolchain versions are non-empty strings (tool really runs)
      - Language is determined unambiguously
    """

    def run(self, req: ExecutionRequest) -> StageResult[ValidatedInput]:
        errors = self._check_preconditions(req)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors), evidence={"checks": errors})

        source_path = Path(req.source_file()).resolve()
        language = self._detect_language(source_path)
        compiler = req.compiler if req.compiler else ("clang" if language == "c" else "clang++")

        try:
            toolchain = self._probe_toolchain(
                compiler,
                req.gcov_tool,
                req.coverage_backend,
                req.llvm_profdata,
                req.llvm_cov,
            )
        except ToolchainError as exc:
            return StageResult.failure(STAGE, str(exc), evidence={"tool": exc.tool})

        post_errors = self._check_postconditions(toolchain, language)
        if post_errors:
            return StageResult.failure(STAGE, "; ".join(post_errors))

        namespace = _extract_namespace(req.function_signature())
        include_dirs = [Path(d).resolve() for d in req.include_dirs]
        # Always add source file's parent as an include dir
        if source_path.parent not in include_dirs:
            include_dirs = [source_path.parent] + include_dirs

        # Validate and resolve project_sources
        project_sources: list[Path] = []
        for ps in req.project_sources:
            psp = Path(ps).resolve()
            if not psp.is_file():
                return StageResult.failure(
                    STAGE,
                    f"project_source not found: {psp}",
                    evidence={"missing_project_source": str(psp)},
                )
            if psp == source_path:
                continue  # skip: already included via unity build in harness
            project_sources.append(psp)

        validated = ValidatedInput(
            source_path=source_path,
            function_signature=req.function_signature(),
            namespace=namespace,
            test_body=req.test_body,
            test_name=req.resolved_test_name(),
            language=language,
            toolchain=toolchain,
            include_dirs=include_dirs,
            extra_flags=list(req.extra_compile_flags),
            project_sources=project_sources,
            timeout_sec=req.timeout_sec,
        )
        return StageResult.success(
            STAGE,
            validated,
            evidence={
                "source_path": str(source_path),
                "language": language,
                "namespace": namespace,
                "compiler_version": toolchain.compiler_version.splitlines()[0],
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(self, req: ExecutionRequest) -> list[str]:
        errors: list[str] = []
        if not req.absolute_path.strip():
            errors.append("absolute_path is empty")
        if not req.test_body.strip():
            errors.append("test_body is empty")
        if req.timeout_sec <= 0:
            errors.append(f"timeout_sec must be positive, got {req.timeout_sec}")

        if req.absolute_path.strip():
            src = req.source_file()
            if not src:
                errors.append("Cannot extract source file path from absolute_path")
            else:
                p = Path(src)
                if not p.exists():
                    errors.append(f"Source file not found: {p}")
                elif not p.is_file():
                    errors.append(f"Source path is not a file: {p}")
                else:
                    ext = p.suffix.lower()
                    if ext not in _C_EXTENSIONS | _CPP_EXTENSIONS:
                        errors.append(
                            f"Unrecognised source extension '{p.suffix}'; "
                            f"expected one of {sorted(_C_EXTENSIONS | _CPP_EXTENSIONS)}"
                        )
        return errors

    # ── toolchain probing ────────────────────────────────────────────────────

    def _probe_toolchain(
        self,
        compiler: str,
        gcov: str,
        coverage_backend: str,
        llvm_profdata: str,
        llvm_cov: str,
    ) -> Toolchain:
        if not shutil.which(compiler):
            raise ToolchainError(compiler, "not found on PATH")
        if coverage_backend not in ("gcov", "llvm"):
            raise ToolchainError(coverage_backend, "coverage_backend must be 'gcov' or 'llvm'")
        if coverage_backend == "gcov" and not shutil.which(gcov):
            raise ToolchainError(gcov, "not found on PATH")
        if coverage_backend == "llvm":
            if not shutil.which(llvm_profdata):
                raise ToolchainError(llvm_profdata, "not found on PATH")
            if not shutil.which(llvm_cov):
                raise ToolchainError(llvm_cov, "not found on PATH")

        compiler_version = self._version_string(compiler, ["--version"])
        gcov_version = self._version_string(gcov, ["--version"]) if coverage_backend == "gcov" else ""
        llvm_profdata_version = (
            self._version_string(llvm_profdata, ["--version"]) if coverage_backend == "llvm" else ""
        )
        llvm_cov_version = self._version_string(llvm_cov, ["--version"]) if coverage_backend == "llvm" else ""
        return Toolchain(
            compiler=compiler,
            gcov=gcov,
            coverage_backend=coverage_backend,  # type: ignore[arg-type]
            llvm_profdata=llvm_profdata,
            llvm_cov=llvm_cov,
            compiler_version=compiler_version,
            gcov_version=gcov_version,
            llvm_profdata_version=llvm_profdata_version,
            llvm_cov_version=llvm_cov_version,
        )

    @staticmethod
    def _version_string(cmd: str, args: list[str]) -> str:
        try:
            result = subprocess.run(
                [cmd, *args],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return (result.stdout or result.stderr).strip()
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ToolchainError(cmd, str(exc)) from exc

    # ── postconditions ───────────────────────────────────────────────────────

    def _check_postconditions(self, toolchain: Toolchain, language: Language) -> list[str]:
        errors: list[str] = []
        if not toolchain.compiler_version:
            errors.append(f"'{toolchain.compiler} --version' produced no output")
        if toolchain.coverage_backend == "gcov" and not toolchain.gcov_version:
            errors.append(f"'{toolchain.gcov} --version' produced no output")
        if toolchain.coverage_backend == "llvm":
            if not toolchain.llvm_profdata_version:
                errors.append(f"'{toolchain.llvm_profdata} --version' produced no output")
            if not toolchain.llvm_cov_version:
                errors.append(f"'{toolchain.llvm_cov} --version' produced no output")
        if language not in ("c", "cpp"):
            errors.append(f"Internal error: unrecognised language '{language}'")
        return errors

    # ── helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _detect_language(path: Path) -> Language:
        return "c" if path.suffix.lower() in _C_EXTENSIONS else "cpp"


def _extract_namespace(function_signature: str) -> str:
    """
    Extract leading namespace from an AkaUT-format function signature.

    Handles two separator conventions:
      - C++ qualified name:  "Hjson::_next(NumberParser*)"  → "Hjson"
      - AkaUT path format:   "Hjson/_next(NumberParser*)"   → "Hjson"
    """
    # Strip template angle brackets before splitting
    base = function_signature.split("(")[0]

    # Try C++ :: separator first
    if "::" in base:
        parts = base.split("::")
        if len(parts) >= 2:
            return "::".join(parts[:-1])

    # Try AkaUT / separator (Namespace/FuncName)
    if "/" in base:
        parts = base.split("/")
        if len(parts) >= 2:
            # Re-join with :: so `using namespace X::Y` is valid C++
            return "::".join(parts[:-1])

    return ""
