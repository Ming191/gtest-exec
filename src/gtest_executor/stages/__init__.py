"""Pipeline stages — imported in order by pipeline.py."""
from gtest_executor.stages.s1_validate import S1_ValidateInput
from gtest_executor.stages.s2_generate import S2_GenerateTestFile
from gtest_executor.stages.s3_compile import S3_Compile
from gtest_executor.stages.s4_execute import S4_Execute
from gtest_executor.stages.s5_coverage import S5_ParseCoverage
from gtest_executor.stages.s6_map import S6_MapResult

__all__ = [
    "S1_ValidateInput",
    "S2_GenerateTestFile",
    "S3_Compile",
    "S4_Execute",
    "S5_ParseCoverage",
    "S6_MapResult",
]
