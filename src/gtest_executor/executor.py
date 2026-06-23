"""
GTestExecutor — public API and TestCaseExecutor protocol implementation.

Usage as a drop-in replacement for AkaUTExecutor in covxplore:

    from gtest_executor import GTestExecutor
    executor = GTestExecutor(include_dirs=["/path/to/source/dir"])
    result = executor.execute(absolute_path, test_body, test_name)
    # result.raw has the same shape as AkaUT's ExecuteResult.raw

Usage standalone:

    from gtest_executor import GTestExecutor, ExecutionRequest
    req = ExecutionRequest(
        absolute_path="/path/src.cpp\\Ns::func(int)",
        test_body="int AKA_AI_x = 5; func(AKA_AI_x);",
    )
    result = GTestExecutor().run(req)
"""
from __future__ import annotations

import logging
from pathlib import Path

from gtest_executor.models import ExecutionRequest, GTestExecuteResult
from gtest_executor.pipeline import Pipeline

logger = logging.getLogger(__name__)


class GTestExecutor:
    """
    Local C/C++ test executor using g++ and gcov.

    Implements the same execute() interface as AkaUTExecutor so it can be
    substituted directly in covxplore's ExecuteTestcaseTool.

    Parameters
    ----------
    include_dirs:
        Additional -I directories passed to the compiler.  The source file's
        own directory is always added automatically.
    extra_compile_flags:
        Extra flags forwarded to g++ (e.g. "-std=c++17", "-DNDEBUG").
    timeout_sec:
        Per-test execution timeout in seconds.
    compiler:
        Compiler command ("g++" or "gcc").  Defaults to "g++".
    gcov_tool:
        gcov command.  Defaults to "gcov".
    """

    def __init__(
        self,
        include_dirs: list[str | Path] | None = None,
        project_sources: list[str | Path] | None = None,
        extra_compile_flags: list[str] | None = None,
        timeout_sec: float = 30.0,
        compiler: str = "clang++",
        gcov_tool: str = "gcov",
        coverage_backend: str = "llvm",
        llvm_profdata: str = "llvm-profdata",
        llvm_cov: str = "llvm-cov",
    ) -> None:
        self._include_dirs = [str(d) for d in (include_dirs or [])]
        self._project_sources = [str(s) for s in (project_sources or [])]
        self._extra_flags = list(extra_compile_flags or [])
        self._timeout_sec = timeout_sec
        self._compiler = compiler
        self._gcov_tool = gcov_tool
        self._coverage_backend = coverage_backend
        self._llvm_profdata = llvm_profdata
        self._llvm_cov = llvm_cov
        self._pipeline = Pipeline()

    # ── TestCaseExecutor protocol ─────────────────────────────────────────────

    def execute(
        self,
        absolute_path: str,
        test_body: str,
        test_name: str | None = None,
    ) -> GTestExecuteResult:
        """
        Compile, run, and measure coverage for one test body.

        Parameters match covxplore's AkaUTExecutor.execute() signature.
        Returns a GTestExecuteResult whose .raw dict is compatible with
        covxplore.api_client.ExecuteResult(raw=...).
        """
        req = ExecutionRequest(
            absolute_path=absolute_path,
            test_body=test_body,
            test_name=test_name,
            include_dirs=self._include_dirs,
            project_sources=self._project_sources,
            extra_compile_flags=self._extra_flags,
            timeout_sec=self._timeout_sec,
            compiler=self._compiler,
            gcov_tool=self._gcov_tool,
            coverage_backend=self._coverage_backend,  # type: ignore[arg-type]
            llvm_profdata=self._llvm_profdata,
            llvm_cov=self._llvm_cov,
        )
        logger.info(
            "GTestExecutor.execute: %s / %s",
            req.source_file(),
            req.resolved_test_name(),
        )
        return self._pipeline.run(req)

    # ── convenience method for direct use ────────────────────────────────────

    def run(self, req: ExecutionRequest) -> GTestExecuteResult:
        """Direct pipeline entry point when you already have an ExecutionRequest."""
        return self._pipeline.run(req)
