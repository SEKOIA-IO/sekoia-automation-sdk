"""Logs are sent to the API in the background, whatever the state of that API."""

import asyncio
import signal
import subprocess
import sys
import textwrap
import threading
import time
from unittest.mock import Mock, patch

import pytest
import requests
from tenacity import wait_none

from sekoia_automation.aio.connector import AsyncConnector
from sekoia_automation.connector import Connector
from sekoia_automation.trigger import Trigger

# Limit of the waits that must end at once: only reached when a test fails
TIMEOUT = 10


class LogsAPI:
    """Logs API that can hang (until released) or fail."""

    def __init__(self, mock):
        self.requests: list[list[str]] = []
        self.called = threading.Event()
        self.up = threading.Event()
        self.up.set()
        self.failing = False
        self.concurrent = 0
        self.max_concurrent = 0
        mock.post("http://sekoia-playbooks/logs", text=self._answer)

    def _answer(self, request, context):
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            messages = [log["message"] for log in request.json()["logs"]]
            self.called.set()
            assert self.up.wait(TIMEOUT)
            if self.failing:
                context.status_code = 503
            else:
                self.requests.append(messages)
            return ""
        finally:
            self.concurrent -= 1

    @property
    def messages(self) -> list[str]:
        return [message for request in self.requests for message in request]


@pytest.fixture
def logs_api(mocked_trigger_logs):
    api = LogsAPI(mocked_trigger_logs)
    yield api
    api.failing = False
    api.up.set()


@pytest.fixture
def no_retry_wait():
    with patch.object(Trigger._send_logs_to_api.retry, "wait", wait_none()):
        yield


class DummyTrigger(Trigger):
    # The tests must not depend on the periodic sending
    LOGS_MAX_DELTA = 3600

    def run(self): ...


@pytest.fixture
def trigger(logs_api):
    trigger = DummyTrigger()
    yield trigger
    logs_api.failing = False
    logs_api.up.set()
    trigger.stop()


@pytest.mark.parametrize("level", ["error", "critical"])
def test_log_does_not_wait_for_hanging_api(trigger, logs_api, level):
    logs_api.up.clear()

    # Would wait for the end of the request if it was sent in this thread
    trigger.log("first", level)
    assert logs_api.called.wait(TIMEOUT)
    trigger.log("second", level)
    assert logs_api.messages == []

    logs_api.up.set()
    assert trigger._logs_timer.flush(TIMEOUT)
    assert logs_api.requests == [["first"], ["second"]]


def test_log_does_not_raise_when_api_fails(trigger, logs_api, no_retry_wait):
    logs_api.failing = True
    trigger.log("message", "error")
    assert trigger._logs_timer.flush(TIMEOUT)
    assert [log["message"] for log in trigger._logs] == ["message"]


def test_event_loop_runs_while_api_hangs(storage, logs_api):
    ticks = 0

    class DummyAsyncConnector(AsyncConnector):
        async def async_next_run(self):
            nonlocal ticks
            logs_api.up.clear()
            self.log("message", "error")
            assert await asyncio.to_thread(logs_api.called.wait, TIMEOUT)
            for _ in range(5):
                await asyncio.sleep(0)
                ticks += 1
            # The request is still in progress
            assert logs_api.messages == []
            self.stop()

    connector = DummyAsyncConnector(data_path=storage)
    asyncio.run(connector.async_run())

    assert ticks == 5
    logs_api.up.set()
    assert connector._logs_timer.flush(TIMEOUT)
    assert logs_api.messages == ["message"]


def test_info_logs_wait_for_a_full_batch(trigger, logs_api):
    trigger.LOGS_MAX_BATCH_SIZE = 3
    trigger._logs_timer.start()
    trigger.log("0", "info")
    trigger.log("1", "info")
    assert not logs_api.called.is_set()
    trigger.log("2", "info")
    assert logs_api.called.wait(TIMEOUT)
    assert trigger._logs_timer.flush(TIMEOUT)
    assert logs_api.requests == [["0", "1", "2"]]


