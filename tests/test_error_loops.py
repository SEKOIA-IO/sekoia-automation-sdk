"""Connectors retrying a permanent error in a loop: log grouping, pauses, stop."""

import asyncio
import datetime
import logging
import time
from datetime import UTC, timedelta
from unittest.mock import patch

import pytest
import sentry_sdk
import sentry_sdk.transport
from cachetools import TTLCache
from sentry_sdk.integrations.logging import LoggingIntegration

from sekoia_automation.asset_connector.mixin import AssetConnectorBase
from sekoia_automation.connector import Connector
from sekoia_automation.trigger import Trigger, normalize_log_message


class DummyTrigger(Trigger):
    def run(self):  # pragma: no cover
        pass


class LoopingConnector(Connector):
    """A connector whose module catches its own errors, as most modules do."""

    def run(self):  # pragma: no cover
        pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(UTC).replace(tzinfo=None)


def _raise(exception: Exception) -> Exception:
    try:
        raise exception
    except Exception as e:
        return e


@pytest.fixture
def connector(mocked_trigger_logs):
    with patch("sentry_sdk.set_tag"):
        connector = LoopingConnector()
        connector.LOGS_MAX_BATCH_SIZE = 0
        # Errors are logged back to back in these tests
        connector.ERROR_COUNT_MIN_INTERVAL = 0
        yield connector
        connector.stop()


def test_normalize_log_message():
    assert (
        normalize_log_message(
            "Skipping user fc62d806-779f-4d1c-94a3-f93152ac6311: Error 403"
        )
        == "Skipping user <uuid>: Error 403"
    )
    assert (
        normalize_log_message("Client id f789115340f149fe8d393628c2337977 not found")
        == "Client id <hex> not found"
    )
    assert (
        normalize_log_message("Fetch from 2026-11-06T09:13:44.410934Z, lag 86225 s")
        == "Fetch from <date>, lag <n> s"
    )
    # Short numbers tell HTTP statuses apart
    assert normalize_log_message("HTTP 401 on attempt 2") == "HTTP 401 on attempt 2"


