"""Test async connector."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from posixpath import join as urljoin
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from aiohttp import (
    ClientConnectionError,
    ClientSession,
    ContentTypeError,
    InvalidURL,
    ServerDisconnectedError,
)
from aiolimiter import AsyncLimiter
from aioresponses import CallbackResult, aioresponses
from faker import Faker
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
    wait_none,
)
from yarl import URL

from sekoia_automation import exceptions
from sekoia_automation.aio.connector import (
    RUN_ERROR_BACKOFF,
    AsyncConnector,
    IntakePushError,
    is_transient_push_error,
)
from tests.utils import batch_response


def _batch_requests_count(mocked_responses: aioresponses, url: str) -> int:
    """The number of requests sent to the batch API of the intake"""
    return len(mocked_responses.requests.get(("POST", URL(url)), []))


class DummyAsyncConnector(AsyncConnector):
    trigger_activation: str | None = None

    events: list[list[str]] | None = None

    def set_events(self, events: list[list[str]]) -> None:
        self.events = events

    async def async_iterate(
        self,
    ) -> AsyncGenerator[tuple[list[str], datetime | None], None]:
        if self.events is None:
            raise RuntimeError("Events are not set")

        for event in self.events:
            yield event, None


class _UnlimitedAsyncLimiter(AsyncLimiter):
    """Lift the rate limit of the connector, of one batch per second"""

    def __init__(self, max_rate: float, time_period: float = 60) -> None:
        super().__init__(1000, time_period)


@pytest.fixture
def async_connector(storage, mocked_trigger_logs, faker: Faker, event_loop):
    # Tests pushing several batches must not wait one second between them
    with (
        patch("sentry_sdk.set_tag"),
        patch("sekoia_automation.aio.connector.AsyncLimiter", _UnlimitedAsyncLimiter),
    ):
        async_connector = DummyAsyncConnector(data_path=storage)

        async_connector.trigger_activation = "2022-03-14T11:16:14.236930Z"
        async_connector.configuration = {
            "intake_key": "",
            "intake_server": faker.uri(),
        }

        async_connector.log = Mock()
        async_connector.log_exception = Mock()
        async_connector._retry = lambda: Retrying(
            reraise=True, stop=stop_after_attempt(5), wait=wait_none()
        )

        yield async_connector

        async_connector.stop()

        # The connector only closes its aiohttp session at the end of async_run(),
        # which these tests never reach. Close it here so the garbage collector does
        # not later emit "Unclosed client session" errors that leak into other tests.
        session = async_connector._session
        if session is not None and not session.closed:
            event_loop.run_until_complete(session.close())


@pytest.mark.asyncio
async def test_async_connector_client_session(async_connector: DummyAsyncConnector):
    """
    Test async connector client_session.

    Args:
        async_connector: DummyAsyncConnector
    """
    other_instance = DummyAsyncConnector()

    assert async_connector._session is None
    assert other_instance._session is None

    async with async_connector.session() as session_1:
        async with other_instance.session() as session_2:
            assert session_1 != session_2

            assert async_connector._rate_limiter is not None and isinstance(
                async_connector._rate_limiter, AsyncLimiter
            )

            assert other_instance._rate_limiter is not None and isinstance(
                other_instance._rate_limiter, AsyncLimiter
            )


@pytest.mark.asyncio
async def test_async_connector_push_single_event(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """
    Test async connector push events.

    Args:
        async_connector: DummyAsyncConnector
        faker: Faker
    """
    events = [
        faker.json(
            data_columns={
                "Spec": "@1.0.1",
                "ID": "pyint",
                "Details": {"Name": "name", "Address": "address"},
            },
            num_rows=1,
        )
    ]

    single_event_id = faker.uuid4()

    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            request_url,
            status=200,
            payload={"received": True, "event_ids": [single_event_id]},
        )

        result = await async_connector.push_data_to_intakes(events)

        assert result == [single_event_id]


@pytest.mark.asyncio
async def test_async_connector_push_multiple_events(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """
    Test async connector push events.

    Args:
        async_connector: DummyAsyncConnector
        faker: Faker
    """
    events = [
        faker.json(
            data_columns={
                "Spec": "@1.0.1",
                "ID": "pyint",
                "Details": {"Name": "name", "Address": "address"},
            },
            num_rows=1,
        )
        for _ in range(100)
    ]

    single_event_id = faker.uuid4()

    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        for _ in range(100):
            mocked_responses.post(
                request_url,
                status=200,
                payload={"received": True, "event_ids": [single_event_id]},
            )

        result = await async_connector.push_data_to_intakes(events)

        assert result == [single_event_id for _ in range(100)]


@pytest.mark.asyncio
async def test_async_connector_raise_error(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """
    Test async connector push events.

    Args:
        async_connector: DummyAsyncConnector
        faker: Faker
    """
    events = [
        faker.json(
            data_columns={
                "Spec": "@1.0.1",
                "ID": "pyint",
                "Details": {"Name": "name", "Address": "address"},
            },
            num_rows=1,
        )
    ]

    async_connector._retry = lambda: Retrying(
        reraise=True,
        stop=stop_after_attempt(1),
    )

    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        for _ in range(2):
            mocked_responses.post(
                request_url,
                status=400,
                payload={"message_error": "custom message"},
            )

        expected_error = (
            'The intake answered HTTP 400: {"message_error": "custom message"}'
        )

        with pytest.raises(RuntimeError) as exc_info:
            await async_connector.push_data_to_intakes(events)

    assert isinstance(exc_info.value, IntakePushError)
    assert exc_info.value.args[0] == expected_error
    assert exc_info.value.status == 400


@pytest.mark.asyncio
async def test_async_connector_async_next_run(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """
    Test async connector push events.

    Args:
        async_connector: DummyAsyncConnector
        faker: Faker
    """
    single_event_id = faker.uuid4()

    # We expect 3 chunks of events
    test_events = [
        [faker.uuid4(), faker.uuid4()],
        [faker.uuid4(), faker.uuid4(), faker.uuid4()],
        [faker.uuid4(), faker.uuid4(), faker.uuid4(), faker.uuid4()],
    ]

    async_connector.set_events(test_events)

    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            request_url,
            status=200,
            payload={"received": True, "event_ids": [single_event_id]},
        )

        mocked_responses.post(
            request_url,
            status=200,
            payload={"received": True, "event_ids": [single_event_id]},
        )

        mocked_responses.post(
            request_url,
            status=200,
            payload={"received": True, "event_ids": [single_event_id]},
        )

        await async_connector.async_next_run()


@pytest.mark.parametrize(
    "base_url,expected_batchapi_url",
    [
        ("http://intake.fake.url/", "http://intake.fake.url/batch"),
        ("http://fake.url/intake/", "http://fake.url/intake/batch"),
        ("http://fake.url/intake", "http://fake.url/intake/batch"),
    ],
)
def test_async_connector_batchapi_url(
    storage, mocked_trigger_logs, base_url: str, expected_batchapi_url: str
):
    with patch("sentry_sdk.set_tag"):
        async_connector = DummyAsyncConnector(data_path=storage)

        async_connector.trigger_activation = "2022-03-14T11:16:14.236930Z"
        async_connector.configuration = {
            "intake_key": "",
            "intake_server": base_url,
        }

        assert async_connector._batchapi_url == expected_batchapi_url


@pytest.mark.asyncio
async def test_async_push_events_422_succeeds_on_first_attempt(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test that HTTP 422 succeeds on first attempt without retry."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(
            request_url,
            status=200,
            payload={"event_ids": ["001", "002"]},
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    # No warnings should be logged
    assert async_connector.log_exception.call_count == 0


@pytest.mark.asyncio
async def test_async_push_events_422_retries_and_succeeds_second_attempt(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test HTTP 422 retries and succeeds on 2nd attempt."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
        patch("asyncio.sleep"),
    ):
        # First attempt: 422
        mocked_responses.post(
            request_url,
            status=422,
            body="Not ready",
        )

        # Second attempt: success
        mocked_responses.post(
            request_url,
            status=200,
            payload={"event_ids": ["001", "002"]},
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    async_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: "
        "The intake answered HTTP 422: Not ready",
        level="warning",
        propagate=False,
    )


@pytest.mark.asyncio
async def test_async_push_events_422_retries_and_succeeds_third_attempt(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test HTTP 422 retries and succeeds on 3rd attempt."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
        patch("asyncio.sleep"),
    ):
        # First and second attempts: 422
        mocked_responses.post(request_url, status=422, body="Not ready")
        mocked_responses.post(request_url, status=422, body="Not ready")
        # Third attempt: success
        mocked_responses.post(
            request_url,
            status=200,
            payload={"event_ids": ["001", "002"]},
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    # Verify warnings were logged
    assert async_connector.log.call_count == 2
    async_connector.log_exception.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_422_fails_after_max_retries(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test HTTP 422 fails after 3 retries exhausted."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    async_connector.put_undelivered_events = Mock()

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
        patch("asyncio.sleep"),
    ):
        mocked_responses.post(request_url, status=422, body="Not ready", repeat=True)

        with pytest.raises(RuntimeError) as exc_info:
            await async_connector.push_data_to_intakes(events)

    # The retry policy of the fixture stops after 5 attempts
    assert exc_info.value.args[0] == "The intake answered HTTP 422: Not ready"
    assert _batch_requests_count(mocked_responses, request_url) == 5
    async_connector.log_exception.assert_not_called()
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="422", count=2
    )
    # The retry policy stopped before `intake_key_propagation_delay`: the next 422
    # are still retried
    assert async_connector._intake_key_rejected is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 413])
async def test_async_push_events_other_4xx_fails_immediately(
    async_connector: DummyAsyncConnector, faker: Faker, status_code: int
):
    """Test other 4xx errors (not 408, 422 or 429) fail immediately without retry."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    async_connector.put_undelivered_events = Mock()

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
        patch("asyncio.sleep") as mock_sleep,
    ):
        mocked_responses.post(
            request_url, status=status_code, body="Client error", repeat=True
        )

        with pytest.raises(RuntimeError) as exc_info:
            await async_connector.push_data_to_intakes(events)

    assert (
        exc_info.value.args[0]
        == f"The intake answered HTTP {status_code}: Client error"
    )
    assert _batch_requests_count(mocked_responses, request_url) == 1
    mock_sleep.assert_not_called()
    async_connector.log.assert_not_called()
    async_connector.log_exception.assert_not_called()
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason=str(status_code), count=2
    )


