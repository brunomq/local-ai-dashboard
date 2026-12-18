"""Guard behaviour test entry point.

Runs the synthetic guard/SSE-once tests from tests/test_guard.py without
loading any private configuration and without touching real services.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TESTS = ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


def main() -> int:
    suite = unittest.TestLoader().discover(str(TESTS), pattern="test_guard.py")
    if suite.countTestCases() == 0:
        print("no guard tests discovered", file=sys.stderr)
        return 1
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        print("ALL GUARD TESTS PASSED")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
