"""The per-run failure budget in report_usage (Design-001, "Resilience")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime

import pytest

from usage_reporter.core.model import Group, ReportOutcome, Transfer, UsageRecord
from usage_reporter.core.report import RecordError, TooManyFailuresError, report_usage

DAY = date(2026, 11, 22)


class Source:
    """One transfer per account on DAY, so one record per account."""

    def __init__(self, accounts: int) -> None:
        self._accounts = accounts

    def finished_transfers(self, start: datetime, end: datetime) -> Iterator[Transfer]:
        for n in range(self._accounts):
            yield Transfer(f"r{n}", f"acc{n}", 100, datetime(2026, 11, 22, 12, tzinfo=UTC))


class OneUseCasePerAccount:
    def resolve(self, account: str) -> Group | None:
        return Group("RI-SCALE_ENES", account)  # one use case per account


class Sink:
    """Fails where the script says so, in call order."""

    def __init__(self, *fails: bool) -> None:
        self._fails = iter(fails)

    def report(self, record: UsageRecord) -> ReportOutcome:
        if next(self._fails):
            raise RecordError("400")
        return ReportOutcome.CREATED


def test_aborts_once_the_budget_is_spent() -> None:
    with pytest.raises(TooManyFailuresError, match="3 records in a row failed"):
        report_usage(Source(4), OneUseCasePerAccount(), Sink(True, True, True, False), [DAY], 3)


def test_a_success_resets_the_count() -> None:
    summary = report_usage(
        Source(4), OneUseCasePerAccount(), Sink(True, False, True, False), [DAY], 2
    )
    assert len(summary.failed) == 2
    assert summary.exit_code == 3


def test_without_a_budget_every_record_is_tried() -> None:
    summary = report_usage(Source(3), OneUseCasePerAccount(), Sink(True, True, True), [DAY])
    assert len(summary.failed) == 3