def test_sending_resumes_after_an_outage(logs_api, no_retry_wait):
    class FastTrigger(DummyTrigger):
        LOGS_MAX_DELTA = 0.01

    trigger = FastTrigger()
    logs_api.failing = True
    failed = threading.Event()
    recovered = threading.Event()
    send = trigger._send_logs_to_api

    def send_logs():
        try:
            send()
        except requests.HTTPError:
            failed.set()
            raise
        if logs_api.messages:
            recovered.set()

    trigger._send_logs_to_api = send_logs
    trigger._logs_timer.start()
    try:
        trigger.log("during", "info")
        # All the retries failed
        assert failed.wait(TIMEOUT)
        logs_api.failing = False
        # The periodic sending goes on, without any other log
        assert recovered.wait(TIMEOUT)
        assert logs_api.messages == ["during"]
    finally:
        trigger.stop()


def test_order_is_kept_after_a_failure(trigger, logs_api, no_retry_wait):
    logs_api.up.clear()
    logs_api.failing = True
    trigger.log("0", "info")
    trigger.log("1", "error")
    assert logs_api.called.wait(TIMEOUT)
    # Added while the first ones are being sent
    trigger.log("2", "info")
    trigger.log("3", "error")
    logs_api.up.set()
    assert trigger._logs_timer.flush(TIMEOUT)

    logs_api.failing = False
    assert trigger._logs_timer.flush(TIMEOUT)
    assert logs_api.messages == ["0", "1", "2", "3"]


def test_oldest_logs_are_dropped_and_reported(trigger, logs_api, no_retry_wait):
    trigger._LOGS_MAX_QUEUE_SIZE = 3
    logs_api.failing = True
    for i in range(5):
        trigger.log(str(i), "info")
    assert trigger._logs_timer.flush(TIMEOUT)
    assert [log["message"] for log in trigger._logs] == ["2", "3", "4"]

    logs_api.failing = False
    assert trigger._logs_timer.flush(TIMEOUT)
    trigger.log("5", "error")
    assert trigger._logs_timer.flush(TIMEOUT)
    notice = "2 older logs were dropped because they could not be sent"
    # Reported only once
    assert logs_api.requests == [[notice, "2", "3", "4"], ["5"]]


def test_logs_put_back_do_not_exceed_the_limit(trigger, logs_api, no_retry_wait):
    trigger._LOGS_MAX_QUEUE_SIZE = 3
    logs_api.up.clear()
    logs_api.failing = True
    for i in range(3):
        trigger.log(str(i), "info")
    trigger._logs_timer.wake()
    assert logs_api.called.wait(TIMEOUT)
    trigger.log("3", "info")
    trigger.log("4", "info")
    logs_api.up.set()
    assert trigger._logs_timer.flush(TIMEOUT)
    assert [log["message"] for log in trigger._logs] == ["2", "3", "4"]
    assert trigger._logs_dropped == 2


def test_critical_log_is_never_dropped(trigger, logs_api, no_retry_wait):
    """It is only sent once, and the platform relies on it to stop the trigger"""
    trigger._LOGS_MAX_QUEUE_SIZE = 3
    logs_api.failing = True
    trigger.log("0", "info")
    trigger.log("critical", "critical")
    for i in range(1, 5):
        trigger.log(str(i), "info")
    assert trigger._logs_timer.flush(TIMEOUT)

    assert [log["message"] for log in trigger._logs] == ["critical", "3", "4"]
    assert trigger._logs_dropped == 3


