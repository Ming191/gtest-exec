"""gcov coverage backend."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from gtest_executor.coverage.base import (
    CoverageBackend,
    CoverageError,
    build_raw_coverage,
    detect_function_scope,
    register_backend,
)
from gtest_executor.models import BranchCoverage, CompiledBinary, ExecutionOutput, GeneratedFiles, LineCoverage, RawCoverage, ValidatedInput

_COVERAGE_FLAGS = ["-fprofile-arcs", "-ftest-coverage", "-fprofile-abs-path"]
_LINK_FLAGS = ["-fprofile-arcs", "-lgcov"]
_LINE_RE = re.compile(r"^\s*(?P<count>[0-9]+|-|#+)\s*:\s*(?P<lineno>[0-9]+)\s*:(?P<source>.*)", re.MULTILINE)
_BRANCH_RE = re.compile(r"^branch\s+(?P<idx>[0-9]+)\s+(?:taken\s+(?P<taken>[0-9]+)|not\s+taken)", re.MULTILINE)


@register_backend("gcov")
class GcovCoverageBackend(CoverageBackend):
    @property
    def name(self) -> str:
        return "gcov"

    def compile_flags(self) -> list[str]:
        return _COVERAGE_FLAGS

    def link_flags(self) -> list[str]:
        return _LINK_FLAGS

    def compile_artifact_sentinel(self, gf: GeneratedFiles, harness_obj: Path) -> Path:
        gcno_path = gf.tmp_dir / f"{gf.source_copy.stem}.gcno"
        return gcno_path if gcno_path.exists() else gf.harness_path.with_suffix(".gcno")

    def coverage_data_path(self, gf: GeneratedFiles, cb: CompiledBinary) -> Path | None:
        gcda_path = cb.gcno_path.with_suffix(".gcda")
        return gcda_path if gcda_path.exists() else None

    def run(self, vi: ValidatedInput, gf: GeneratedFiles, cb: CompiledBinary, eo: ExecutionOutput, baseline: RawCoverage | None = None) -> RawCoverage:
        gcov_target = cb.gcno_path.with_suffix(".cpp") if cb.gcno_path.with_suffix(".cpp").exists() else gf.source_copy
        gcov_text = _run_gcov(vi.toolchain.gcov, gcov_target, gf.tmp_dir)
        if not gcov_text.strip():
            raise CoverageError("gcov produced no output — .gcda may be missing or malformed")
        source_section = _extract_source_section(gcov_text, gf.source_copy.name)
        lines, branches = _parse_gcov(source_section or gcov_text)
        if not lines:
            raise CoverageError("gcov output contained no parseable line coverage data")
        if baseline is not None:
            lines, branches = _merge_execution_into_baseline(baseline.lines, baseline.branches, lines, branches)
        scope = baseline.function_scope if baseline is not None else detect_function_scope(vi, gf.source_copy)
        if scope is None:
            scope = detect_function_scope(vi, gf.source_copy)
        return build_raw_coverage(gf, lines, branches, scope)

    def parse_baseline(self, vi: ValidatedInput, gf: GeneratedFiles, cb: CompiledBinary) -> RawCoverage | None:
        for gcda in gf.tmp_dir.glob("*.gcda"):
            try:
                gcda.unlink()
            except OSError:
                pass
        gcov_target = cb.gcno_path.with_suffix(".cpp")
        if not gcov_target.exists():
            gcov_target = gf.harness_path
        try:
            gcov_text = _run_gcov(vi.toolchain.gcov, gcov_target, gf.tmp_dir)
        except CoverageError:
            return None
        source_section = _extract_source_section(gcov_text, gf.source_copy.name)
        lines, branches = _parse_gcov(source_section or gcov_text)
        if not lines:
            return None
        return build_raw_coverage(gf, lines, branches, detect_function_scope(vi, gf.source_copy))


def _run_gcov(gcov_cmd: str, source_copy: Path, tmp_dir: Path) -> str:
    try:
        proc = subprocess.run([gcov_cmd, "-b", "--branch-counts", "-t", str(source_copy)], capture_output=True, text=True, cwd=str(tmp_dir), timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise CoverageError("gcov timed out after 30 s") from exc
    except OSError as exc:
        raise CoverageError(f"Failed to run gcov: {exc}") from exc
    if proc.returncode != 0:
        raise CoverageError(f"gcov exited {proc.returncode}: {proc.stderr[:500]}", proc.stderr)
    return proc.stdout


def _extract_source_section(gcov_text: str, source_filename: str) -> str | None:
    lines = gcov_text.splitlines(keepends=True)
    section_starts = [i for i, line in enumerate(lines) if ":    0:Source:" in line]
    target_idx = next((i for i, start in enumerate(section_starts) if source_filename in lines[start]), None)
    if target_idx is None:
        return None
    section_line_start = section_starts[target_idx]
    metadata_start = section_line_start
    for j in range(section_line_start - 1, max(section_line_start - 5, -1), -1):
        if ":    0:Source:" in lines[j] or ":    0:Graph:" in lines[j] or ":    0:Data:" in lines[j] or ":    0:Runs:" in lines[j]:
            metadata_start = j
        else:
            break
    end = len(lines)
    if target_idx + 1 < len(section_starts):
        end = section_starts[target_idx + 1]
        for j in range(end - 1, max(end - 5, -1), -1):
            if ":    0:Graph:" in lines[j] or ":    0:Data:" in lines[j] or ":    0:Runs:" in lines[j]:
                end = j
            else:
                break
    return "".join(lines[metadata_start:end])


def _parse_gcov(text: str) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    lines: list[LineCoverage] = []
    branches: list[BranchCoverage] = []
    current_line_no: int | None = None
    for raw_line in text.splitlines():
        lm = _LINE_RE.match(raw_line)
        if lm:
            count_str = lm.group("count").strip()
            lineno = int(lm.group("lineno"))
            if lineno == 0:
                current_line_no = None
                continue
            is_stmt = count_str != "-"
            count = 0 if count_str == "-" or count_str.lstrip("#") == "" else int(count_str)
            current_line_no = lineno
            lines.append(LineCoverage(line_no=lineno, count=count, is_statement=is_stmt))
            continue
        bm = _BRANCH_RE.match(raw_line)
        if bm and current_line_no is not None:
            taken_str = bm.group("taken")
            branches.append(BranchCoverage(line_no=current_line_no, branch_index=int(bm.group("idx")), taken=int(taken_str) if taken_str is not None else 0))
    return lines, branches


def _merge_execution_into_baseline(baseline_lines: list[LineCoverage], baseline_branches: list[BranchCoverage], exec_lines: list[LineCoverage], exec_branches: list[BranchCoverage]) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    exec_line_map = {line.line_no: line for line in exec_lines}
    merged_lines = [LineCoverage(line_no=line.line_no, count=exec_line_map.get(line.line_no, line).count, is_statement=line.is_statement or exec_line_map.get(line.line_no, line).is_statement) for line in baseline_lines]
    exec_branch_map = {(branch.line_no, branch.branch_index): branch.taken for branch in exec_branches}
    merged_branches = [BranchCoverage(line_no=branch.line_no, branch_index=branch.branch_index, taken=exec_branch_map.get((branch.line_no, branch.branch_index), branch.taken)) for branch in baseline_branches]
    existing = {(branch.line_no, branch.branch_index) for branch in merged_branches}
    merged_branches.extend(BranchCoverage(line_no=line_no, branch_index=idx, taken=taken) for (line_no, idx), taken in exec_branch_map.items() if (line_no, idx) not in existing)
    return merged_lines, merged_branches
