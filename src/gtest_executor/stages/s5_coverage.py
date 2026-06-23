"""Stage 5 — Run gcov and parse coverage data for the target source file."""
from __future__ import annotations

import re
import subprocess
import json
from pathlib import Path

from gtest_executor.models import (
    BranchCoverage,
    CompiledBinary,
    ExecutionOutput,
    FunctionScope,
    GeneratedFiles,
    LineCoverage,
    RawCoverage,
    StageResult,
    ValidatedInput,
)

STAGE = "s5_coverage"

# gcov textual output patterns
_LINE_RE = re.compile(
    r"^\s*(?P<count>[0-9]+|-|#+)\s*:\s*(?P<lineno>[0-9]+)\s*:(?P<source>.*)",
    re.MULTILINE,
)
_BRANCH_RE = re.compile(
    r"^branch\s+(?P<idx>[0-9]+)\s+(?:taken\s+(?P<taken>[0-9]+)|not\s+taken)",
    re.MULTILINE,
)

# Markers in gcov output separating header metadata from line data
_UNEXECUTED = "#####"
_NOT_STATEMENT = "-"


class S5_ParseCoverage:
    """
    Invoke gcov and parse the textual report for the target source file.

    Preconditions:
      - ExecutionOutput.gcda_path exists (binary has run and written coverage data)
      - CompiledBinary.gcno_path exists
      - gcov binary is on PATH

    Steps:
      1. Run gcov --branch-counts -t <source_copy> in tmp_dir
      2. Verify gcov exited 0 and produced non-empty output
      3. Parse line coverage (count per source line)
      4. Parse branch coverage (taken/not-taken per branch point)
      5. Detect function scope via tree-sitter or heuristic
      6. Verify internal consistency (visited ≤ total)

    Postconditions:
      - RawCoverage.lines is non-empty
      - All LineCoverage.count values are non-negative
      - visited ≤ total for statements and branches
    """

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

        if vi.toolchain.coverage_backend == "llvm":
            try:
                lines, branches = _run_llvm_cov(vi, gf, cb, eo)
            except _GcovError as exc:
                return StageResult.failure(STAGE, str(exc), evidence={"llvm_cov_stderr": exc.stderr})

            scope = baseline.function_scope if baseline is not None else _detect_function_scope(vi, gf.source_copy)
            source_lines = _load_source_lines(gf.source_copy)
            coverage = RawCoverage(
                source_path=gf.source_copy,
                lines=lines,
                branches=branches,
                function_scope=scope,
                total_lines_in_file=max((l.line_no for l in lines), default=0),
                source_lines=source_lines,
            )
            post_errors = _verify_coverage_consistency(lines, branches)
            if post_errors:
                return StageResult.failure(STAGE, "; ".join(post_errors))
            return StageResult.success(
                STAGE,
                coverage,
                evidence={
                    "backend": "llvm",
                    "total_lines": len(lines),
                    "total_branches": len(branches),
                    "stmt_visited": sum(1 for l in lines if l.is_statement and l.count > 0),
                    "stmt_total": sum(1 for l in lines if l.is_statement),
                    "function_scope": f"{scope.start_line}–{scope.end_line}" if scope else "full-file",
                },
            )

        # In unity build, gcov must be run on the HARNESS gcno (not source_copy),
        # then we extract the section for the source file from the multi-file output.
        gcno_stem_file = cb.gcno_path.with_suffix(cb.gcno_path.suffix.replace(".gcno", ".cpp"))
        # Prefer running gcov on whichever .cpp the .gcno corresponds to
        gcov_target = cb.gcno_path.with_suffix(".cpp") if cb.gcno_path.with_suffix(".cpp").exists() else gf.source_copy

        try:
            gcov_text = _run_gcov(vi.toolchain.gcov, gcov_target, gf.tmp_dir)
        except _GcovError as exc:
            return StageResult.failure(STAGE, str(exc), evidence={"gcov_stderr": exc.stderr})

        if not gcov_text.strip():
            return StageResult.failure(
                STAGE,
                "gcov produced no output — .gcda may be missing or malformed",
            )

        # In a unity build, gcov output has multiple Source: sections.
        # Extract only the section that belongs to the target source file.
        source_section = _extract_source_section(gcov_text, gf.source_copy.name)
        gcov_text = source_section or gcov_text

        lines, branches = _parse_gcov(gcov_text)
        if not lines:
            return StageResult.failure(
                STAGE,
                "gcov output contained no parseable line coverage data",
                evidence={"gcov_text_head": gcov_text[:500]},
            )

        if baseline is not None:
            lines, branches = _merge_execution_into_baseline(
                baseline.lines, baseline.branches, lines, branches
            )

        scope = baseline.function_scope if baseline is not None else _detect_function_scope(vi, gf.source_copy)
        if scope is None:
            scope = _detect_function_scope(vi, gf.source_copy)

        source_lines = _load_source_lines(gf.source_copy)

        post_errors = _verify_coverage_consistency(lines, branches)
        if post_errors:
            return StageResult.failure(STAGE, "; ".join(post_errors))

        coverage = RawCoverage(
            source_path=gf.source_copy,
            lines=lines,
            branches=branches,
            function_scope=scope,
            total_lines_in_file=max((l.line_no for l in lines), default=0),
            source_lines=source_lines,
        )

        stmt_total = sum(1 for l in lines if l.is_statement)
        stmt_visited = sum(1 for l in lines if l.is_statement and l.count > 0)
        return StageResult.success(
            STAGE,
            coverage,
            evidence={
                "total_lines": len(lines),
                "total_branches": len(branches),
                "stmt_visited": stmt_visited,
                "stmt_total": stmt_total,
                "function_scope": (
                    f"{scope.start_line}–{scope.end_line}" if scope else "full-file"
                ),
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
        eo: ExecutionOutput,
    ) -> list[str]:
        errors: list[str] = []
        if eo.gcda_path is None or not eo.gcda_path.exists():
            if vi.toolchain.coverage_backend == "gcov":
                errors.append(
                    "No .gcda file found — binary did not produce coverage data. "
                    "Statement and branch coverage will be reported as zero."
                )
            elif eo.profraw_path is None or not eo.profraw_path.exists():
                errors.append(
                    "No LLVM .profraw file found — binary did not produce coverage data. "
                    "Statement and branch coverage will be reported as zero."
                )
        # gcno may be for the harness file (unity build) — find whichever exists
        if not cb.gcno_path.exists():
            errors.append(f".gcno file missing: {cb.gcno_path}")
        if not gf.source_copy.exists():
            errors.append(f"Source copy missing: {gf.source_copy}")
        return errors

    def parse_baseline(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
    ) -> RawCoverage | None:
        """Parse gcov structure from .gcno only (before execution) for stable totals."""
        if vi.toolchain.coverage_backend == "llvm":
            return RawCoverage(
                source_path=gf.source_copy,
                lines=[],
                branches=[],
                function_scope=_detect_function_scope(vi, gf.source_copy),
                total_lines_in_file=0,
                source_lines=_load_source_lines(gf.source_copy),
            )

        for pattern in ("*.gcda",):
            for gcda in gf.tmp_dir.glob(pattern):
                try:
                    gcda.unlink()
                except OSError:
                    pass

        gcov_target = cb.gcno_path.with_suffix(".cpp")
        if not gcov_target.exists():
            gcov_target = gf.harness_path

        try:
            gcov_text = _run_gcov(vi.toolchain.gcov, gcov_target, gf.tmp_dir)
        except _GcovError:
            return None

        source_section = _extract_source_section(gcov_text, gf.source_copy.name)
        gcov_text = source_section or gcov_text
        lines, branches = _parse_gcov(gcov_text)
        if not lines:
            return None

        scope = _detect_function_scope(vi, gf.source_copy)
        source_lines = _load_source_lines(gf.source_copy)
        return RawCoverage(
            source_path=gf.source_copy,
            lines=lines,
            branches=branches,
            function_scope=scope,
            total_lines_in_file=max((l.line_no for l in lines), default=0),
            source_lines=source_lines,
        )


# ── source section extraction for unity-build outputs ────────────────────────

def _extract_source_section(gcov_text: str, source_filename: str) -> str | None:
    """
    In a unity-build gcov output, find and return the lines belonging to
    the target source file.  gcov marks each file with:
        -:    0:Source:<filename>
    Returns None if the source filename is not found (caller falls back to
    parsing the entire output).
    """
    lines = gcov_text.splitlines(keepends=True)
    source_marker = f":    0:Source:"
    # Find which section belongs to our source file
    section_starts: list[int] = []
    for i, line in enumerate(lines):
        if source_marker in line:
            section_starts.append(i)

    # Find the index of the section for our file
    target_idx: int | None = None
    for i, start in enumerate(section_starts):
        if source_filename in lines[start]:
            target_idx = i
            break

    if target_idx is None:
        return None

    # Extract from this section start to the next section start (or end of file)
    section_line_start = section_starts[target_idx]
    # Go back to include any preceding metadata lines for this section
    # (Graph: and Data: lines appear before Source:)
    metadata_start = section_line_start
    for j in range(section_line_start - 1, max(section_line_start - 5, -1), -1):
        if source_marker in lines[j] or (
            ":    0:Graph:" in lines[j] or ":    0:Data:" in lines[j] or ":    0:Runs:" in lines[j]
        ):
            metadata_start = j
        else:
            break

    # End at next section's metadata start or end of text
    if target_idx + 1 < len(section_starts):
        next_section = section_starts[target_idx + 1]
        # Walk back past Graph:/Data:/Runs: metadata of next section
        end = next_section
        for j in range(next_section - 1, max(next_section - 5, -1), -1):
            if ":    0:Graph:" in lines[j] or ":    0:Data:" in lines[j] or ":    0:Runs:" in lines[j]:
                end = j
            else:
                break
    else:
        end = len(lines)

    return "".join(lines[metadata_start:end])


# ── gcov invocation ───────────────────────────────────────────────────────────

class _GcovError(Exception):
    def __init__(self, msg: str, stderr: str = "") -> None:
        super().__init__(msg)
        self.stderr = stderr


def _run_gcov(gcov_cmd: str, source_copy: Path, tmp_dir: Path) -> str:
    """
    Run gcov in tmp_dir, capturing text output to stdout (-t flag).
    Returns the raw gcov text.
    """
    try:
        proc = subprocess.run(
            [
                gcov_cmd,
                "-b",               # include branch data in output
                "--branch-counts",  # show branch execution counts (not percentages)
                "-t",               # output to stdout instead of .gcov files
                str(source_copy),
            ],
            capture_output=True,
            text=True,
            cwd=str(tmp_dir),
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise _GcovError("gcov timed out after 30 s") from exc
    except OSError as exc:
        raise _GcovError(f"Failed to run gcov: {exc}") from exc

    if proc.returncode != 0:
        raise _GcovError(
            f"gcov exited {proc.returncode}: {proc.stderr[:500]}",
            proc.stderr,
        )
    return proc.stdout


def _run_llvm_cov(
    vi: ValidatedInput,
    gf: GeneratedFiles,
    cb: CompiledBinary,
    eo: ExecutionOutput,
) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    if eo.profraw_path is None or not eo.profraw_path.exists():
        raise _GcovError("LLVM profile raw file missing after execution")

    profdata = gf.tmp_dir / "test.profdata"
    _run_llvm_step(
        [vi.toolchain.llvm_profdata, "merge", "-sparse", str(eo.profraw_path), "-o", str(profdata)],
        gf.tmp_dir,
        "llvm-profdata merge failed",
    )
    export_text = _run_llvm_step(
        [
            vi.toolchain.llvm_cov,
            "export",
            str(cb.binary_path),
            f"-instr-profile={profdata}",
            "-format=text",
        ],
        gf.tmp_dir,
        "llvm-cov export failed",
    )
    return _parse_llvm_cov_export(export_text, gf.source_copy)


def _run_llvm_step(cmd: list[str], cwd: Path, message: str) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd), timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise _GcovError(f"{message}: timed out after 30 s") from exc
    except OSError as exc:
        raise _GcovError(f"{message}: {exc}") from exc
    if proc.returncode != 0:
        raise _GcovError(f"{message}: exit {proc.returncode}: {proc.stderr[:500]}", proc.stderr)
    return proc.stdout


def _parse_llvm_cov_export(text: str, source_copy: Path) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _GcovError(f"llvm-cov export produced invalid JSON: {exc}") from exc

    target = source_copy.resolve()
    files = payload.get("data", [{}])[0].get("files", [])
    file_entry = None
    for entry in files:
        filename = Path(entry.get("filename", ""))
        if filename.name == source_copy.name or filename.resolve() == target:
            file_entry = entry
            break
    if file_entry is None:
        raise _GcovError(f"llvm-cov export did not contain source file: {source_copy.name}")

    source_lines = _load_source_lines(source_copy)
    source_line_count = len(source_lines) - 1
    line_counts: dict[int, int] = _llvm_region_line_counts(payload, target, source_copy.name, source_line_count)
    for segment in file_entry.get("segments", []):
        if len(segment) >= 3:
            line_no = int(segment[0])
            count = int(segment[2])
            # LLVM emits multiple segments per line.  The first segment is the
            # line's entry count; later zero-width/region-end segments can have
            # different counts and must not make an unvisited line look visited.
            line_counts.setdefault(line_no, count)

    branches: list[BranchCoverage] = []
    branch_idx_by_line: dict[int, int] = {}
    for branch in file_entry.get("branches", []):
        if len(branch) >= 6:
            line_no = int(branch[0])
            idx = branch_idx_by_line.get(line_no, 0)
            true_count = int(branch[4])
            false_count = int(branch[5])
            branches.append(BranchCoverage(line_no=line_no, branch_index=idx, taken=true_count))
            branches.append(BranchCoverage(line_no=line_no, branch_index=idx + 1, taken=false_count))
            branch_idx_by_line[line_no] = idx + 2

    lines = [
        LineCoverage(
            line_no=i,
            count=line_counts.get(i, 0),
            is_statement=i in line_counts and _looks_like_statement(source_lines[i]),
        )
        for i in range(1, source_line_count + 1)
    ]
    return lines, branches


def _llvm_region_line_counts(
    payload: dict,
    target: Path,
    source_filename: str,
    source_line_count: int,
) -> dict[int, int]:
    counts: dict[int, int] = {}
    functions = payload.get("data", [{}])[0].get("functions", [])
    for function in functions:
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
    if not stripped:
        return False
    if stripped in ("{", "}", "};"):
        return False
    if stripped.startswith(("//", "/*", "*")):
        return False
    return True


# ── gcov output parsing ───────────────────────────────────────────────────────

def _parse_gcov(text: str) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    """Parse gcov -t --branch-counts output into typed structures."""
    lines: list[LineCoverage] = []
    branches: list[BranchCoverage] = []

    current_line_no: int | None = None

    for raw_line in text.splitlines():
        # Line entry
        lm = _LINE_RE.match(raw_line)
        if lm:
            count_str = lm.group("count").strip()
            lineno = int(lm.group("lineno"))

            if lineno == 0:
                # gcov header metadata lines (Source:, Graph:, etc.) — skip
                current_line_no = None
                continue

            is_stmt = True
            count = 0
            if count_str == _NOT_STATEMENT:
                is_stmt = False
            elif count_str.lstrip("#") == "":
                # "#####" = never executed statement
                is_stmt = True
                count = 0
            else:
                try:
                    count = int(count_str)
                except ValueError:
                    is_stmt = False

            current_line_no = lineno
            lines.append(LineCoverage(line_no=lineno, count=count, is_statement=is_stmt))
            continue

        # Branch entry (follows the line it belongs to)
        bm = _BRANCH_RE.match(raw_line)
        if bm and current_line_no is not None:
            idx = int(bm.group("idx"))
            taken_str = bm.group("taken")
            taken = int(taken_str) if taken_str is not None else 0
            branches.append(BranchCoverage(line_no=current_line_no, branch_index=idx, taken=taken))

    return lines, branches


def _load_source_lines(source_copy: Path) -> tuple[str, ...]:
    try:
        text = source_copy.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    # index 0 unused — line numbers are 1-based
    return ("", *text.splitlines())


def _merge_execution_into_baseline(
    baseline_lines: list[LineCoverage],
    baseline_branches: list[BranchCoverage],
    exec_lines: list[LineCoverage],
    exec_branches: list[BranchCoverage],
) -> tuple[list[LineCoverage], list[BranchCoverage]]:
    """Keep baseline structure; overlay execution counts where available."""
    exec_line_map = {l.line_no: l for l in exec_lines}
    merged_lines: list[LineCoverage] = []
    for line in baseline_lines:
        executed = exec_line_map.get(line.line_no)
        if executed is not None:
            merged_lines.append(
                LineCoverage(
                    line_no=line.line_no,
                    count=executed.count,
                    is_statement=line.is_statement or executed.is_statement,
                )
            )
        else:
            merged_lines.append(line)

    exec_branch_map = {
        (b.line_no, b.branch_index): b.taken for b in exec_branches
    }
    merged_branches: list[BranchCoverage] = []
    for branch in baseline_branches:
        taken = exec_branch_map.get((branch.line_no, branch.branch_index), branch.taken)
        merged_branches.append(
            BranchCoverage(
                line_no=branch.line_no,
                branch_index=branch.branch_index,
                taken=taken,
            )
        )
    for key, taken in exec_branch_map.items():
        if not any(b.line_no == key[0] and b.branch_index == key[1] for b in merged_branches):
            merged_branches.append(
                BranchCoverage(line_no=key[0], branch_index=key[1], taken=taken)
            )
    return merged_lines, merged_branches


# ── function scope detection ─────────────────────────────────────────────────

def _short_function_name(function_signature: str) -> str:
    """Extract bare function name from AkaUT signature (Hjson/_toUtf8(...) or Ns::func(...))."""
    base = function_signature.split("(")[0].strip()
    if "/" in base:
        return base.rsplit("/", 1)[-1].strip()
    if "::" in base:
        return base.rsplit("::", 1)[-1].strip()
    return base


def _detect_function_scope(vi: ValidatedInput, source_copy: Path) -> FunctionScope | None:
    """
    Detect which lines of the source file belong to the target function.
    Uses tree-sitter when possible; falls back to brace-counting heuristic.
    Returns None if detection fails (caller uses full-file coverage).
    """
    try:
        source_text = source_copy.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    short_name = _short_function_name(vi.function_signature)

    try:
        return _tree_sitter_scope(source_text, short_name, vi.language)
    except Exception:  # noqa: BLE001
        pass

    return _brace_heuristic_scope(source_text, short_name)


def _tree_sitter_scope(source_text: str, short_name: str, language: str) -> FunctionScope | None:
    import tree_sitter_c
    import tree_sitter_cpp
    from tree_sitter import Language as TSLanguage, Parser as TSParser

    lang = TSLanguage(tree_sitter_cpp.language() if language == "cpp" else tree_sitter_c.language())
    parser = TSParser(lang)
    tree = parser.parse(source_text.encode("utf-8"))

    for node in _iter_nodes(tree.root_node):
        if node.type == "function_definition":
            declarator = node.child_by_field_name("declarator")
            name = _extract_func_name(declarator, source_text.encode("utf-8")) if declarator else None
            if name and name == short_name:
                start = node.start_point[0] + 1  # 1-based
                end = node.end_point[0] + 1
                return FunctionScope(start_line=start, end_line=end)
    return None


def _iter_nodes(node):
    yield node
    for child in node.children:
        yield from _iter_nodes(child)


def _extract_func_name(node, source_bytes: bytes) -> str | None:
    if node.type == "identifier":
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8")
    declarator = node.child_by_field_name("declarator")
    if declarator:
        result = _extract_func_name(declarator, source_bytes)
        if result:
            return result
    for child in node.children:
        result = _extract_func_name(child, source_bytes)
        if result:
            return result
    return None


def _brace_heuristic_scope(source_text: str, short_name: str) -> FunctionScope | None:
    """Find function by matching its name then counting braces."""
    lines = source_text.splitlines()
    start_line: int | None = None
    depth = 0

    for i, line in enumerate(lines, start=1):
        if start_line is None:
            if short_name in line and "(" in line:
                start_line = i
                depth = line.count("{") - line.count("}")
        else:
            depth += line.count("{") - line.count("}")
            if depth <= 0 and "{" in "".join(lines[start_line - 1:i]):
                return FunctionScope(start_line=start_line, end_line=i)

    return None


# ── consistency checks ────────────────────────────────────────────────────────

def _verify_coverage_consistency(lines: list[LineCoverage], branches: list[BranchCoverage]) -> list[str]:
    errors: list[str] = []
    max_line = max((l.line_no for l in lines), default=0)
    for b in branches:
        if b.line_no > max_line:
            errors.append(
                f"Branch at line {b.line_no} references a line beyond max source line {max_line}"
            )
        if b.taken < 0:
            errors.append(f"Branch at line {b.line_no} has negative taken count: {b.taken}")
    stmt_total = sum(1 for l in lines if l.is_statement)
    if stmt_total == 0:
        errors.append("No statement lines found in gcov output — source may not match")
    return errors
