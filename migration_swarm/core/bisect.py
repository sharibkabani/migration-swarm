"""Adaptive group testing for the judge: which candidate units make the test suite worse than the baseline."""

from __future__ import annotations

from typing import Callable

from migration_swarm.core.testresults import TestResult

EXHAUSTED = "bisection budget exhausted"


def bisect(testable: list[str], run_with: Callable[[list[str]], TestResult], baseline: TestResult,
           max_runs: int) -> tuple[list[str], list[str], dict[str, TestResult], int]:
    """Run the tests with all candidates; on a regression split the group and recurse, so one bad unit costs about
    log2(n) extra runs. Returns (good, bad, last result of each bad unit, runs). Past max_runs, the rest is bad."""
    good: list[str] = []
    bad: list[str] = []
    last: dict[str, TestResult] = {}
    runs = 0

    def search(group: list[str]) -> None:
        nonlocal runs
        if runs >= max_runs:
            for uid in group:
                last.setdefault(uid, TestResult(ok=False, tail=EXHAUSTED))
            bad.extend(group)
            return
        runs += 1
        r = run_with(good + group)
        if r.no_worse_than(baseline):
            good.extend(group)
        elif len(group) == 1:
            last[group[0]] = r
            bad.extend(group)
        else:
            mid = len(group) // 2
            search(group[:mid])
            search(group[mid:])

    if testable:
        search(testable)
    return good, bad, last, runs
