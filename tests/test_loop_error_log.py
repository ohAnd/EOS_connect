"""
A failing control loop logs its error once in full, not every second.

The loop runs every second and now survives any error. An error that lasts - the GX
offline, a register refused - would otherwise put a full traceback into the log every
second until someone notices.
"""

import logging

import pytest

from src.loop_error_log import LoopErrorLog


class Clock:
    """A clock the test moves by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def errors(clock):
    return LoopErrorLog(
        logging.getLogger("test.loop"),
        "[TEST]",
        "control loop",
        repeat_interval_s=600,
        clock=clock,
    )


def _fail(errors, error):
    try:
        raise error
    except RuntimeError as exc:
        errors.failed(exc)


def _records(caplog):
    return [(r.levelno, r.getMessage(), r.exc_info is not None) for r in caplog.records]


def test_the_first_failure_is_logged_with_its_traceback(errors, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        _fail(errors, RuntimeError("Write failed"))
    assert _records(caplog) == [
        (
            logging.ERROR,
            "[TEST] Unexpected error while running control loop - continuing",
            True,
        )
    ]


def test_the_same_failure_again_stays_quiet(errors, clock, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        for _ in range(300):
            _fail(errors, RuntimeError("Write failed"))
            clock.now += 1
    assert len(caplog.records) == 1


def test_a_lasting_failure_is_recalled_every_ten_minutes(errors, clock, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        for _ in range(601):
            _fail(errors, RuntimeError("Write failed"))
            clock.now += 1
    assert _records(caplog)[1:] == [
        (
            logging.ERROR,
            "[TEST] Control loop still failing after 601 passes: RuntimeError: Write failed",
            False,
        )
    ]


def test_a_different_failure_gets_its_own_traceback(errors, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        _fail(errors, RuntimeError("Write failed"))
        _fail(errors, RuntimeError("Read error"))
    assert [has_traceback for _, _, has_traceback in _records(caplog)] == [True, True]


def test_recovery_is_logged_once(errors, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        errors.succeeded()
        _fail(errors, RuntimeError("Write failed"))
        _fail(errors, RuntimeError("Write failed"))
        errors.succeeded()
        errors.succeeded()
    assert _records(caplog)[1:] == [
        (
            logging.INFO,
            "[TEST] Control loop running again after 2 failed pass(es)",
            False,
        )
    ]


def test_after_recovery_the_same_failure_is_logged_in_full_again(errors, caplog):
    with caplog.at_level(logging.INFO, logger="test.loop"):
        _fail(errors, RuntimeError("Write failed"))
        errors.succeeded()
        _fail(errors, RuntimeError("Write failed"))
    assert [has_traceback for _, _, has_traceback in _records(caplog)] == [
        True,
        False,
        True,
    ]


def test_the_messages_name_the_loop(clock, caplog):
    errors = LoopErrorLog(
        logging.getLogger("test.loop"),
        "[TEST]",
        "optimization loop",
        repeat_interval_s=0,
        clock=clock,
    )
    with caplog.at_level(logging.INFO, logger="test.loop"):
        _fail(errors, RuntimeError("boom"))
        _fail(errors, RuntimeError("boom"))
        errors.succeeded()
    assert [message for _, message, _ in _records(caplog)] == [
        "[TEST] Unexpected error while running optimization loop - continuing",
        "[TEST] Optimization loop still failing after 2 passes: RuntimeError: boom",
        "[TEST] Optimization loop running again after 2 failed pass(es)",
    ]
