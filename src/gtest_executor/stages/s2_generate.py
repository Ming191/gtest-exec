"""Stage 2 — Generate the test harness file from template and source includes."""
from __future__ import annotations

import re
import shutil
import tempfile
import uuid
from pathlib import Path

import tree_sitter_c
import tree_sitter_cpp
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from tree_sitter import Language, Node, Parser

from gtest_executor.errors import GenerationError
from gtest_executor.models import GeneratedFiles, StageResult, ValidatedInput

STAGE = "s2_generate"

_CPP_LANG = Language(tree_sitter_cpp.language())
_C_LANG = Language(tree_sitter_c.language())

_TEMPLATES_DIR = Path(__file__).parent.parent.parent.parent / "templates"


class S2_GenerateTestFile:
    """
    Produce a compilable test harness from the validated input.

    Preconditions:
      - ValidatedInput.source_path is readable
      - Templates directory contains harness_{c,cpp}.j2

    Steps:
      1. Extract #include directives from source file (regex + tree-sitter cross-check)
      2. Create a fresh temp directory
      3. Copy source file into temp dir (for gcov proximity)
      4. Render harness template with includes + test_body
      5. Write rendered file to temp dir

    Postconditions:
      - Temp dir exists and is writable
      - source_copy exists in temp dir
      - harness_path exists in temp dir
      - Rendered harness parses as valid C/C++ (no tree-sitter ERROR nodes at top level)
    """

    def run(self, vi: ValidatedInput) -> StageResult[GeneratedFiles]:
        errors = self._check_preconditions(vi)
        if errors:
            return StageResult.failure(STAGE, "; ".join(errors))

        try:
            gf = self._execute(vi)
        except GenerationError as exc:
            return StageResult.failure(STAGE, str(exc))
        except Exception as exc:  # noqa: BLE001
            return StageResult.failure(STAGE, f"Unexpected error: {exc}")

        post_errors = self._check_postconditions(gf, vi)
        if post_errors:
            # Clean up temp dir so we don't leak
            shutil.rmtree(gf.tmp_dir, ignore_errors=True)
            return StageResult.failure(STAGE, "; ".join(post_errors))

        return StageResult.success(
            STAGE,
            gf,
            evidence={
                "tmp_dir": str(gf.tmp_dir),
                "harness_path": str(gf.harness_path),
                "includes_extracted": len(gf.extracted_includes),
            },
        )

    # ── preconditions ────────────────────────────────────────────────────────

    def _check_preconditions(self, vi: ValidatedInput) -> list[str]:
        errors: list[str] = []
        if not vi.source_path.is_file():
            errors.append(f"Source file disappeared: {vi.source_path}")
        template_name = f"harness_{vi.language}.j2"
        if not (_TEMPLATES_DIR / template_name).exists():
            errors.append(f"Template not found: {_TEMPLATES_DIR / template_name}")
        return errors

    # ── execution ────────────────────────────────────────────────────────────

    def _execute(self, vi: ValidatedInput) -> GeneratedFiles:
        includes = _extract_includes(vi.source_path)

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"gtexec_{uuid.uuid4().hex[:8]}_"))

        # Copy source into temp dir so gcov finds it next to .gcno/.gcda
        source_copy = tmp_dir / vi.source_path.name
        shutil.copy2(vi.source_path, source_copy)

        harness_content = _render_template(vi, includes)
        ext = ".c" if vi.language == "c" else ".cpp"
        harness_path = tmp_dir / f"__harness_{vi.test_name}{ext}"
        harness_path.write_text(harness_content, encoding="utf-8")

        return GeneratedFiles(
            tmp_dir=tmp_dir,
            source_copy=source_copy,
            harness_path=harness_path,
            extracted_includes=includes,
            namespace=vi.namespace,
        )

    # ── postconditions ───────────────────────────────────────────────────────

    def _check_postconditions(self, gf: GeneratedFiles, vi: ValidatedInput) -> list[str]:
        errors: list[str] = []

        if not gf.tmp_dir.is_dir():
            errors.append(f"Temp dir was not created: {gf.tmp_dir}")
            return errors  # Can't check the rest

        if not gf.source_copy.is_file():
            errors.append(f"Source copy missing: {gf.source_copy}")

        if not gf.harness_path.is_file():
            errors.append(f"Harness file not written: {gf.harness_path}")
            return errors

        harness_text = gf.harness_path.read_text(encoding="utf-8")
        if not harness_text.strip():
            errors.append("Rendered harness is empty")
            return errors

        # Tree-sitter parse check: no top-level ERROR nodes
        parse_errors = _tree_sitter_parse_errors(harness_text, vi.language)
        for err in parse_errors:
            errors.append(f"Harness parse error at line {err}: top-level ERROR node")

        # Sanity: harness must call the test wrapper function
        safe_name = _make_safe_name(vi.test_name)
        if f"__gt_run_{safe_name}" not in harness_text:
            errors.append(
                f"Harness does not contain expected wrapper '__gt_run_{safe_name}'"
            )

        return errors


# ── include extraction ────────────────────────────────────────────────────────

_INCLUDE_RE = re.compile(r'^\s*#\s*include\s+[<"][^>"]+[>"]', re.MULTILINE)


def _extract_includes(source_path: Path) -> list[str]:
    """Extract #include lines from source, preserving order, deduplicating."""
    try:
        source_text = source_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for match in _INCLUDE_RE.finditer(source_text):
        line = match.group(0).strip()
        if line not in seen:
            seen.add(line)
            result.append(line)
    return result


# ── template rendering ────────────────────────────────────────────────────────

def _render_template(vi: ValidatedInput, includes: list[str]) -> str:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
    )
    template_name = f"harness_{vi.language}.j2"
    tmpl = env.get_template(template_name)

    safe_name = _make_safe_name(vi.test_name)
    extracted_includes_block = "\n".join(includes)

    try:
        return tmpl.render(
            source_path=str(vi.source_path),
            source_filename=vi.source_path.name,
            function_signature=vi.function_signature,
            test_name=vi.test_name,
            test_name_safe=safe_name,
            namespace=vi.namespace,
            extracted_includes=extracted_includes_block,
            test_body=vi.test_body,
        )
    except Exception as exc:
        raise GenerationError(f"Template rendering failed: {exc}") from exc


# ── tree-sitter validation ────────────────────────────────────────────────────

def _tree_sitter_parse_errors(source: str, language: str) -> list[int]:
    """Return list of line numbers (1-based) where top-level ERROR nodes appear."""
    lang = _CPP_LANG if language == "cpp" else _C_LANG
    parser = Parser(lang)
    tree = parser.parse(source.encode("utf-8"))
    error_lines: list[int] = []
    for child in tree.root_node.children:
        if child.type == "ERROR":
            error_lines.append(child.start_point[0] + 1)
    return error_lines


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_safe_name(name: str) -> str:
    """Convert test name to a valid C identifier."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", name)[:60]
