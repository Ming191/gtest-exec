"""LLVM source-based coverage backend."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from gtest_executor.coverage.base import CoverageBackend, CoverageError, build_raw_coverage, detect_function_scope, load_source_lines, register_backend
from gtest_executor.models import BranchCoverage, CompiledBinary, ExecutionOutput, GeneratedFiles, LineCoverage, RawCoverage, ValidatedInput

_COVERAGE_FLAGS = ["-fprofile-instr-generate", "-fcoverage-mapping"]


@register_backend("llvm")
class LlvmCoverageBackend(CoverageBackend):
    @property
    def name(self) -> str:
        return "llvm"

    def compile_flags(self) -> list[str]:
        return _COVERAGE_FLAGS

    def link_flags(self) -> list[str]:
        return _COVERAGE_FLAGS

    def compile_artifact_sentinel(self, gf: GeneratedFiles, harness_obj: Path) -> Path:
        return harness_obj

    def execution_env(self, gf: GeneratedFiles) -> dict[str, str]:
        env = os.environ.copy()
        env["LLVM_PROFILE_FILE"] = str(gf.tmp_dir / "test.profraw")
        return env

    def coverage_data_path(self, gf: GeneratedFiles, cb: CompiledBinary) -> Path | None:
        profraw_path = gf.tmp_dir / "test.profraw"
        return profraw_path if profraw_path.exists() else None

    def run(self, vi: ValidatedInput, gf: GeneratedFiles, cb: CompiledBinary, eo: ExecutionOutput, baseline: RawCoverage | None = None) -> RawCoverage:
        lines, branches = _run_llvm_cov(vi, gf, cb, eo)
        scope = baseline.function_scope if baseline is not None else detect_function_scope(vi, gf.source_copy)
        return build_raw_coverage(gf, lines, branches, scope)

    def parse_baseline(self, vi: ValidatedInput, gf: GeneratedFiles, cb: CompiledBinary) -> RawCoverage | None:
        return build_raw_coverage(gf, [], [], detect_function_scope(vi, gf.source_copy))


def _run_llvm_cov(vi: ValidatedInput, gf: GeneratedFiles, cb: CompiledBinary, eo: ExecutionOutput) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    if eo.profraw_path is None or not eo.profraw_path.exists():
        raise CoverageError("LLVM profile raw file missing after execution")
    profdata = gf.tmp_dir / "test.profdata"
    _run_llvm_step([vi.toolchain.llvm_profdata, "merge", "-sparse", str(eo.profraw_path), "-o", str(profdata)], gf.tmp_dir, "llvm-profdata merge failed")
    export_text = _run_llvm_step([vi.toolchain.llvm_cov, "export", str(cb.binary_path), f"-instr-profile={profdata}", "-format=text"], gf.tmp_dir, "llvm-cov export failed")
    return _parse_llvm_cov_export(export_text, gf.source_copy)


def _run_llvm_step(cmd: list[str], cwd: Path, message: str) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd), timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise CoverageError(f"{message}: timed out after 30 s") from exc
    except OSError as exc:
        raise CoverageError(f"{message}: {exc}") from exc
    if proc.returncode != 0:
        raise CoverageError(f"{message}: exit {proc.returncode}: {proc.stderr[:500]}", proc.stderr)
    return proc.stdout


def _parse_llvm_cov_export(text: str, source_copy: Path) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CoverageError(f"llvm-cov export produced invalid JSON: {exc}") from exc
    target = source_copy.resolve()
    files = payload.get("data", [{}])[0].get("files", [])
    file_entry = None
    for entry in files:
        filename = Path(entry.get("filename", ""))
        if filename.name == source_copy.name or filename.resolve() == target:
            file_entry = entry
            break
    if file_entry is None:
        raise CoverageError(f"llvm-cov export did not contain source file: {source_copy.name}")
    source_lines = load_source_lines(source_copy)
    source_line_count = len(source_lines) - 1
    line_counts = _llvm_region_line_counts(payload, target, source_copy.name, source_line_count)
    for segment in file_entry.get("segments", []):
        if len(segment) >= 3:
            line_counts.setdefault(int(segment[0]), int(segment[2]))
    branches: list[BranchCoverage] = []
    branch_idx_by_line: dict[int, int] = {}
    for branch in file_entry.get("branches", []):
        if len(branch) >= 6:
            line_no = int(branch[0])
            idx = branch_idx_by_line.get(line_no, 0)
            branches.append(BranchCoverage(line_no=line_no, branch_index=idx, taken=int(branch[4])))
            branches.append(BranchCoverage(line_no=line_no, branch_index=idx + 1, taken=int(branch[5])))
            branch_idx_by_line[line_no] = idx + 2
    lines = [LineCoverage(line_no=i, count=line_counts.get(i, 0), is_statement=i in line_counts and _looks_like_statement(source_lines[i])) for i in range(1, source_line_count + 1)]
    return lines, branches


def _llvm_region_line_counts(payload: dict, target: Path, source_filename: str, source_line_count: int) -> dict[int, int]:
    counts: dict[int, int] = {}
    for function in payload.get("data", [{}])[0].get("functions", []):
        filenames = [Path(name) for name in function.get("filenames", [])]
        if not any(path.name == source_filename or path.resolve() == target for path in filenames):
            continue
        for region in function.get("regions", []):
            if len(region) < 5:
                continue
            start_line = max(1, int(region[0]))
            end_line = min(source_line_count, int(region[2]))
            if end_line - start_line > 2:
                continue
            count = int(region[4])
            for line_no in range(start_line, end_line + 1):
                counts[line_no] = max(counts.get(line_no, 0), count)
    return counts


def _looks_like_statement(source_line: str) -> bool:
    stripped = source_line.strip()
    if not stripped or stripped in ("{", "}", "};"):
        return False
    return not stripped.startswith(("//", "/*", "*"))
