"""
gtest-executor — Verified local C/C++ test executor for gcov-based coverage.

Public API:

    from gtest_executor import GTestExecutor, ExecutionRequest

    executor = GTestExecutor(include_dirs=["/path/to/source"])
    result   = executor.execute("/abs/src.cpp\\Ns::func(int)", "int AKA_AI_x = 5; func(AKA_AI_x);")
    print(result.status)                    # PASSED | COMPILE_ERROR | RUNTIME_ERROR | FAILED
    print(result.statement_coverage)       # CoverageSummary(visited=4, total=5)

    # Drop-in for covxplore AkaUTExecutor:
    from covxplore.api_client import ExecuteResult
    akaut_compat = ExecuteResult(raw=result.raw)
"""
from gtest_executor.executor import GTestExecutor
from gtest_executor.models import ExecutionRequest, GTestExecuteResult
from gtest_executor.pipeline_stage import PipelineContext, PipelineStage, TestCaseExecutor

__all__ = [
    "GTestExecutor",
    "ExecutionRequest",
    "GTestExecuteResult",
    "PipelineContext",
    "PipelineStage",
    "TestCaseExecutor",
]
__version__ = "0.1.0"