@pytest.mark.asyncio
async def test_async_push_events_transient_4xx_retried(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test HTTP 408 and 429 are retried until the attempts run out."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    for status_code in [408, 429]:
        async_connector.log.reset_mock()
        async_connector.log_exception.reset_mock()

        with (
            aioresponses() as mocked_responses,
            patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
            patch("asyncio.sleep"),
        ):
            for _ in range(5):
                mocked_responses.post(
                    request_url,
                    status=status_code,
                    body="Client error",
                )

            with pytest.raises(RuntimeError) as exc_info:
                await async_connector.push_data_to_intakes(events)

        assert (
            str(exc_info.value)
            == f"The intake answered HTTP {status_code}: Client error"
        )
        assert _batch_requests_count(mocked_responses, request_url) == 5
        assert async_connector.log.call_count == 5
        assert {call.kwargs["level"] for call in async_connector.log.mock_calls} == {
            "warning"
        }
        async_connector.log_exception.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_5xx_raises_exception(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Test 5xx errors raise exception to trigger standard retry."""
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    async_connector._retry = lambda: Retrying(
        reraise=True,
        stop=stop_after_attempt(1),
    )

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(
            request_url,
            status=503,
            body="Service unavailable",
        )

        with pytest.raises(RuntimeError) as exc_info:
            await async_connector.push_data_to_intakes(events)

    # Verify error message contains status code
    assert exc_info.value.args[0] == "The intake answered HTTP 503: Service unavailable"


@pytest.mark.parametrize(
    "exception,expected",
    [
        (IntakePushError("error", 408), True),
        (IntakePushError("error", 422), True),
        (IntakePushError("error", 429), True),
        (IntakePushError("error", 500), True),
        (IntakePushError("error", 503), True),
        (IntakePushError("error", 400), False),
        (IntakePushError("error", 401), False),
        (IntakePushError("error", 404), False),
        (ClientConnectionError("connection reset"), True),
        (ServerDisconnectedError(), True),
        (TimeoutError(), True),
        (InvalidURL("not a url"), False),
        (ContentTypeError(Mock(), ()), False),
        (RuntimeError("Event loop is closed"), False),
        (ValueError("bad value"), False),
    ],
)
def test_is_transient_push_error(exception: BaseException, expected: bool):
    assert is_transient_push_error(exception) is expected


async def _push(
    connector: DummyAsyncConnector, events: list[str], event_id: str
) -> tuple[list[str], ClientSession | None, AsyncLimiter | None]:
    """Push the events and return the ids, the session and the rate limiter."""
    url = urljoin(connector.configuration.intake_server, "batch")
    with aioresponses() as mocked_responses:
        mocked_responses.post(url, status=200, payload={"event_ids": [event_id]})
        result = await connector.push_data_to_intakes(events)

    return result, connector._session, connector._rate_limiter


def test_async_connector_push_after_loop_change(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """A new event loop gets a new session and a new rate limiter."""
    first_loop = asyncio.new_event_loop()
    first_session = None
    try:
        result, first_session, first_limiter = first_loop.run_until_complete(
            _push(async_connector, [faker.word()], "001")
        )
        assert result == ["001"]
        assert first_session is not None and not first_session.closed

        async def second_run() -> None:
            try:
                result, second_session, second_limiter = await _push(
                    async_connector, [faker.word()], "002"
                )
                assert result == ["002"]
                assert second_session is not None
                assert second_session is not first_session
                assert second_limiter is not first_limiter
            finally:
                await async_connector.close_session()

        # A second run of the connector on a new loop, as `asyncio.run()` does
        asyncio.run(second_run())

        assert not first_session.closed
    finally:
        if first_session is not None:
            first_loop.run_until_complete(first_session.close())
        first_loop.close()


@pytest.mark.asyncio
async def test_async_connector_push_after_session_closed(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """A closed session is replaced by a new one."""
    await _push(async_connector, [faker.word()], "001")
    first_session = async_connector._session
    assert first_session is not None
    await first_session.close()

    result, second_session, _ = await _push(async_connector, [faker.word()], "002")

    assert result == ["002"]
    assert second_session is not first_session
    assert second_session is not None and not second_session.closed


@pytest.mark.asyncio
async def test_async_connector_close_session(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """close_session() closes the session and forgets it with the rate limiter."""
    await _push(async_connector, [faker.word()], "001")
    session = async_connector._session
    assert session is not None
    assert async_connector._rate_limiter is not None

    await async_connector.close_session()

    assert session.closed
    assert async_connector._session is None
    assert async_connector._rate_limiter is None

    # Closing twice is harmless
    await async_connector.close_session()

    result, new_session, _ = await _push(async_connector, [faker.word()], "002")
    assert result == ["002"]
    assert new_session is not None and new_session is not session


def test_async_connector_close_session_of_other_loop(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """close_session() only forgets a session of another loop."""
    first_loop = asyncio.new_event_loop()
    try:
        first_loop.run_until_complete(_push(async_connector, [faker.word()], "001"))
        session = async_connector._session
        assert session is not None

        asyncio.run(async_connector.close_session())

        assert async_connector._session is None
        assert async_connector._rate_limiter is None
        assert not session.closed
    finally:
        first_loop.run_until_complete(session.close())
        first_loop.close()


@pytest.mark.asyncio
async def test_async_push_events_retry_does_not_block_the_loop(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """The wait between two attempts lets the other coroutines run."""
    async_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(3), wait=wait_fixed(0.2)
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    with (
        aioresponses() as mocked_responses,
        patch("time.sleep") as blocking_sleep,
    ):
        mocked_responses.post(request_url, status=503, body="Unavailable")
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})

        ticker_task = asyncio.create_task(ticker())
        try:
            result = await async_connector.push_data_to_intakes([faker.word()])
        finally:
            ticker_task.cancel()

    assert result == ["001"]
    blocking_sleep.assert_not_called()
    # The ticker ran during the 0.2 s wait between the two attempts
    assert ticks >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ClientConnectionError("connection reset"), TimeoutError()],
)
async def test_async_push_events_network_error_retried(
    async_connector: DummyAsyncConnector, faker: Faker, error: Exception
):
    """Network errors and timeouts are logged as warnings and retried."""
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, exception=error)
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})

        result = await async_connector.push_data_to_intakes([faker.word()])

    assert result == ["001"]
    async_connector.log_exception.assert_not_called()
    async_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: "
        f"{type(error).__name__}",
        level="warning",
        propagate=False,
    )


@pytest.mark.asyncio
async def test_async_push_events_network_error_not_sent_at_once_to_logs_api(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """The log of a network error waits for the next batch to the logs API."""
    # Use the real logging methods of Trigger
    del async_connector.log
    del async_connector.log_exception
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch.object(async_connector, "_send_logs_to_api") as send_logs,
    ):
        mocked_responses.post(request_url, exception=ClientConnectionError("reset"))
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})

        result = await async_connector.push_data_to_intakes([faker.word()])

    assert result == ["001"]
    send_logs.assert_not_called()
    assert async_connector._logs[-1]["level"] == "warning"


@pytest.mark.asyncio
async def test_async_push_events_non_transient_error_not_retried(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """An error that is not transient fails on the first attempt."""
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        for _ in range(5):
            mocked_responses.post(
                request_url, exception=RuntimeError("Event loop is closed")
            )
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})

        with pytest.raises(RuntimeError, match="Event loop is closed"):
            await async_connector.push_data_to_intakes([faker.word()])

        requests = sum(len(calls) for calls in mocked_responses.requests.values())

    assert requests == 1


@pytest.mark.asyncio
async def test_async_push_events_health_after_failed_push(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """Only a successful push refreshes the time the health check relies on."""
    async_connector.seconds_without_events = 60
    stale_time = datetime(2020, 1, 1)
    async_connector._last_events_time = stale_time
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, status=400, body="Bad request")

        with pytest.raises(IntakePushError):
            await async_connector.push_data_to_intakes([faker.word()])

    assert async_connector._last_events_time == stale_time
    assert not async_connector.is_alive()

    await _push(async_connector, [faker.word()], "001")

    assert async_connector._last_events_time > stale_time
    assert async_connector.is_alive()


def test_async_connector_rate_limiter_outside_loop(
    async_connector: DummyAsyncConnector,
):
    """The rate limiter is kept when no event loop runs."""
    limiter = async_connector.get_rate_limiter()

    assert async_connector.get_rate_limiter() is limiter


@pytest.mark.asyncio
async def test_async_push_events_cancels_other_chunks_on_failure(
    async_connector: DummyAsyncConnector,
):
    """When a chunk fails, the chunks still being retried are cancelled."""
    async_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(1000), wait=wait_fixed(0.01)
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    retried_calls = 0

    def answer(url, **kwargs) -> CallbackResult:
        nonlocal retried_calls
        if kwargs["json"]["jsons"][0].startswith("a"):
            return CallbackResult(status=400, body="Bad request")

        retried_calls += 1
        return CallbackResult(status=503, body="Unavailable")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(request_url, callback=answer, repeat=True)

        with pytest.raises(IntakePushError, match="HTTP 400"):
            await async_connector.push_data_to_intakes(["a" * 100, "b" * 100])

        calls_at_failure = retried_calls
        await asyncio.sleep(0.1)

    assert calls_at_failure >= 1
    assert retried_calls == calls_at_failure


@pytest.mark.asyncio
async def test_async_push_events_retry_stops_with_the_connector(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """A push stops retrying once the connector is stopped."""
    async_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(1000), wait=wait_none()
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    calls = 0

    def answer(url, **kwargs) -> CallbackResult:
        nonlocal calls
        calls += 1
        if calls == 3:
            async_connector._stop_event.set()
        return CallbackResult(status=503, body="Unavailable")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, callback=answer, repeat=True)

        with pytest.raises(IntakePushError, match="HTTP 503"):
            await async_connector.push_data_to_intakes([faker.word()])

    assert calls == 3


@pytest.mark.asyncio
async def test_async_push_events_without_chunk(
    async_connector: DummyAsyncConnector,
):
    """A push without any chunk to send neither calls the intake nor looks healthy."""
    stale_time = datetime(2020, 1, 1)
    async_connector._last_events_time = stale_time

    with aioresponses() as mocked_responses:
        assert await async_connector.push_data_to_intakes([]) == []

        assert not mocked_responses.requests

    assert async_connector._last_events_time == stale_time


@pytest.mark.asyncio
async def test_async_connector_run_waits_after_error(
    async_connector: DummyAsyncConnector,
):
    """A failed run is followed by a pause, even without frequency."""
    async_connector.async_next_run = AsyncMock(side_effect=RuntimeError("boom"))

    async def wait(seconds: float) -> None:
        async_connector._stop_event.set()

    with patch.object(
        async_connector, "_wait_unless_stopped", side_effect=wait
    ) as mocked_wait:
        await async_connector.async_run()

    mocked_wait.assert_awaited_once_with(RUN_ERROR_BACKOFF)
    async_connector.log_exception.assert_called_once()
    assert async_connector._session is None


@pytest.mark.asyncio
async def test_async_connector_run_does_not_wait_once_stopped(
    async_connector: DummyAsyncConnector,
):
    """A run that fails because the connector is stopped is not followed by a pause."""

    async def stop_and_fail() -> None:
        async_connector._stop_event.set()
        raise IntakePushError("The intake answered HTTP 503: Unavailable", 503)

    async_connector.async_next_run = AsyncMock(side_effect=stop_and_fail)
    async_connector.on_shutdown = AsyncMock()

    with (
        patch.object(
            DummyAsyncConnector,
            "frequency",
            new_callable=PropertyMock,
            return_value=3600,
        ),
        patch("sekoia_automation.aio.connector.asyncio.sleep") as mocked_sleep,
    ):
        await async_connector.async_run()

    mocked_sleep.assert_not_called()
    async_connector.on_shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_async_connector_wait_unless_stopped(
    async_connector: DummyAsyncConnector,
):
    """The wait ends early once the connector is stopped."""
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, async_connector._stop_event.set)

    started = loop.time()
    await async_connector._wait_unless_stopped(60)

    assert loop.time() - started < 2


@pytest.mark.asyncio
async def test_async_connector_wait_unless_stopped_full_wait(
    async_connector: DummyAsyncConnector,
):
    """Without a stop, the wait lasts the given time."""
    loop = asyncio.get_running_loop()

    started = loop.time()
    await async_connector._wait_unless_stopped(0.1)

    assert loop.time() - started >= 0.1


@pytest.mark.asyncio
async def test_async_push_events_no_attempt_after_stop_during_wait(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """A stop received during the wait between two attempts prevents the next one."""
    async_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(1000), wait=wait_fixed(60)
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    loop = asyncio.get_running_loop()
    calls = 0

    def answer(url, **kwargs) -> CallbackResult:
        nonlocal calls
        calls += 1
        loop.call_later(0.05, async_connector._stop_event.set)
        return CallbackResult(status=503, body="Unavailable")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, callback=answer, repeat=True)

        started = loop.time()
        with pytest.raises(IntakePushError, match="HTTP 503"):
            await async_connector.push_data_to_intakes([faker.word()])

    assert calls == 1
    assert loop.time() - started < 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503, 504])
async def test_async_push_events_retries_errors_that_may_not_last(
    async_connector: DummyAsyncConnector, faker: Faker, status_code: int
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(request_url, status=status_code, body="Try later")
        mocked_responses.post(
            request_url, status=200, payload={"event_ids": ["001", "002"]}
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    async_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: "
        f"The intake answered HTTP {status_code}: Try later",
        level="warning",
        propagate=False,
    )


@pytest.mark.asyncio
async def test_async_push_events_retries_connection_errors(
    async_connector: DummyAsyncConnector, faker: Faker
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(
            request_url, exception=ClientConnectionError("Connection refused")
        )
        mocked_responses.post(
            request_url, status=200, payload={"event_ids": ["001", "002"]}
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    async_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: ClientConnectionError",
        level="warning",
        propagate=False,
    )


@pytest.mark.asyncio
async def test_async_push_events_connection_errors_fail_once_retries_stop(
    async_connector: DummyAsyncConnector, faker: Faker
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    async_connector.put_undelivered_events = Mock()

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(
            request_url,
            exception=ClientConnectionError("Connection refused"),
            repeat=True,
        )

        with pytest.raises(ClientConnectionError):
            await async_connector.push_data_to_intakes(events)

    # The retry policy of the fixture stops after 5 attempts
    assert _batch_requests_count(mocked_responses, request_url) == 5
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="error", count=2
    )


@pytest.mark.asyncio
async def test_async_push_events_sleeps_without_blocking_the_event_loop(
    async_connector: DummyAsyncConnector, faker: Faker
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    async_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(2), wait=wait_fixed(5)
    )

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
        patch.object(async_connector, "_wait_unless_stopped") as mock_async_sleep,
        patch("time.sleep") as mock_sleep,
    ):
        mocked_responses.post(request_url, status=503, body="Try later")
        mocked_responses.post(
            request_url, status=200, payload={"event_ids": ["001", "002"]}
        )

        result = await async_connector.push_data_to_intakes(events)

    assert result == ["001", "002"]
    mock_async_sleep.assert_awaited_once_with(5)
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_422_not_retried_after_the_propagation_delay(
    async_connector: DummyAsyncConnector, faker: Faker
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    async_connector.intake_key_propagation_delay = 0

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(
            request_url, status=422, body="INVALID_INTAKE_KEY", repeat=True
        )

        with pytest.raises(IntakePushError):
            await async_connector.push_data_to_intakes(events)

    assert _batch_requests_count(mocked_responses, request_url) == 1
    assert async_connector._intake_key_rejected is True


@pytest.mark.asyncio
async def test_async_push_events_422_not_retried_once_the_intake_key_was_rejected(
    async_connector: DummyAsyncConnector, faker: Faker
):
    events = [faker.word() for _ in range(2)]
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    async_connector._intake_key_rejected = True

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(request_url, status=422, body="INVALID_INTAKE_KEY")
        mocked_responses.post(
            request_url, status=200, payload={"event_ids": ["001", "002"]}
        )

        # The 422 is not retried
        with pytest.raises(IntakePushError):
            await async_connector.push_data_to_intakes(events)

        # Once the intake accepts events again, the next 422 are retried again
        assert await async_connector.push_data_to_intakes(events) == ["001", "002"]

    assert async_connector._intake_key_rejected is False


@pytest.mark.asyncio
async def test_async_connector_async_next_run_counts_the_events_the_intake_accepted(
    async_connector: DummyAsyncConnector, faker: Faker
):
    async_connector.set_events([[faker.uuid4(), faker.uuid4()]])
    async_connector.put_forwarded_events = Mock()
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})

        await async_connector.async_next_run()

    async_connector.put_forwarded_events.assert_called_once_with(intake_key="", count=1)


@pytest.mark.asyncio
async def test_async_run_does_not_report_errors_of_the_intake_to_sentry(
    async_connector: DummyAsyncConnector,
):
    async def next_run():
        async_connector.stop()
        raise IntakePushError(
            "The intake answered HTTP 422: INVALID_INTAKE_KEY",
            status=422,
            body="body",
        )

    async_connector.async_next_run = next_run
    async_connector._log_intake = Mock()

    await async_connector.async_run()

    async_connector.log_exception.assert_not_called()
    async_connector._log_intake.assert_called_once_with(
        "Failed to forward events: The intake answered HTTP 422: INVALID_INTAKE_KEY",
        level="error",
        details="response: body",
    )


@pytest.mark.asyncio
async def test_async_run_reports_other_errors_to_sentry(
    async_connector: DummyAsyncConnector,
):
    error = ValueError("bug")

    async def next_run():
        async_connector.stop()
        raise error

    async_connector.async_next_run = next_run

    await async_connector.async_run()

    async_connector.log_exception.assert_called_once_with(
        error, message="Error while running connector DummyAsyncConnector"
    )


@pytest.mark.asyncio
async def test_async_next_run_counts_the_forwarded_events_when_a_next_push_fails(
    async_connector: DummyAsyncConnector, faker: Faker
):
    async_connector.set_events([[faker.uuid4()], [faker.uuid4()]])
    async_connector.put_forwarded_events = Mock()
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, status=200, payload={"event_ids": ["001"]})
        mocked_responses.post(request_url, status=400, body="Bad request")

        with pytest.raises(IntakePushError):
            await async_connector.async_next_run()

    async_connector.put_forwarded_events.assert_called_once_with(intake_key="", count=1)


def test_intake_push_error_compatibility():
    """The class released in `sekoia_automation.aio.connector` still works there."""
    assert IntakePushError is exceptions.IntakePushError

    error = IntakePushError("message", 503)

    assert isinstance(error, RuntimeError)
    assert error.status == 503
    assert str(error) == "message"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected_attempts,expected_wait",
    [
        # Definitive error: a single attempt
        (400, 1, 0),
        # The key of a new intake: retried for `intake_key_propagation_delay`
        (422, 64, 605),
        # Errors that may not last: retried for one hour
        (503, 364, 3605),
    ],
)
async def test_async_push_events_with_the_default_retry_policy(
    async_connector: DummyAsyncConnector,
    faker: Faker,
    status: int,
    expected_attempts: int,
    expected_wait: int,
):
    """Count the attempts of the default retry policy with a simulated clock."""
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    # Use the retry policy of the connector instead of the one of the fixture
    del async_connector._retry
    clock = [0.0]

    async def wait(seconds: float) -> None:
        clock[0] += seconds

    with (
        aioresponses() as mocked_responses,
        patch.object(async_connector, "_wait_unless_stopped", side_effect=wait),
        patch("time.monotonic", side_effect=lambda: clock[0]),
    ):
        mocked_responses.post(request_url, status=status, body="error", repeat=True)

        with pytest.raises(IntakePushError):
            await async_connector.push_data_to_intakes([faker.word()])

    assert _batch_requests_count(mocked_responses, request_url) == expected_attempts
    assert clock[0] == expected_wait
    assert async_connector._intake_key_rejected is (status == 422)


@pytest.mark.asyncio
async def test_async_push_events_honours_the_retry_condition_of_the_module(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """An override of `_retry()` can restrict the errors retried."""
    async_connector._retry = lambda: Retrying(
        reraise=True,
        stop=stop_after_attempt(5),
        wait=wait_none(),
        retry=retry_if_exception_type(TimeoutError),
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, status=503, body="Unavailable", repeat=True)

        with pytest.raises(IntakePushError):
            await async_connector.push_data_to_intakes([faker.word()])

    assert _batch_requests_count(mocked_responses, request_url) == 1


@pytest.mark.asyncio
async def test_async_push_events_response_not_json_not_retried(
    async_connector: DummyAsyncConnector, faker: Faker
):
    """A successful response that is not JSON is neither retried nor said to be."""
    async_connector.put_undelivered_events = Mock()
    request_url = urljoin(async_connector.configuration.intake_server, "batch")

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            request_url, status=200, body="OK", content_type="text/plain", repeat=True
        )

        with pytest.raises(ContentTypeError):
            await async_connector.push_data_to_intakes([faker.word()])

    assert _batch_requests_count(mocked_responses, request_url) == 1
    async_connector.log.assert_not_called()
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="error", count=1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("max_concurrency_tasks", [1, 1000])
async def test_async_next_run_accounts_for_each_chunk_of_a_failed_push(
    async_connector: DummyAsyncConnector, max_concurrency_tasks: int
):
    """
    When a chunk fails, the events of the chunks already accepted are forwarded, and
    the ones of the failed and cancelled chunks undelivered, each counted once.
    """
    async_connector.max_concurrency_tasks = max_concurrency_tasks
    async_connector.put_forwarded_events = Mock()
    async_connector.put_undelivered_events = Mock()
    async_connector.set_events(
        # The second batch is split in chunks of 2 events: accepted, failed, cancelled
        [["first"], ["a" * 60, "a" * 60, "b" * 60, "b" * 60, "c" * 60, "c" * 60]]
    )
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    accepted = asyncio.Event()

    async def answer(url, **kwargs) -> CallbackResult:
        events = kwargs["json"]["jsons"]
        if events[0].startswith("b"):
            await accepted.wait()
            # Let the task of the accepted chunk end
            for _ in range(10):
                await asyncio.sleep(0)
            return CallbackResult(status=400, body="Bad request")
        if events[0].startswith("c"):
            await asyncio.sleep(60)
        if events[0].startswith("a"):
            accepted.set()
        return CallbackResult(status=200, payload={"event_ids": events})

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 128),
    ):
        mocked_responses.post(request_url, callback=answer, repeat=True)

        with pytest.raises(IntakePushError, match="HTTP 400"):
            await async_connector.async_next_run()

    forwarded = [
        call.kwargs["count"] for call in async_connector.put_forwarded_events.mock_calls
    ]
    # The accepted chunk of the failed push, then the first batch
    assert forwarded == [2, 1]
    undelivered = {
        call.kwargs["reason"]: call.kwargs["count"]
        for call in async_connector.put_undelivered_events.mock_calls
    }
    assert undelivered == {"400": 2, "cancelled": 2}
    assert async_connector.put_undelivered_events.call_count == 2


@pytest.mark.asyncio
async def test_async_push_events_counts_the_chunks_when_the_push_is_cancelled(
    async_connector: DummyAsyncConnector,
):
    """The events of a push cancelled from outside are undelivered."""
    async_connector.put_forwarded_events = Mock()
    async_connector.put_undelivered_events = Mock()
    request_url = urljoin(async_connector.configuration.intake_server, "batch")
    called = asyncio.Event()

    async def answer(url, **kwargs) -> CallbackResult:
        called.set()
        await asyncio.sleep(60)
        return CallbackResult(status=200, payload={"event_ids": ["001"]})

    with aioresponses() as mocked_responses:
        mocked_responses.post(request_url, callback=answer)
        push = asyncio.create_task(async_connector.push_data_to_intakes(["a", "b"]))
        await called.wait()
        push.cancel()

        with pytest.raises(asyncio.CancelledError):
            await push

    async_connector.put_forwarded_events.assert_not_called()
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="cancelled", count=2
    )


@pytest.mark.asyncio
async def test_async_push_events_counts_the_chunks_cancelled_before_the_session(
    async_connector: DummyAsyncConnector,
):
    """The push can be cancelled while it waits for the rate limiter."""
    async_connector.put_undelivered_events = Mock()
    waiting = asyncio.Event()

    @asynccontextmanager
    async def session():
        waiting.set()
        await asyncio.sleep(60)
        yield

    with patch.object(async_connector, "session", session):
        push = asyncio.create_task(async_connector.push_data_to_intakes(["a", "b"]))
        await waiting.wait()
        push.cancel()
        with pytest.raises(asyncio.CancelledError):
            await push

    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="cancelled", count=2
    )


TOO_LARGE = (413, "INCOMING_MESSAGE_TOO_LARGE")
INTERNAL_ERROR = (500, "INTERNAL_ERROR")


def _pushed_events(mocked_responses: aioresponses, url: str) -> list[list[str]]:
    """The events of each request sent to the batch API of the intake"""
    return [
        call.kwargs["json"]["jsons"]
        for call in mocked_responses.requests.get(("POST", URL(url)), [])
    ]


@pytest.fixture
def metrics(async_connector: DummyAsyncConnector) -> DummyAsyncConnector:
    """Record the metrics of the connector about the events pushed"""
    async_connector.put_forwarded_events = Mock()
    async_connector.put_discarded_events = Mock()
    async_connector.put_undelivered_events = Mock()
    return async_connector


@pytest.mark.asyncio
async def test_async_push_events_sends_again_only_the_events_refused_for_now(
    metrics: DummyAsyncConnector,
):
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url,
            status=202,
            payload=batch_response(
                (200, "id-a"), INTERNAL_ERROR, TOO_LARGE, (200, "id-d"), (500, "")
            ),
        )
        mocked_responses.post(
            url, status=202, payload=batch_response(INTERNAL_ERROR, (200, "id-e"))
        )
        mocked_responses.post(url, status=202, payload=batch_response((200, "id-b")))

        result = await metrics.push_data_to_intakes(["a", "b", "c", "d", "e"])

    assert _pushed_events(mocked_responses, url) == [
        ["a", "b", "c", "d", "e"],
        ["b", "e"],
        ["b"],
    ]
    # In the order of the events, not of the responses
    assert result == ["id-a", "id-b", "id-d", "id-e"]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()
    # Counted by the caller, from the ids
    metrics.put_forwarded_events.assert_not_called()
    metrics.log.assert_any_call(
        message="The intake refused events, which are discarded: "
        "HTTP 413 INCOMING_MESSAGE_TOO_LARGE",
        level="warning",
        propagate=False,
    )


@pytest.mark.asyncio
async def test_async_next_run_counts_each_event_once_when_the_retries_stop(
    metrics: DummyAsyncConnector,
):
    url = metrics._batchapi_url
    metrics.set_events([["a", "b", "c", "d"]])

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url,
            status=202,
            payload=batch_response(
                (200, "id-a"), TOO_LARGE, INTERNAL_ERROR, INTERNAL_ERROR
            ),
        )
        mocked_responses.post(
            url, status=202, payload=batch_response((200, "id-c"), INTERNAL_ERROR)
        )
        mocked_responses.post(
            url, status=500, payload=batch_response(INTERNAL_ERROR), repeat=True
        )

        with pytest.raises(IntakePushError) as exc_info:
            await metrics.async_next_run()

    assert exc_info.value.status == 500
    # The retry policy of the fixture stops after 5 attempts, resends included
    assert _pushed_events(mocked_responses, url) == [
        ["a", "b", "c", "d"],
        ["c", "d"],
        ["d"],
        ["d"],
        ["d"],
    ]
    # The accepted events of the failed push, then the previous pushes: none
    assert [
        call.kwargs["count"] for call in metrics.put_forwarded_events.mock_calls
    ] == [
        2,
        0,
    ]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="500", count=1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        {"exception": ClientConnectionError("Connection refused")},
        {"status": 503, "body": "Unavailable"},
    ],
)
async def test_async_push_events_continues_after_a_failed_resend(
    metrics: DummyAsyncConnector, failure: dict
):
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url, status=202, payload=batch_response((200, "id-a"), INTERNAL_ERROR)
        )
        mocked_responses.post(url, **failure)
        mocked_responses.post(url, status=202, payload=batch_response((200, "id-b")))

        result = await metrics.push_data_to_intakes(["a", "b"])

    assert _pushed_events(mocked_responses, url) == [["a", "b"], ["b"], ["b"]]
    assert result == ["id-a", "id-b"]
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error,reason,expected_requests",
    [
        (
            {"exception": ClientConnectionError("Connection refused")},
            ClientConnectionError,
            "error",
            5,
        ),
        # Neither a definitive error nor a response that is not JSON is retried
        ({"status": 400, "body": "Bad request"}, IntakePushError, "400", 2),
        (
            {"status": 200, "body": "OK", "content_type": "text/plain"},
            ContentTypeError,
            "error",
            2,
        ),
    ],
)
async def test_async_push_events_counts_the_accepted_events_when_the_resend_fails(
    metrics: DummyAsyncConnector,
    failure: dict,
    error: type[Exception],
    reason: str,
    expected_requests: int,
):
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url, status=202, payload=batch_response((200, "id-a"), INTERNAL_ERROR)
        )
        mocked_responses.post(url, repeat=True, **failure)

        with pytest.raises(error):
            await metrics.push_data_to_intakes(["a", "b"])

    assert _batch_requests_count(mocked_responses, url) == expected_requests
    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason=reason, count=1
    )


@pytest.mark.asyncio
async def test_async_push_events_stop_during_the_wait_before_a_resend(
    metrics: DummyAsyncConnector,
):
    metrics._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(1000), wait=wait_fixed(60)
    )
    url = metrics._batchapi_url
    loop = asyncio.get_running_loop()

    def answer(url, **kwargs) -> CallbackResult:
        loop.call_later(0.05, metrics._stop_event.set)
        return CallbackResult(
            status=202, payload=batch_response((200, "id-a"), INTERNAL_ERROR)
        )

    with aioresponses() as mocked_responses, patch("time.sleep") as blocking_sleep:
        mocked_responses.post(url, callback=answer, repeat=True)

        started = loop.time()
        with pytest.raises(IntakePushError, match="HTTP 500 INTERNAL_ERROR"):
            await metrics.push_data_to_intakes(["a", "b"])

    assert loop.time() - started < 2
    blocking_sleep.assert_not_called()
    assert _batch_requests_count(mocked_responses, url) == 1
    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="500", count=1
    )


@pytest.mark.asyncio
async def test_async_push_events_counts_a_partially_accepted_chunk_when_cancelled(
    metrics: DummyAsyncConnector,
):
    """Only the events still pending of a cancelled chunk are undelivered."""
    url = metrics._batchapi_url
    resent = asyncio.Event()

    async def answer(url, **kwargs) -> CallbackResult:
        if len(kwargs["json"]["jsons"]) == 1:
            resent.set()
            await asyncio.sleep(60)
        return CallbackResult(
            status=202,
            payload=batch_response((200, "id-a"), INTERNAL_ERROR, TOO_LARGE),
        )

    with aioresponses() as mocked_responses:
        mocked_responses.post(url, callback=answer, repeat=True)
        push = asyncio.create_task(metrics.push_data_to_intakes(["a", "b", "c"]))
        await resent.wait()
        push.cancel()

        with pytest.raises(asyncio.CancelledError):
            await push

    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="cancelled", count=1
    )


@pytest.mark.asyncio
async def test_async_push_events_all_refused_discards_only_the_too_large_ones(
    metrics: DummyAsyncConnector,
):
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url, status=500, payload=batch_response(TOO_LARGE, INTERNAL_ERROR)
        )
        mocked_responses.post(url, status=202, payload=batch_response((200, "id-b")))

        assert await metrics.push_data_to_intakes(["a", "b"]) == ["id-b"]

    assert _pushed_events(mocked_responses, url) == [["a", "b"], ["b"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_all_refused_retries_the_ones_that_are_not_too_large(
    metrics: DummyAsyncConnector,
):
    """The highest status, 413, is the one of the discarded event"""
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url, status=413, payload=batch_response(TOO_LARGE, (408, "TIMEOUT"))
        )
        mocked_responses.post(url, status=202, payload=batch_response((200, "id-b")))

        assert await metrics.push_data_to_intakes(["a", "b"]) == ["id-b"]

    assert _pushed_events(mocked_responses, url) == [["a", "b"], ["b"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_raises_on_a_rejected_key_in_an_accepted_batch(
    metrics: DummyAsyncConnector,
):
    """A 422 is about the intake key: the event is undelivered, not discarded"""
    metrics.intake_key_propagation_delay = 0
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url,
            status=202,
            payload=batch_response((200, "id-a"), (422, "INVALID_INTAKE_KEY")),
        )

        with pytest.raises(IntakePushError) as error:
            await metrics.push_data_to_intakes(["a", "b"])

    assert error.value.status == 422
    assert _pushed_events(mocked_responses, url) == [["a", "b"]]
    metrics.put_discarded_events.assert_not_called()
    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="422", count=1
    )


@pytest.mark.asyncio
async def test_async_push_events_all_too_large_does_not_raise(
    metrics: DummyAsyncConnector,
):
    """Otherwise, the connector would fetch and push the same events forever."""
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(
            url, status=413, payload=batch_response(TOO_LARGE, TOO_LARGE)
        )

        assert await metrics.push_data_to_intakes(["a", "b"]) == []

    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=2)
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"event_ids": ["id-a"]},
        {"event_ids": ["id-a"], "results": "results"},
        {"event_ids": ["id-a"], "results": [{"status": 500}]},
        {"event_ids": ["id-a"], "results": [{"status": 500}, {"status": 500}]},
        {"event_ids": ["id-a"], "results": [{"status": 200}, None]},
    ],
)
async def test_async_push_events_malformed_results_never_sent_again(
    metrics: DummyAsyncConnector, response: dict
):
    url = metrics._batchapi_url

    with aioresponses() as mocked_responses:
        mocked_responses.post(url, status=202, payload=response, repeat=True)

        assert await metrics.push_data_to_intakes(["a", "b"]) == ["id-a"]

    assert _batch_requests_count(mocked_responses, url) == 1
    metrics.put_discarded_events.assert_not_called()
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.asyncio
async def test_async_push_events_resends_share_the_time_budget_of_the_push(
    metrics: DummyAsyncConnector,
):
    """The resends end one hour after the first attempt, not after the first refusal."""
    del metrics._retry
    url = metrics._batchapi_url
    clock = [0.0]

    async def wait(seconds: float) -> None:
        clock[0] += seconds

    def answer(url, **kwargs) -> CallbackResult:
        nb_events = len(kwargs["json"]["jsons"])
        if nb_events == 2 and clock[0] < 1800:
            return CallbackResult(status=503, body="Unavailable")
        accepted = [(200, "id")] if nb_events > 1 else []
        return CallbackResult(
            status=202, payload=batch_response(*accepted, INTERNAL_ERROR)
        )

    with (
        aioresponses() as mocked_responses,
        patch.object(metrics, "_wait_unless_stopped", side_effect=wait),
        patch("time.monotonic", side_effect=lambda: clock[0]),
    ):
        mocked_responses.post(url, callback=answer, repeat=True)

        with pytest.raises(IntakePushError):
            await metrics.push_data_to_intakes(["a", "b"])

    # As for a push the intake refuses as a whole
    assert _batch_requests_count(mocked_responses, url) == 364
    assert clock[0] == 3605
    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=1)


@pytest.mark.asyncio
async def test_async_push_events_sizes_in_bytes(metrics: DummyAsyncConnector):
    url = metrics._batchapi_url

    def answer(url, **kwargs) -> CallbackResult:
        events = kwargs["json"]["jsons"]
        return CallbackResult(
            status=202, payload=batch_response(*[(200, event) for event in events])
        )

    with (
        aioresponses() as mocked_responses,
        patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 8),
    ):
        mocked_responses.post(url, callback=answer, repeat=True)

        # The first event has 200,008 characters, but 400,008 bytes
        result = await metrics.push_data_to_intakes(
            [{"m": "é" * 200000}, "éé", "éé", "a"]
        )

    assert result == ["éé", "éé", "a"]
    assert sorted(_pushed_events(mocked_responses, url)) == [["a"], ["éé", "éé"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
