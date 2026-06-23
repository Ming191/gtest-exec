"""Shared constants for gtest-executor."""

# Exit code emitted by our harness on uncaught exception (see templates)
HARNESS_EXCEPTION_EXIT = 2

# Signals that indicate a hard crash (not a logic failure)
CRASH_SIGNALS = frozenset({
    "SIGSEGV",
    "SIGABRT",
    "SIGFPE",
    "SIGBUS",
    "SIGILL",
})
