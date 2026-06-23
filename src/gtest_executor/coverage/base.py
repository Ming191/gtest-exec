"""Coverage backend interface and shared helpers."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable

from gtest_executor.models import (
    BranchCoverage,
    CompiledBinary,
    ExecutionOutput,
    FunctionScope,
    GeneratedFiles,
    LineCoverage,
    RawCoverage,
    ValidatedInput,
)


class CoverageError(Exception):
    """Coverage backend failed to run or parse output."""

    def __init__(self, msg: str, stderr: str = "") -> None:
        super().__init__(msg)
        self.stderr = stderr


class CoverageBackend(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """Backend identifier (e.g. 'gcov', 'llvm')."""
        ...

    @abstractmethod
    def compile_flags(self) -> list[str]: ...

    @abstractmethod
    def link_flags(self) -> list[str]: ...

    @abstractmethod
    def compile_artifact_sentinel(self, gf: GeneratedFiles, harness_obj: Path) -> Path: ...

    def execution_env(self, gf: GeneratedFiles) -> dict[str, str]:
        return os.environ.copy()

    @abstractmethod
    def coverage_data_path(self, gf: GeneratedFiles, cb: CompiledBinary) -> Path | None: ...

    @abstractmethod
    def run(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
        eo: ExecutionOutput,
        baseline: RawCoverage | None = None,
    ) -> RawCoverage: ...

    @abstractmethod
    def parse_baseline(
        self,
        vi: ValidatedInput,
        gf: GeneratedFiles,
        cb: CompiledBinary,
    ) -> RawCoverage | None: ...


# ── Registry pattern for coverage backends ───────────────────────────────────

_BackendRegistry: dict[str, type[CoverageBackend]] = {}


def register_backend(name: str):
    """Decorator to register a CoverageBackend subclass."""

    def decorator(cls: type[CoverageBackend]) -> type[CoverageBackend]:
        _BackendRegistry[name] = cls
        return cls

    return decorator


def get_backend(vi: ValidatedInput) -> CoverageBackend:
    backend_name = vi.toolchain.coverage_backend
    if backend_name not in _BackendRegistry:
        raise CoverageError(f"Unknown coverage backend: {backend_name}")
    return _BackendRegistry[backend_name]()


def load_source_lines(source_copy: Path) -> tuple[str, ...]:
    try:
        text = source_copy.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    return ("", *text.splitlines())


def detect_function_scope(vi: ValidatedInput, source_copy: Path) -> FunctionScope | None:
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


def build_raw_coverage(
    gf: GeneratedFiles,
    lines: list[LineCoverage],
    branches: list[BranchCoverage],
    scope: FunctionScope | None,
) -> RawCoverage:
    return RawCoverage(
        source_path=gf.source_copy,
        lines=lines,
        branches=branches,
        function_scope=scope,
        total_lines_in_file=max((line.line_no for line in lines), default=0),
        source_lines=load_source_lines(gf.source_copy),
    )


def verify_coverage_consistency(lines: list[LineCoverage], branches: list[BranchCoverage]) -> list[str]:
    errors: list[str] = []
    max_line = max((line.line_no for line in lines), default=0)
    for branch in branches:
        if branch.line_no > max_line:
            errors.append(
                f"Branch at line {branch.line_no} references a line beyond max source line {max_line}"
            )
        if branch.taken < 0:
            errors.append(f"Branch at line {branch.line_no} has negative taken count: {branch.taken}")
    if sum(1 for line in lines if line.is_statement) == 0:
        errors.append("No statement lines found in gcov output — source may not match")
    return errors


def _short_function_name(function_signature: str) -> str:
    base = function_signature.split("(")[0].strip()
    if "/" in base:
        return base.rsplit("/", 1)[-1].strip()
    if "::" in base:
        return base.rsplit("::", 1)[-1].strip()
    return base


def _tree_sitter_scope(source_text: str, short_name: str, language: str) -> FunctionScope | None:
    import tree_sitter_c
    import tree_sitter_cpp
    from tree_sitter import Language as TSLanguage, Parser as TSParser

    lang = TSLanguage(tree_sitter_cpp.language() if language == "cpp" else tree_sitter_c.language())
    parser = TSParser(lang)
    tree = parser.parse(source_text.encode("utf-8"))
    source_bytes = source_text.encode("utf-8")
    for node in _iter_nodes(tree.root_node):
        if node.type == "function_definition":
            declarator = node.child_by_field_name("declarator")
            name = _extract_func_name(declarator, source_bytes) if declarator else None
            if name and name == short_name:
                return FunctionScope(start_line=node.start_point[0] + 1, end_line=node.end_point[0] + 1)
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
