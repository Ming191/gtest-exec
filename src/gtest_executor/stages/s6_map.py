"""Stage 6 — Map raw gcov coverage data to an ExecuteResult-compatible result."""
from __future__ import annotations

import re

from gtest_executor.models import (
    BranchCoverage,
    CompiledBinary,
    CoverageSummary,
    ExecutionOutput,
    FunctionScope,
    GTestExecuteResult,
    GeneratedFiles,
    LineCoverage,
    RawCoverage,
    StageResult,
    UnvisitedBranch,
    UnvisitedStatement,
    ValidatedInput,
)
from gtest_executor.constants import HARNESS_EXCEPTION_EXIT

STAGE = "s6_map"


class S6_MapResult:
    """
    Map verified coverage data to the AkaUT-compatible ExecuteResult shape.

    Preconditions:
      - RawCoverage.lines is non-empty
      - ExecutionOutput is available for status determination

    Mapping rules:
      - status: PASSED if exit_code==0; RUNTIME_ERROR if crash/signal;
                FAILED if exit_code == harness exception marker (2)
      - statement_coverage: lines within function scope where is_statement==True
      - branch_coverage: branch points within function scope
      - unvisited_statements: statement lines with count == 0, relative line numbers
      - unvisited_branches: branch points with taken == 0
      - mcdcCoverage: always {0, 0, 0.0} — gcov cannot compute MC/DC

    Postconditions:
      - visited <= total for both statement and branch coverage
      - GTestExecuteResult.raw has all required keys for AkaUT compatibility
    """

    def run(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
        eo: ExecutionOutput,
        rc: RawCoverage,
    ) -> StageResult[GTestExecuteResult]:
        errors = self._check_preconditions(rc, eo)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors))

        result = self._execute(vi, eo, rc)

        post_errors = self._check_postconditions(result)
        if post_errors:
            return StageResult.failure(STAGE, "; ".join(post_errors))

        return StageResult.success(
            STAGE,
            result,
            evidence={
                "status": result.status,
                "stmt_visited": result.statement_coverage.visited,
                "stmt_total": result.statement_coverage.total,
                "branch_visited": result.branch_coverage.visited,
                "branch_total": result.branch_coverage.total,
                "unvisited_stmts": len(result.unvisited_statements),
                "unvisited_branches": len(result.unvisited_branches),
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(self, rc: RawCoverage, eo: ExecutionOutput) -> list[str]:
        errors: list[str] = []
        if not rc.lines:
            errors.append("RawCoverage.lines is empty — nothing to map")
        return errors

    # ── execution ────────────────────────────────────────────────────────────

    def _execute(
        self,
        vi: ValidatedInput,
        eo: ExecutionOutput,
        rc: RawCoverage,
    ) -> GTestExecuteResult:
        status = _determine_status(eo)
        log = _build_log(eo)
        scope = rc.function_scope

        # Filter coverage to function scope if available
        scoped_lines = _lines_in_scope(rc.lines, scope)
        scoped_branches = _branches_in_scope(rc.branches, scope)
        decision_lines = _static_decision_lines(rc.source_lines, scope)

        stmt_summary, unvisited_stmts = _summarize_statements(
            scoped_lines, scope, rc.source_lines
        )
        branch_summary, unvisited_branches = _summarize_branches(
            scoped_branches, scope, decision_lines, rc.source_lines
        )

        return GTestExecuteResult(
            test_name=vi.test_name,
            status=status,
            execute_log=log,
            statement_coverage=stmt_summary,
            branch_coverage=branch_summary,
            unvisited_statements=unvisited_stmts,
            unvisited_branches=unvisited_branches,
            elapsed_ms=eo.elapsed_ms,
        )

    # ── postconditions ───────────────────────────────────────────────────────

    def _check_postconditions(self, result: GTestExecuteResult) -> list[str]:
        errors: list[str] = []
        sc = result.statement_coverage
        bc = result.branch_coverage
        if sc.visited > sc.total:
            errors.append(
                f"Statement coverage invariant violated: visited ({sc.visited}) > total ({sc.total})"
            )
        if bc.visited > bc.total:
            errors.append(
                f"Branch coverage invariant violated: visited ({bc.visited}) > total ({bc.total})"
            )
        required_keys = {
            "testName", "status", "executeLog",
            "statementCoverage", "branchCoverage", "mcdcCoverage",
            "unvisitedMcdcConditions", "conditionTrace", "traceSummary",
            "unvisitedStatements", "unvisitedBranches",
        }
        raw = result.raw
        missing = required_keys - set(raw.keys())
        if missing:
            errors.append(f"GTestExecuteResult.raw is missing keys: {sorted(missing)}")
        return errors


# ── helpers ───────────────────────────────────────────────────────────────────

def _determine_status(eo: ExecutionOutput) -> str:
    if eo.timed_out:
        return "RUNTIME_ERROR"
    if eo.exit_code < 0:
        # Killed by signal (Unix negative exit code)
        return "RUNTIME_ERROR"
    if eo.exit_code == 0:
        return "PASSED"
    if eo.exit_code == HARNESS_EXCEPTION_EXIT:
        return "RUNTIME_ERROR"
    # Exit code > 0 but not our sentinel — treat as test FAILED
    return "FAILED"


def _build_log(eo: ExecutionOutput) -> str:
    parts: list[str] = []
    if eo.timed_out:
        parts.append("[TIMEOUT] Binary exceeded time limit")
    if eo.exit_code < 0:
        parts.append(f"[SIGNAL] Process killed by signal {-eo.exit_code}")
    if eo.stderr.strip():
        parts.append(f"stderr:\n{eo.stderr.strip()}")
    if eo.stdout.strip():
        parts.append(f"stdout:\n{eo.stdout.strip()}")
    return "\n".join(parts)


def _lines_in_scope(
    lines: list[LineCoverage], scope: FunctionScope | None
) -> list[LineCoverage]:
    if scope is None:
        return lines
    return [l for l in lines if scope.start_line <= l.line_no <= scope.end_line]


def _branches_in_scope(
    branches: list[BranchCoverage], scope: FunctionScope | None
) -> list[BranchCoverage]:
    if scope is None:
        return branches
    return [b for b in branches if scope.start_line <= b.line_no <= scope.end_line]


def _summarize_statements(
    lines: list[LineCoverage],
    scope: FunctionScope | None,
    source_lines: tuple[str, ...] = (),
) -> tuple[CoverageSummary, list[UnvisitedStatement]]:
    stmts = [l for l in lines if l.is_statement]
    visited = sum(1 for l in stmts if l.count > 0)
    total = len(stmts)

    scope_start = scope.start_line if scope else 1
    unvisited = [
        UnvisitedStatement(
            line_in_function=l.line_no - scope_start + 1,
            statement_text=_statement_label(l.line_no, source_lines),
        )
        for l in stmts
        if l.count == 0
    ]
    return CoverageSummary(visited=visited, total=total), unvisited


def _summarize_branches(
    branches: list[BranchCoverage],
    scope: FunctionScope | None,
    decision_lines: list[int] | None = None,
    source_lines: tuple[str, ...] = (),
) -> tuple[CoverageSummary, list[UnvisitedBranch]]:
    """Collapse coverage arcs into one decision per branch line.

    Counting unit: 1 branch = 1 decision point.  A decision is *covered* when
    both its TRUE and FALSE outcomes have been exercised at least once.  This
    is consistent with DO-178C decision coverage terminology and makes the
    metric directly comparable across backends (AkaUT CDG, LLVM, gcov).
    """
    scope_start = scope.start_line if scope else 1
    condition_map = _build_condition_map(source_lines)

    by_line: dict[int, list[BranchCoverage]] = {}
    for branch in branches:
        by_line.setdefault(branch.line_no, []).append(branch)

    line_nos = decision_lines if decision_lines else sorted(by_line)
    total_decisions = 0
    covered_decisions = 0
    unvisited: list[UnvisitedBranch] = []

    for line_no in line_nos:
        arcs = sorted(by_line.get(line_no, []), key=lambda b: b.branch_index)
        rel_line = line_no - scope_start + 1
        # Aggregate all short-circuit arc pairs into a single decision outcome:
        # TRUE  = any true-arc taken (at least one sub-expression short-circuited)
        # FALSE = any false-arc taken (at least one sub-expression evaluated false)
        true_taken  = any(arcs[i].taken > 0     for i in range(0, len(arcs), 2)) if arcs else False
        false_taken = any(arcs[i + 1].taken > 0 for i in range(0, len(arcs), 2) if i + 1 < len(arcs)) if arcs else False
        total_decisions += 1
        covered_decisions += 1 if (true_taken and false_taken) else 0
        unvisited.append(
            UnvisitedBranch(
                line_in_function=rel_line,
                branch_index=0,
                true_visited=true_taken,
                false_visited=false_taken,
                condition=_resolve_branch_condition(
                    line_no, condition_map, source_lines, scope
                ),
            )
        )

    return CoverageSummary(visited=covered_decisions, total=total_decisions), unvisited


# ── condition extraction ──────────────────────────────────────────────────────

_KEYWORD_RE = re.compile(r"\b(?:if|while|for)\s*\(")
_RETURN_LOGIC_RE = re.compile(r"\breturn\s+(.+?)\s*;")


def _build_condition_map(source_lines: tuple[str, ...]) -> dict[int, str]:
    """
    Return a mapping from absolute 1-based line number to the condition text
    of the decision node that starts on that line (the expression inside the
    outermost parentheses of if/while/for, the condition of a ternary, or a
    short-circuit return expression using && / ||).

    Attempts tree-sitter (precise, handles multi-line conditions) then fills
    gaps with a single-line regex extraction.
    """
    if not source_lines:
        return {}
    # source_lines[0] is "" (dummy placeholder); [1..n] are the real lines.
    source_text = "\n".join(source_lines[1:])
    result: dict[int, str] = {}
    try:
        result = _condition_map_ts(source_text)
    except Exception:  # noqa: BLE001
        pass
    for lineno, cond in _condition_map_regex(source_lines).items():
        result.setdefault(lineno, cond)
    return result


def _condition_map_ts(source_text: str) -> dict[int, str]:
    """Use tree-sitter-cpp to extract the condition expression of every decision."""
    import tree_sitter_cpp  # type: ignore[import]
    from tree_sitter import Language as TSLanguage, Parser as TSParser  # type: ignore[import]

    lang = TSLanguage(tree_sitter_cpp.language())
    parser = TSParser(lang)
    src_bytes = source_text.encode("utf-8")
    tree = parser.parse(src_bytes)

    _DECISION_TYPES = frozenset({
        "if_statement",
        "while_statement",
        "for_statement",
        "do_statement",
        "conditional_expression",  # ternary a ? b : c
    })

    result: dict[int, str] = {}
    for node in _ts_iter_nodes(tree.root_node):
        if node.type not in _DECISION_TYPES:
            continue
        cond_node = node.child_by_field_name("condition")
        if cond_node is None:
            continue
        abs_line = node.start_point[0] + 1  # tree-sitter is 0-based; +1 for 1-based
        if abs_line not in result:
            text = src_bytes[cond_node.start_byte:cond_node.end_byte].decode("utf-8").strip()
            if text:
                result[abs_line] = text

    for node in _ts_iter_nodes(tree.root_node):
        if node.type == "return_statement":
            _map_return_statement(node, src_bytes, result)

    return result


def _map_return_statement(node, src_bytes: bytes, result: dict[int, str]) -> None:
    """Map short-circuit return expressions (&& / ||) to their source line(s)."""
    value = _return_value_node(node)
    if value is None:
        return
    expr = src_bytes[value.start_byte : value.end_byte].decode("utf-8").strip()
    if not _expr_has_short_circuit(expr):
        return
    start_ln = value.start_point[0] + 1
    end_ln = value.end_point[0] + 1
    for ln, operand in _logical_operand_lines(value, src_bytes).items():
        if ln != start_ln or start_ln == end_ln:
            result.setdefault(ln, operand)
    for ln in range(start_ln, end_ln + 1):
        result[ln] = expr


def _return_value_node(return_node):
    for child in return_node.children:
        if child.type not in ("return", ";"):
            return child
    return None


def _expr_has_short_circuit(expr: str) -> bool:
    return "&&" in expr or "||" in expr


def _logical_operand_lines(node, src_bytes: bytes) -> dict[int, str]:
    """Map each short-circuit operand to the line where it starts."""
    if node.type == "binary_expression":
        op_node = next((c for c in node.children if c.type in ("&&", "||")), None)
        if op_node is not None:
            operands = [c for c in node.children if c is not op_node]
            out: dict[int, str] = {}
            for operand in operands:
                out.update(_logical_operand_lines(operand, src_bytes))
            return out
    line = node.start_point[0] + 1
    text = src_bytes[node.start_byte : node.end_byte].decode("utf-8").strip()
    return {line: text} if text else {}


def _ts_iter_nodes(node):
    yield node
    for child in node.children:
        yield from _ts_iter_nodes(child)


def _condition_map_regex(source_lines: tuple[str, ...]) -> dict[int, str]:
    """
    Regex fallback: scan each line for if/while/for and extract the balanced
    parenthesised condition on that same line.  Works only when the entire
    condition fits on one line; silently skips multi-line conditions.
    """
    result: dict[int, str] = {}
    for abs_lineno in range(1, len(source_lines)):
        text = source_lines[abs_lineno]
        m = _KEYWORD_RE.search(text)
        if m:
            # Walk forward collecting balanced parens from the opening '('
            paren_start = text.index("(", m.start())
            depth = 0
            chars: list[str] = []
            for ch in text[paren_start:]:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
                if depth > 0:
                    chars.append(ch)
            cond = "".join(chars[1:]).strip()  # drop the leading '(' we kept
            if cond:
                result[abs_lineno] = cond
        ret = _return_logical_expr_from_line(text)
        if ret:
            result.setdefault(abs_lineno, ret)
    return result


def _return_logical_expr_from_line(text: str) -> str:
    m = _RETURN_LOGIC_RE.search(text)
    if not m:
        return ""
    expr = m.group(1).strip()
    return expr if _expr_has_short_circuit(expr) else ""


def _resolve_branch_condition(
    line_no: int,
    condition_map: dict[int, str],
    source_lines: tuple[str, ...],
    scope: FunctionScope | None,
) -> str:
    """Resolve a human-readable branch label, including gcov line attribution gaps."""
    if line_no in condition_map:
        return condition_map[line_no]
    scope_start = scope.start_line if scope else 1
    scope_end = scope.end_line if scope else len(source_lines) - 1
    for radius in range(1, 30):
        for ln in (line_no + radius, line_no - radius):
            if scope_start <= ln <= scope_end and ln in condition_map:
                return condition_map[ln]
    for ln in range(line_no, min(scope_end, len(source_lines) - 1) + 1):
        cond = _return_logical_expr_from_line(source_lines[ln])
        if cond:
            return cond
    for ln in range(line_no, scope_start - 1, -1):
        cond = _return_logical_expr_from_line(source_lines[ln])
        if cond:
            return cond
    return ""


def _static_decision_lines(
    source_lines: tuple[str, ...], scope: FunctionScope | None
) -> list[int]:
    """Return absolute source line numbers of if / else-if decisions in scope."""
    if scope is None or not source_lines:
        return []
    pattern = re.compile(r"\bif\s*\(")
    else_if = re.compile(r"\}\s*else\s+if\s*\(")
    lines: list[int] = []
    for lineno in range(scope.start_line, scope.end_line + 1):
        if lineno >= len(source_lines):
            break
        text = source_lines[lineno].strip()
        if pattern.search(text) or else_if.search(text):
            lines.append(lineno)
    return lines


def _statement_label(line_no: int, source_lines: tuple[str, ...]) -> str:
    if 0 < line_no < len(source_lines):
        text = source_lines[line_no].strip()
        if text:
            return text
    return f"line {line_no}"
