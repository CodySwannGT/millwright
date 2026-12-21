"""Expose the offline release checks to the installed builder's isolated unittest driver."""

from pathlib import Path
import sys


def load_tests(loader, tests, pattern):
    # Discover from the checkout root so the fault arm can instrument the production
    # module in scripts/. Reuse the same assertions as the installed acceptance suite.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
    try:
        from test_promotion import GitHubEvidence
    finally:
        sys.path.pop(0)
    for name in ("test_trusted_run", "test_merge_identity"):
        tests.addTest(GitHubEvidence(name))
    return tests