def test_each_log_is_kept_or_counted_as_dropped_with_many_threads(
    trigger, logs_api, no_retry_wait
):
    trigger._LOGS_MAX_QUEUE_SIZE = 20
    trigger._rate_limited_logs = {}
    # Many logs are added while the first request hangs
    logs_api.up.clear()
    trigger.log("first", "error")
    assert logs_api.called.wait(TIMEOUT)

    def log(name):
        for i in range(500):
            trigger.log(f"{name}-{i}", "info")

    threads = [threading.Thread(target=log, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    logs_api.failing = True
    logs_api.up.set()
    assert trigger._logs_timer.flush(TIMEOUT)
    assert len(trigger._logs) == 20
    # With the first one
    assert trigger._logs_dropped == 8 * 500 + 1 - 20


def test_signal_handler_logging_while_a_batch_is_taken(trigger, logs_api):
    """The handler interrupts the thread that sends the logs, with a full queue"""
    trigger._LOGS_MAX_QUEUE_SIZE = 3

    class InterruptedLogs(list):
        """Run the handler once, between two operations on the queue"""

        interrupted = False

        def interrupt(self):
            if not self.interrupted:
                self.interrupted = True
                trigger.log("from the handler", "info")

        def __getitem__(self, key):
            item = super().__getitem__(key)
            self.interrupt()
            return item

        def pop(self, *args):
            item = super().pop(*args)
            self.interrupt()
            return item

    trigger._logs = InterruptedLogs()
    for i in range(3):
        trigger.log(str(i), "info")
    trigger._logs_timer = Mock()
    trigger._send_logs_to_api()
    trigger._send_logs_to_api()

    assert trigger._logs.interrupted
    assert logs_api.messages == ["0", "1", "2", "from the handler"]


@pytest.mark.parametrize("remaining, expected", [(4, 4), (60, 30)])
def test_request_timeout_fits_in_the_time_left(trigger, logs_api, remaining, expected):
    with (
        patch.object(trigger, "_logs_flush_remaining_time", return_value=remaining),
        patch.object(trigger._api_session, "post") as post,
    ):
        trigger._logs_flushing.set()
        trigger.log("message", "info")
        trigger._send_logs_to_api()

    assert post.call_args.kwargs["timeout"] == expected


def test_no_request_once_the_time_left_is_over(trigger, logs_api):
    trigger._logs_flushing.set()
    trigger._logs_flush_deadline = time.monotonic() - 1
    trigger.log("message", "info")

    with pytest.raises(requests.Timeout):
        trigger._send_logs_to_api()

    assert not logs_api.called.is_set()
    assert [log["message"] for log in trigger._logs] == ["message"]


def test_no_log_lost_nor_sent_twice_with_many_threads(trigger, logs_api):
    trigger._LOGS_MAX_QUEUE_SIZE = 10_000
    # The cache of the rate limit is not what is tested here
    trigger._rate_limited_logs = {}

    def log(name):
        for i in range(200):
            trigger.log(f"{name}-{i}", "error" if i % 10 == 0 else "info")

    threads = [threading.Thread(target=log, args=(n,)) for n in range(5)]
    for thread in threads:
        thread.start()
    # Modules also send the logs themselves
    trigger._send_logs_to_api()
    for thread in threads:
        thread.join()
    assert trigger._logs_timer.flush(TIMEOUT)

    messages = logs_api.messages
    assert len(messages) == 1000
    for n in range(5):
        sent = [m for m in messages if m.startswith(f"{n}-")]
        assert sent == [f"{n}-{i}" for i in range(200)]
    assert logs_api.max_concurrent == 1


def test_direct_call_waits_for_the_request_in_progress(trigger, logs_api):
    """Actions that use a connector call it to send its logs before they end."""
    logs_api.up.clear()
    trigger.log("message", "error")
    assert logs_api.called.wait(TIMEOUT)
    caller = threading.Thread(target=trigger._send_logs_to_api, daemon=True)
    caller.start()
    caller.join(0.05)
    assert caller.is_alive()
    logs_api.up.set()
    caller.join(TIMEOUT)
    assert logs_api.requests == [["message"]]


def test_direct_call_raises_when_api_fails(trigger, logs_api, no_retry_wait):
    logs_api.failing = True
    trigger.log("message", "info")
    with pytest.raises(requests.HTTPError):
        trigger._send_logs_to_api()


def test_log_after_stop_is_sent(trigger, logs_api):
    trigger._logs_timer.start()
    trigger.stop()
    trigger.log("message", "error")
    assert logs_api.called.wait(TIMEOUT)


def execute(trigger):
    with (
        patch.object(Trigger, "_get_secrets_from_server", return_value=({}, {})),
        patch.object(Trigger, "_ensure_data_path_set"),
        patch("sekoia_automation.module.Module.set_secrets"),
    ):
        trigger.execute()


class LogAndStopTrigger(DummyTrigger):
    def run(self):
        self.log("before", "info")
        self.stop()
        self.log("after", "info")


def test_execute_sends_the_last_logs(logs_api):
    execute(LogAndStopTrigger())
    assert logs_api.messages == ["before", "after"]


def test_execute_sends_the_logs_of_a_failed_startup(trigger, logs_api):
    def fail():
        trigger.log("Access denied to the object storage", "critical")
        raise ValueError

    with (
        patch.object(trigger, "_ensure_data_path_set", fail),
        pytest.raises(ValueError),
    ):
        trigger.execute()
    assert logs_api.messages == ["Access denied to the object storage"]


@pytest.mark.parametrize("hanging", [True, False])
def test_shutdown_is_bounded(logs_api, hanging):
    trigger = LogAndStopTrigger()
    trigger._LOGS_FLUSH_TIMEOUT = 0.2
    logs_api.failing = True
    if hanging:
        logs_api.up.clear()

    start = time.monotonic()
    execute(trigger)
    # A hanging request would last 10 seconds, and the retries 65 seconds
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("hanging", [True, False])
def test_logs_can_be_sent_after_a_shutdown_that_ran_out_of_time(logs_api, hanging):
    trigger = LogAndStopTrigger()
    trigger._LOGS_FLUSH_TIMEOUT = 0.1
    logs_api.failing = True
    if hanging:
        logs_api.up.clear()
    execute(trigger)

    logs_api.failing = False
    logs_api.up.set()
    # Ends once the last send of `execute()`, still in progress, does
    assert trigger._logs_timer.flush(TIMEOUT)
    trigger._logs_flush_deadline = 0
    trigger.log("later", "info")
    trigger._send_logs_to_api()
    assert logs_api.messages == ["before", "after", "later"]


def test_shutdown_interrupts_the_wait_before_a_retry(logs_api):
    waiting = threading.Event()

    class RetryingTrigger(DummyTrigger):
        def run(self):
            self.log("message", "error")
            assert waiting.wait(TIMEOUT)
            logs_api.failing = False
            self.stop()

    trigger = RetryingTrigger()
    logs_api.failing = True
    wait = trigger._logs_flushing.wait

    def signaled_wait(seconds):
        waiting.set()
        return wait(seconds)

    with (
        patch.object(Trigger._send_logs_to_api.retry, "wait", lambda _state: 3600),
        patch.object(trigger._logs_flushing, "wait", signaled_wait),
    ):
        execute(trigger)
    assert logs_api.messages == ["message"]


def test_stop_from_signal_handler(storage, logs_api):
    """The handler runs on the main thread, here while the logs API hangs."""

    class DummyConnector(Connector):
        def run(self): ...

    connector = DummyConnector(data_path=storage)
    logs_api.up.clear()
    connector.log("message", "error")
    assert logs_api.called.wait(TIMEOUT)

    signal.raise_signal(signal.SIGTERM)

    assert connector.running is False
    assert logs_api.messages == []
    logs_api.up.set()


def test_process_exits_while_api_hangs():
    """Neither the periodic thread nor a request in progress keep the process alive."""
    code = """
        import socket
        from unittest.mock import PropertyMock, patch
        from sekoia_automation.trigger import Trigger

        class DummyTrigger(Trigger):
            def run(self): ...

        server = socket.create_server(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{server.getsockname()[1]}/logs"
        with (
            patch.object(Trigger, "logs_url", url),
            patch.object(Trigger, "token", "token"),
        ):
            trigger = DummyTrigger()
            trigger._logs_timer.start()
            trigger.log("message", "error")
            server.accept()
            print("exiting")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stderr
    assert "exiting" in result.stdout
