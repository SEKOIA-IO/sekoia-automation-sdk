"""Test async connector."""

from collections.abc import AsyncGenerator
from datetime import datetime
from posixpath import join as urljoin
from unittest.mock import Mock, patch

import pytest
from aiohttp import ClientConnectionError
from aiolimiter import AsyncLimiter
from aioresponses import aioresponses
from faker import Faker
from tenacity import Retrying, stop_after_attempt, wait_fixed, wait_none
from yarl import URL

from sekoia_automation.aio.connector import AsyncConnector
from sekoia_automation.exceptions import IntakePushError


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


@pytest.fixture
def async_connector(storage, mocked_trigger_logs, faker: Faker, event_loop):
    with patch("sentry_sdk.set_tag"):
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
    assert exc_info.value.status_code == 400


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
    """Test other 4xx errors (not 422) fail immediately without retry."""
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
    async_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason=str(status_code), count=2
    )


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
        patch("asyncio.sleep") as mock_async_sleep,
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


@pytest.mark.asyncio
async def test_async_run_does_not_report_errors_of_the_intake_to_sentry(
    async_connector: DummyAsyncConnector,
):
    async def next_run():
        async_connector.stop()
        raise IntakePushError(
            "The intake answered HTTP 422: INVALID_INTAKE_KEY",
            status_code=422,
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
