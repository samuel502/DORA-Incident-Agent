"""Hypothesis settings for the stress tests (block 7 step e, docs/block-7-plan.md).

- derandomize: a fixed seed, so every run (on Sam's machine and in CI) tries the same inputs. A failure can always
  be repeated, and CI never turns red because of an input it happened to pick that day.
- database=None: Hypothesis keeps no .hypothesis folder in the repo.
- deadline=None: no time limit per example, because CI machines are slower on some days. The total time of each
  test is kept small by its own max_examples instead.
"""

import pytest
from hypothesis import HealthCheck, settings


def pytest_collection_modifyitems(items):
    """Hypothesis notes when its own description of a nested input is long (a speed note, not a problem with the
    code under test). Silenced for this folder only, so real warnings still show."""
    for item in items:
        if "tests/stress/" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.filterwarnings("ignore:Generating overly large repr"))

settings.register_profile(
    "stress",
    derandomize=True,
    database=None,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("stress")
