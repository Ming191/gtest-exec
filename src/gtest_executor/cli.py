"""
CLI entry point: gtest-executor

Usage examples:

  # Run a test body from a file and print JSON result
  gtest-executor run \
    --path "/abs/path/src.cpp\\Hjson::_fromUtf8(...)" \
    --body-file body.cpp \
    --include /abs/path/hjson \
    --out result.json

  # Run a test body from stdin
  echo "int AKA_AI_x = 5; func(AKA_AI_x);" | \
  gtest-executor run --path "..." --stdin

  # Dry-run: validate inputs + generate harness without compiling
  gtest-executor validate --path "..." --body-file body.cpp

  # Show pipeline stage details (verbose JSON)
  gtest-executor run --path "..." --body-file body.cpp --verbose
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from gtest_executor.executor import GTestExecutor
from gtest_executor.models import ExecutionRequest
from gtest_executor.stages.s1_validate import S1_ValidateInput
from gtest_executor.stages.s2_generate import S2_GenerateTestFile


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        prog="gtest-executor",
        description="Local C/C++ test executor with gcov or LLVM coverage measurement",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    # Allow --verbose after the subcommand too

    # ── run ──────────────────────────────────────────────────────────────────
    run_p = sub.add_parser("run", help="Compile, execute, and measure coverage")
    _add_common_args(run_p)
    run_p.add_argument("--out", metavar="FILE", help="Write JSON result to FILE")
    run_p.add_argument("--verbose", action="store_true", help="Enable DEBUG logging")
    run_p.add_argument(
        "--source",
        action="append",
        default=[],
        dest="project_sources",
        metavar="FILE",
        help="Additional .cpp file compiled (without coverage) and linked (repeatable)",
    )
    run_p.add_argument("--timeout", type=float, default=30.0, metavar="SEC")
    run_p.add_argument("--compiler", default="clang++", metavar="CMD")
    run_p.add_argument("--gcov", default="gcov", metavar="CMD")
    run_p.add_argument(
        "--coverage-backend",
        choices=("gcov", "llvm"),
        default="llvm",
        help="Coverage backend: gcov or llvm (llvm-profdata + llvm-cov)",
    )
    run_p.add_argument("--llvm-profdata", default="llvm-profdata", metavar="CMD")
    run_p.add_argument("--llvm-cov", default="llvm-cov", metavar="CMD")
    run_p.add_argument(
        "--extra-flag",
        action="append",
        default=[],
        dest="extra_flags",
        metavar="FLAG",
        help="Extra compiler flag (repeatable, e.g. --extra-flag -std=c++17)",
    )

    # ── validate ─────────────────────────────────────────────────────────────
    val_p = sub.add_parser(
        "validate",
        help="Validate inputs and show generated harness (no compilation)",
    )
    _add_common_args(val_p)

    args = parser.parse_args()

    verbose = getattr(args, "verbose", False)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s [%(name)s] %(message)s",
    )

    test_body = _read_body(args)

    if args.command == "validate":
        _cmd_validate(args, test_body)
    elif args.command == "run":
        _cmd_run(args, test_body)


def _add_common_args(p) -> None:
    p.add_argument(
        "--path",
        required=True,
        metavar="ABSOLUTE_PATH",
        help='AkaUT-format path: "/file.cpp\\\\Namespace::func(args)"',
    )
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--body-file", metavar="FILE", help="Read test body from FILE")
    group.add_argument("--body", metavar="CODE", help="Test body as inline string")
    group.add_argument("--stdin", action="store_true", help="Read test body from stdin")
    p.add_argument(
        "--include",
        action="append",
        default=[],
        dest="include_dirs",
        metavar="DIR",
        help="Extra -I directory (repeatable)",
    )
    p.add_argument("--test-name", default=None, metavar="NAME")


def _read_body(args) -> str:
    if getattr(args, "stdin", False):
        return sys.stdin.read()
    if getattr(args, "body", None):
        return args.body
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8")
    return ""


def _cmd_validate(args, test_body: str) -> None:
    req = ExecutionRequest(
        absolute_path=args.path,
        test_body=test_body,
        test_name=args.test_name,
        include_dirs=args.include_dirs,
    )

    # Stage 1
    r1 = S1_ValidateInput().run(req)
    _print_stage("S1_VALIDATE", r1)
    if not r1.ok:
        sys.exit(1)

    # Stage 2
    import shutil
    r2 = S2_GenerateTestFile().run(r1.value)
    _print_stage("S2_GENERATE", r2)
    if r2.ok:
        print("\n── Generated harness ────────────────────────────────────────────")
        print(r2.value.harness_path.read_text(encoding="utf-8"))
        shutil.rmtree(r2.value.tmp_dir, ignore_errors=True)
    else:
        sys.exit(1)


def _cmd_run(args, test_body: str) -> None:
    executor = GTestExecutor(
        include_dirs=args.include_dirs,
        project_sources=getattr(args, "project_sources", []),
        extra_compile_flags=args.extra_flags,
        timeout_sec=args.timeout,
        compiler=args.compiler,
        gcov_tool=args.gcov,
        coverage_backend=args.coverage_backend,
        llvm_profdata=args.llvm_profdata,
        llvm_cov=args.llvm_cov,
    )
    result = executor.execute(args.path, test_body, test_name=args.test_name)

    output = {
        "test_name": result.test_name,
        "status": result.status,
        "elapsed_ms": round(result.elapsed_ms, 1),
        "statement_coverage": {
            "visited": result.statement_coverage.visited,
            "total": result.statement_coverage.total,
            "pct": round(result.statement_coverage.progress * 100, 1),
        },
        "branch_coverage": {
            "visited": result.branch_coverage.visited,
            "total": result.branch_coverage.total,
            "pct": round(result.branch_coverage.progress * 100, 1),
        },
        "unvisited_statements": [
            {"line": s.line_in_function, "text": s.statement_text}
            for s in result.unvisited_statements
        ],
        "unvisited_branches": [
            {"line": b.line_in_function, "branch_idx": b.branch_index}
            for b in result.unvisited_branches
        ],
        "execute_log": result.execute_log,
    }

    json_text = json.dumps(output, indent=2)
    print(json_text)

    if args.out:
        Path(args.out).write_text(json_text + "\n", encoding="utf-8")
        print(f"\nResult written to {args.out}", file=sys.stderr)

    if result.status not in ("PASSED", "FAILED"):
        sys.exit(1)


def _print_stage(name: str, result) -> None:
    mark = "✓" if result.ok else "✗"
    print(f"{mark} {name}: {'OK' if result.ok else result.error}")
    if result.evidence:
        for k, v in result.evidence.items():
            print(f"    {k}: {v}")


if __name__ == "__main__":
    main()