def test_different_http_statuses_are_not_grouped(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    trigger.log("Request failed with HTTP 401", "error")
    trigger.log("Request failed with HTTP 503", "error")

    assert mocked_trigger_logs.call_count == 2


def test_errors_differing_by_identifiers_are_rate_limited(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    trigger.log("Skipping user fc62d806-779f-4d1c-94a3-f93152ac6311: 403", "error")
    trigger.log("Skipping user 53d00e4a-1d4e-4d6e-b677-151b8d040691: 403", "error")
    trigger.log("Skipping user 7c6df950-d0c5-4f84-961f-30f21efff731: 403", "error")

    assert mocked_trigger_logs.call_count == 1

    # Once the period is over, the next one tells how many were left out
    trigger._rate_limited_logs.clear()
    trigger.log("Skipping user 8eb0f792-e391-49e7-8af5-8dffb39e7d8f: 403", "error")
    message = mocked_trigger_logs.last_request.json()["logs"][0]["message"]
    assert message.endswith("(2 similar messages suppressed)")


def test_info_messages_are_not_grouped(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    trigger.log("Successfully posted 100 assets", "info")
    trigger.log("Successfully posted 76 assets", "info")

    assert mocked_trigger_logs.call_count == 2


def test_repeated_exception_logged_once_with_traceback(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    with (
        patch("sentry_sdk.capture_exception") as capture,
        patch.object(trigger._logger, "exception") as with_traceback,
        patch.object(trigger._logger, "error") as one_line,
    ):
        for request_id in ("a1b2c3d4e5f6a7b8c9d0", "0f9e8d7c6b5a4f3e2d1c"):
            trigger.log_exception(_raise(ValueError(f"Invalid token {request_id}")))

    assert capture.call_count == 1
    assert with_traceback.call_count == 1
    assert one_line.call_count == 1
    assert "traceback already logged" in one_line.call_args[0][0]


def test_same_exception_from_another_place_keeps_its_traceback(mocked_trigger_logs):
    trigger = DummyTrigger()

    def elsewhere(exception):
        try:
            raise exception
        except Exception as e:
            return e

    with (
        patch("sentry_sdk.capture_exception") as capture,
        patch.object(trigger._logger, "exception") as with_traceback,
    ):
        trigger.log_exception(_raise(ValueError("Invalid token")))
        trigger.log_exception(elsewhere(ValueError("Invalid token")))

    assert capture.call_count == 2
    assert with_traceback.call_count == 2


def test_triggers_are_not_paused_by_default(mocked_trigger_logs):
    trigger = DummyTrigger()
    with patch.object(trigger._stop_event, "wait") as wait:
        for _ in range(30):
            trigger.log_exception(_raise(ValueError("boom")))

    wait.assert_not_called()


def test_connector_failing_in_a_loop_is_paused(connector):
    with patch.object(connector._stop_event, "wait") as wait:
        for _ in range(connector.ERROR_THROTTLE_THRESHOLD):
            connector.log_exception(_raise(ValueError("Client id not found")))
        wait.assert_not_called()

        for _ in range(12):
            connector.log_exception(_raise(ValueError("Client id not found")))

    waits = [call.args[0] for call in wait.call_args_list]
    assert len(waits) == 12
    # Doubling, with jitter, up to the maximum
    assert 0.8 <= waits[0] <= 1
    assert 1.6 <= waits[1] <= 2
    assert waits[-1] <= connector.ERROR_THROTTLE_MAX_WAIT
    assert waits[-1] >= 0.8 * connector.ERROR_THROTTLE_MAX_WAIT


def test_events_reset_the_error_streak(connector, mocked_trigger_logs):
    mocked_trigger_logs.post(
        "https://intake.sekoia.io/batch", json={"event_ids": ["1"]}
    )
    with patch.object(
        Connector,
        "intake_url",
        new_callable=lambda: property(lambda _: "https://intake.sekoia.io"),
    ):
        connector.configuration = {"intake_key": "key"}
        with patch.object(connector._stop_event, "wait") as wait:
            for _ in range(connector.ERROR_THROTTLE_THRESHOLD):
                connector.log_exception(_raise(ValueError("boom")))
            connector.push_events_to_intakes(["event"])
            connector.log_exception(_raise(ValueError("boom")))

    assert connector._error_count == 1
    wait.assert_not_called()


def test_burst_of_errors_within_a_cycle_is_not_a_loop(mocked_trigger_logs):
    with patch("sentry_sdk.set_tag"):
        connector = LoopingConnector()
    with patch.object(connector._stop_event, "wait") as wait:
        # 99 users skipped in a few seconds, as in one asset fetch cycle
        for _ in range(99):
            connector.log_exception(_raise(ValueError("Error fetching user MFA")))

    assert connector._error_count == 1
    wait.assert_not_called()
    connector.stop()


def test_errors_far_apart_are_not_a_streak(connector):
    with patch.object(connector._stop_event, "wait") as wait:
        for _ in range(connector.ERROR_THROTTLE_THRESHOLD * 2):
            connector._last_error_time = _now() - timedelta(hours=1)
            connector.log_exception(_raise(ValueError("Service unavailable")))

    assert connector._error_count == 1
    wait.assert_not_called()


def test_internal_errors_do_not_count(connector):
    for _ in range(connector.ERROR_THROTTLE_THRESHOLD * 2):
        connector.log_exception(_raise(ValueError("intake down")), throttle=False)

    assert connector._error_count == 0


def test_connector_failing_for_long_sends_a_critical_log(connector):
    connector._startup_time = _now() - timedelta(hours=2)
    connector._last_events_time = _now() - timedelta(hours=2)

    with patch.object(connector._stop_event, "wait"):
        for _ in range(5):
            connector.log_exception(_raise(ValueError("Client id not found")))

    assert connector._critical_log_sent is True


def test_connector_just_started_does_not_send_a_critical_log(connector):
    with patch.object(connector._stop_event, "wait"):
        for _ in range(20):
            connector.log_exception(_raise(ValueError("Client id not found")))

    assert connector._critical_log_sent is False


def test_trigger_does_not_send_a_critical_log_for_logged_errors(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.ERROR_COUNT_MIN_INTERVAL = 0  # count every error
    trigger._startup_time = _now() - timedelta(hours=2)
    trigger._last_events_time = _now() - timedelta(hours=2)

    for _ in range(20):
        trigger.log_exception(_raise(ValueError("boom")))

    # Ordinary triggers don't count logged errors at all: an exception raised
    # out of `run` later on starts from zero, as before
    assert trigger._error_count == 0
    assert trigger._critical_log_sent is False


def test_connector_about_to_be_stopped_waits_the_longest(connector):
    connector._error_count = connector.ERROR_THROTTLE_THRESHOLD
    connector._critical_log_sent = True
    with patch.object(connector._stop_event, "wait") as wait:
        connector.log_exception(_raise(ValueError("Client id not found")))

    assert wait.call_args.args[0] >= 0.8 * connector.ERROR_THROTTLE_MAX_WAIT


@pytest.mark.asyncio
async def test_errors_logged_from_an_event_loop_never_block_it(connector):
    connector._error_count = connector.ERROR_THROTTLE_THRESHOLD
    with patch.object(connector._stop_event, "wait") as blocking_wait:
        connector.log_exception(_raise(ValueError("Client id not found")))

    blocking_wait.assert_not_called()
    assert connector._pause_until is not None

    with patch.object(connector, "async_wait") as async_wait:
        await connector.async_wait_after_errors()
    async_wait.assert_awaited_once()
    assert 0 < async_wait.call_args.args[0] <= 1
    assert connector._pause_until is None

    # Nothing decided: nothing to wait for
    with patch.object(connector, "async_wait") as async_wait:
        await connector.async_wait_after_errors()
    async_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_wait_returns_when_stopped(connector):
    connector._stop_event.set()
    started = time.monotonic()
    await connector.async_wait(30)
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_async_wait_waits(connector):
    with patch("asyncio.sleep", wraps=asyncio.sleep) as sleep:
        await connector.async_wait(0.05)
    assert sleep.await_count >= 1


class _Assets(AssetConnectorBase):
    def run(self):  # pragma: no cover
        pass

    def get_mapped_fields(self) -> dict[str, str]:  # pragma: no cover
        return {}


@pytest.mark.parametrize(
    ("last_cycle", "expected"),
    [
        (None, 0.0),
        ((0, 10.0), 0.0),  # nothing fetched: the cycle already waited
        ((176, 20.0), 40.0),
        ((176, 90.0), 0.0),  # the cycle lasted longer than the frequency
    ],
)
def test_rest_of_frequency(last_cycle, expected):
    with patch.object(
        _Assets, "frequency", new_callable=lambda: property(lambda _: 60)
    ):
        connector = _Assets()
        connector._last_cycle = last_cycle
        assert connector._rest_of_frequency() == expected
        # Only once per cycle
        assert connector._rest_of_frequency() == 0.0


def test_traceback_window_starts_with_the_last_full_report(mocked_trigger_logs):
    trigger = DummyTrigger()
    clock = [0.0]
    trigger._logged_tracebacks = TTLCache(
        1024, trigger.TRACEBACK_DEDUP_TTL, timer=lambda: clock[0]
    )
    exception = _raise(ValueError("Invalid token"))
    with (
        patch("sentry_sdk.capture_exception") as capture,
        patch.object(trigger._logger, "exception"),
        patch.object(trigger._logger, "error"),
    ):
        for clock[0] in (0, 300, 590, 601):
            trigger.log_exception(exception)

    # Repeats every few minutes don't push the window back: a new full report
    # comes 10 minutes after the previous one
    assert capture.call_count == 2


def test_signature_keeps_the_line_number_of_the_origin():
    def at_line(lineno: int) -> Exception:
        code = compile(
            "\n" * (lineno - 1) + "raise ValueError('boom')", "mod.py", "exec"
        )
        try:
            exec(code)
        except Exception as e:
            return e
        raise AssertionError  # pragma: no cover

    first = Trigger._exception_signature(at_line(1200), "Failed")
    second = Trigger._exception_signature(at_line(1300), "Failed")
    assert "mod.py:1200" in first
    assert first != second


def test_events_cancel_a_scheduled_pause(connector):
    connector._pause_until = time.monotonic() + 300
    connector.reset_error_count()
    assert connector._pause_until is None


def test_repeated_exception_sends_one_sentry_event(mocked_trigger_logs):
    """Including through Sentry's logging integration, which reports error logs."""
    events: list = []

    class Transport(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope):
            for item in envelope.items:
                if item.type != "event":
                    continue
                # Other tests may leave threads reporting errors meanwhile: keep
                # the events about this exception, not their breadcrumbs
                event = item.payload.json
                values = event.get("exception", {}).get("values", [])
                logentry = (event.get("logentry") or {}).get("message", "")
                if "Invalid token" in f"{values} {logentry} {event.get('message')}":
                    events.append(item)

    # Error logs become events by default with sentry-sdk 2.x (event_level=ERROR)
    sentry_sdk.init(
        dsn="https://key@sentry.invalid/1",
        transport=Transport,
        integrations=[LoggingIntegration(event_level=logging.ERROR)],
    )
    try:
        trigger = DummyTrigger()
        exception = _raise(ValueError("Invalid token"))
        for _ in range(3):
            trigger.log_exception(exception)
        sentry_sdk.flush()
    finally:
        sentry_sdk.init()

    assert len(events) == 1
