"""Pipeline stage interface and context for gtest-executor."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generic, TypeVar

from gtest_executor.models import (
    CompiledBinary,
    ExecutionOutput,
    ExecutionRequest,
    GeneratedFiles,
    GTestExecuteResult,
    RawCoverage,
    StageResult,
    ValidatedInput,
)

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


@dataclass
class PipelineContext:
    """Mutable context that flows through pipeline stages."""

    request: ExecutionRequest
    validated: ValidatedInput | None = None
    generated: GeneratedFiles | None = None
    compiled: CompiledBinary | None = None
    execution: ExecutionOutput | None = None
    coverage: RawCoverage | None = None
    baseline: RawCoverage | None = None
    tmp_dir: Path | None = None


class PipelineStage(ABC, Generic[InputT, OutputT]):
    """Abstract base class for pipeline stages."""

    @property
    @abstractmethod
    def stage_name(self) -> str:
        """Unique identifier for this stage (e.g., 's1_validate')."""
        ...

    @abstractmethod
    def run(self, ctx: PipelineContext) -> StageResult[OutputT]:
        """Execute this stage with the given context."""
        ...


class TestCaseExecutor:
    """Protocol for test case executors (drop-in replacement for AkaUTExecutor)."""

    def execute(
        self,
        absolute_path: str,
        test_body: str,
        test_name: str | None = None,
    ) -> GTestExecuteResult:
        """Compile, run, and measure coverage for one test body."""
        ...
