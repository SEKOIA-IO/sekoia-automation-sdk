import logging
import threading
from collections.abc import Generator
from datetime import datetime
from unittest.mock import Mock, PropertyMock, patch

import meteorjson
import pytest
import requests
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from tenacity import Retrying, stop_after_attempt, wait_none

from sekoia_automation.connector import (
    Connector,
    DefaultConnectorConfiguration,
    describe_intake_response,
)
from sekoia_automation.constants import CHUNK_BYTES_MAX_SIZE, EVENT_BYTES_MAX_SIZE
from sekoia_automation.exceptions import TriggerConfigurationError
from sekoia_automation.module import Module
from sekoia_automation.trigger import Trigger
from tests.utils import batch_response, match_events

EVENTS = ["foo", "bar"]


def _batch_requests(requests_mocker) -> list:
    """The requests sent to the batch API of the intake"""
    return [
        request
        for request in requests_mocker.request_history
        if request.url == "https://intake.sekoia.io/batch"
    ]


@pytest.fixture(autouse=True)
def configure_intake_url(config_storage):
    with (config_storage / "intake_url").open("w") as f:
        f.write("https://intake.sekoia.io")


class DummyConnector(Connector):
    events: list[list[str]] | None = None

    def set_events(self, events: list[list[str]]) -> None:
        self.events = events

    def iterate(self) -> Generator[tuple[list[str], datetime | None], None, None]:
        if self.events is None:
            raise RuntimeError("Events are not set")

        for data in self.events:
            yield data, None


@pytest.fixture
def test_connector(storage, mocked_trigger_logs):
    with patch("sentry_sdk.set_tag"):
        test_connector = DummyConnector(data_path=storage)
        test_connector.send_event = Mock()

        test_connector.trigger_activation = "2022-03-14T11:16:14.236930Z"
        test_connector.configuration = {"intake_key": ""}

        test_connector.log = Mock()
        test_connector.log_exception = Mock()
        test_connector._retry = lambda: Retrying(
            reraise=True, stop=stop_after_attempt(3), wait=wait_none()
        )

        yield test_connector

        test_connector.stop()


def test_check_http_default_headers(test_connector):
    test_connector.module._manifest = {
        "slug": "dummyslug",
        "version": "dummyversion",
    }

    assert test_connector.http_default_headers == {
        "User-Agent": "sekoiaio-connector/dummyslug-dummyversion"
    }


def test_forward_events(test_connector):
    test_connector.forward_events(events=EVENTS)
    test_connector.send_event.assert_called_once()

    test_connector.send_records = Mock()
    test_connector.forward_events(events=EVENTS)
    test_connector.send_records.assert_called_once_with(
        records=["foo", "bar"], event_name="dummyconnector_00:00:00"
    )


def test_send_records_to_file(test_connector):
    event_name = "baz"
    test_connector.send_records(records=EVENTS, event_name=event_name, to_file=True)
    test_connector.send_event.assert_called_once()


def test_send_records(test_connector):
    event_name = "baz"
    test_connector.send_records(records=EVENTS, event_name=event_name, to_file=False)
    test_connector.send_event.assert_called_once()


def test_chunk_events(test_connector):
    with patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 4):  # len("foo") + 1
        chunks = test_connector._chunk_events(events=EVENTS)
        chunk_number = 0

        for chunk in chunks:
            assert "".join(chunk) in EVENTS
            chunk_number += 1

    assert chunk_number == 2


def test_chunk_events_exceed_size(test_connector):
    # list of events that fill one chunk (must pass)
    event_bytes = 64 * 1024
    events_a = ["a" * event_bytes] * int(CHUNK_BYTES_MAX_SIZE / event_bytes)
    # An event that exceed the expected max size for events (mustn't pass)
    events_b = ["b" * (EVENT_BYTES_MAX_SIZE + 1)]

    # An event that doesn't exceed any limit (must pass)
    events_c = ["c"]
    events = events_a + events_b + events_c
    chunks = list(test_connector._chunk_events(events=events))
    assert len(chunks) == 2
    assert chunks == [events_a, events_c]


def test_chunk_events_discard_too_long_message(test_connector):
    event_a = "a" * EVENT_BYTES_MAX_SIZE
    event_b = "b" * (EVENT_BYTES_MAX_SIZE + 1)
    event_c = "c"
    events = [event_a, event_b, event_c]
    chunks = list(test_connector._chunk_events(events=events))
    assert len(chunks) == 1
    assert chunks == [[event_a, event_c]]
    assert test_connector.log.called


def test_push_event_to_intake_with_2_events(test_connector, mocked_trigger_logs):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, json={"event_ids": ["001", "002"]})
    result = test_connector.push_events_to_intakes(EVENTS)
    assert result is not None
    assert len(result) == 2
    assert result == ["001", "002"]


def test_push_event_to_intake_with_chunks(test_connector, mocked_trigger_logs):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url, json={"event_ids": ["001"]}, additional_matcher=match_events("foo")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["002"]}, additional_matcher=match_events("bar")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["003"]}, additional_matcher=match_events("baz")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["004"]}, additional_matcher=match_events("oof")
    )
    with patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 4):  # len("foo") + 1
        result = test_connector.push_events_to_intakes(["foo", "bar", "baz", "oof"])

    assert result is not None
    assert len(result) == 4
    assert mocked_trigger_logs.call_count == 4
    assert result == ["001", "002", "003", "004"]


def test_push_event_to_intake_custom_url(
    test_connector, mocked_trigger_logs, config_storage
):
    assert test_connector.configuration.intake_server is None

    url = "https://intake.fra2.sekoia.io/api/v1/intake-http/batch"
    batch_mock = mocked_trigger_logs.post(
        url, json={"event_ids": ["001"]}, additional_matcher=match_events("foo")
    )
    # With trailing slash
    with (config_storage / "intake_url").open("w") as f:
        f.write("https://intake.fra2.sekoia.io/api/v1/intake-http/")
    test_connector.push_events_to_intakes(["foo"])
    assert batch_mock.call_count == 1

    # Without trailing slash
    with (config_storage / "intake_url").open("w") as f:
        f.write("https://intake.fra2.sekoia.io/api/v1/intake-http")
    mocked_trigger_logs.reset_mock()
    test_connector.push_events_to_intakes(["foo"])
    assert batch_mock.call_count == 1


def test_push_event_to_intake_custom_url_configuration(
    test_connector, mocked_trigger_logs
):
    url = "https://intake.fra2.sekoia.io/api/v1/intake-http/batch"
    batch_mock = mocked_trigger_logs.post(
        url, json={"event_ids": ["001"]}, additional_matcher=match_events("foo")
    )

    test_connector.configuration.intake_server = (
        "https://intake.fra2.sekoia.io/api/v1/intake-http"
    )
    test_connector.push_events_to_intakes(["foo"])
    assert batch_mock.call_count == 1


def test_push_event_to_intake_with_chunks_executor_stopped(
    test_connector, mocked_trigger_logs
):
    test_connector.stop()
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url, json={"event_ids": ["001"]}, additional_matcher=match_events("foo")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["002"]}, additional_matcher=match_events("bar")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["003"]}, additional_matcher=match_events("baz")
    )
    mocked_trigger_logs.post(
        url, json={"event_ids": ["004"]}, additional_matcher=match_events("oof")
    )
    with patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 4):  # len("foo") + 1
        result = test_connector.push_events_to_intakes(["foo", "bar", "baz", "oof"])
    assert result is not None
    assert len(result) == 4
    assert mocked_trigger_logs.call_count == 4
    assert result == ["001", "002", "003", "004"]


def test_push_events_to_intakes_no_events(test_connector):
    result = test_connector.push_events_to_intakes([])
    assert result == []


def test_push_events_to_intakes_api_failed(test_connector, mocked_trigger_logs):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, status_code=504)
    test_connector._retry = lambda: Retrying(
        reraise=True,
        stop=stop_after_attempt(1),
    )
    result = test_connector.push_events_to_intakes(EVENTS)
    assert result == []


def test_push_events_to_intakes_api_failed_retried(test_connector, mocked_trigger_logs):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 504},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )
    test_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(5), wait=wait_none()
    )
    result = test_connector.push_events_to_intakes(EVENTS)
    assert result == ["001", "002"]


def test_push_events_to_intake_invalid_intake_key(test_connector):
    with pytest.raises(TriggerConfigurationError):
        test_connector.configuration = {"intake_key": None}


def test_query_exception_api(test_connector, requests_mock):
    requests_mock.post(
        "https://intake.sekoia.io/batch",
        [
            {"exc": Exception},
            {"json": {"event_ids": ["001", "002"]}},
        ],
    )
    test_connector._retry = lambda: Retrying(reraise=True)
    assert test_connector.push_events_to_intakes(EVENTS) == ["001", "002"]


def test_apply_node_secrets_is_a_noop_for_connectors(test_connector):
    test_connector._configuration = DefaultConnectorConfiguration(intake_key="foo")

    test_connector._apply_node_secrets()

    assert test_connector._configuration.intake_key == "foo"


def test_connector_configuration(test_connector):
    test_connector._configuration = None
    config = DefaultConnectorConfiguration(intake_key="foo")
    with (
        patch.object(Module, "load_config", return_value=config) as mock_load_config,
        patch("sentry_sdk.set_context") as mock_set_sentry_context,
    ):
        assert test_connector.configuration == config
        mock_set_sentry_context.assert_called_with(
            "connector_configuration", config.model_dump()
        )
        mock_load_config.assert_called_with(
            test_connector.CONNECTOR_CONFIGURATION_FILE_NAME, "json"
        )


def test_connector_configuration_file_not_found(test_connector):
    test_connector._configuration = None
    config = "foo"
    with patch.object(
        Trigger, "configuration", new_callable=PropertyMock, return_value=config
    ):
        assert test_connector.configuration == config


def test_connector_next_run(faker, test_connector, requests_mock):
    requests_mock.post(
        "https://intake.sekoia.io/batch",
        [
            {"json": {"event_ids": ["001", "002"]}},
        ],
    )

    events = [
        [faker.word(), faker.word()],
        [faker.word(), faker.word(), faker.word()],
        [faker.word(), faker.word(), faker.word(), faker.word()],
    ]

    test_connector.set_events(events)

    test_connector.next_run()

    # because we expect 3 iterations
    assert len(requests_mock.request_history) == 3


def test_push_events_422_succeeds_on_first_attempt(test_connector, mocked_trigger_logs):
    """Test that HTTP 422 on first attempt but succeeds immediately."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, json={"event_ids": ["001", "002"]}, status_code=200)

    result = test_connector.push_events_to_intakes(EVENTS)
    assert result == ["001", "002"]
    assert test_connector.log.call_count == 0  # No warnings logged


def test_push_events_422_retries_and_succeeds_second_attempt(
    test_connector, mocked_trigger_logs
):
    """Test HTTP 422 retries and succeeds on 2nd attempt."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 422, "text": "Not ready"},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )

    with patch("time.sleep") as mock_sleep:
        result = test_connector.push_events_to_intakes(EVENTS)

    assert result == ["001", "002"]
    # Verify exponential backoff: slept 0 second before 2nd attempt because of wait_none
    mock_sleep.assert_called_once_with(0.0)


def test_push_events_422_retries_and_succeeds_third_attempt(
    test_connector, mocked_trigger_logs
):
    """Test HTTP 422 retries and succeeds on 3rd attempt."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 422, "text": "Not ready"},
            {"status_code": 422, "text": "Not ready"},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )

    with patch("time.sleep") as mock_sleep:
        result = test_connector.push_events_to_intakes(EVENTS)

    assert result == ["001", "002"]
    # Verify exponential backoff: 0s, then 0s because of wait_none
    assert mock_sleep.call_count == 2
    assert mock_sleep.call_args_list[0][0][0] == 0.0
    assert mock_sleep.call_args_list[1][0][0] == 0.0


def test_push_events_422_fails_after_max_retries(test_connector, mocked_trigger_logs):
    """Test HTTP 422 fails once the retry policy stops."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, status_code=422, text="Not ready")
    test_connector.put_undelivered_events = Mock()

    with patch("time.sleep") as mock_sleep:
        result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    # The retry policy of the fixture stops after 3 attempts
    assert result == []
    assert len(_batch_requests(mocked_trigger_logs)) == 3
    assert mock_sleep.call_count == 2
    test_connector.log.assert_any_call(
        message="Failed to push events to the intake, retrying: "
        "The intake answered HTTP 422: Not ready",
        level="warning",
        propagate=False,
    )
    test_connector.log.assert_any_call(
        message="Failed to forward events: The intake answered HTTP 422: Not ready",
        level="error",
        propagate=False,
    )
    test_connector.log_exception.assert_not_called()
    test_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="422", count=2
    )
    # The retry policy stopped before `intake_key_propagation_delay`: the next 422
    # are still retried
    assert test_connector._intake_key_rejected is False


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 413])
def test_push_events_other_4xx_fails_immediately(
    test_connector, mocked_trigger_logs, status_code
):
    """Test other 4xx errors (not 422) fail immediately without retry."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, status_code=status_code, text="Client error")
    test_connector.put_undelivered_events = Mock()

    with patch("time.sleep") as mock_sleep:
        result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == []
    assert len(_batch_requests(mocked_trigger_logs)) == 1
    mock_sleep.assert_not_called()
    test_connector.log.assert_called_once_with(
        message="Failed to forward events: "
        f"The intake answered HTTP {status_code}: Client error",
        level="error",
        propagate=False,
    )
    test_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason=str(status_code), count=2
    )
    assert test_connector._intake_key_rejected is False


@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503, 504])
def test_push_events_retries_errors_that_may_not_last(
    test_connector, mocked_trigger_logs, status_code
):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": status_code, "text": "Try later"},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )

    result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == ["001", "002"]
    assert len(_batch_requests(mocked_trigger_logs)) == 2
    test_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: "
        f"The intake answered HTTP {status_code}: Try later",
        level="warning",
        propagate=False,
    )


def test_push_events_retries_connection_errors(test_connector, mocked_trigger_logs):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"exc": requests.ConnectionError("Connection refused")},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )

    result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == ["001", "002"]
    test_connector.log.assert_called_once_with(
        message="Failed to push events to the intake, retrying: ConnectionError",
        level="warning",
        propagate=False,
    )


def test_push_events_connection_errors_fail_once_retries_stop(
    test_connector, mocked_trigger_logs
):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, exc=requests.ConnectionError("Connection refused"))
    test_connector.put_undelivered_events = Mock()

    result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == []
    assert len(_batch_requests(mocked_trigger_logs)) == 3
    test_connector.log_exception.assert_called_once()
    test_connector.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="error", count=2
    )


def test_push_events_422_not_retried_after_the_propagation_delay(
    test_connector, mocked_trigger_logs
):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, status_code=422, text="INVALID_INTAKE_KEY")
    test_connector.intake_key_propagation_delay = 0

    result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == []
    assert len(_batch_requests(mocked_trigger_logs)) == 1
    assert test_connector._intake_key_rejected is True
    test_connector.log.assert_any_call(
        message="The intake rejects the intake key (HTTP 422): the events are "
        "not forwarded and the next rejections will not be retried",
        level="error",
        propagate=False,
    )


def test_push_events_422_not_retried_once_the_intake_key_was_rejected(
    test_connector, mocked_trigger_logs
):
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 422, "text": "INVALID_INTAKE_KEY"},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )
    test_connector._intake_key_rejected = True

    # The 422 is not retried
    assert test_connector.push_events_to_intakes(EVENTS, sync=True) == []
    assert len(_batch_requests(mocked_trigger_logs)) == 1

    # Once the intake accepts events again, the next 422 are retried again
    assert test_connector.push_events_to_intakes(EVENTS, sync=True) == ["001", "002"]
    assert test_connector._intake_key_rejected is False
    test_connector.log.assert_any_call(
        message="The intake accepts the events again", level="info", propagate=False
    )


@pytest.mark.parametrize(
    "status_code,expected_attempts,expected_blocking",
    [
        # Definitive error: a single attempt
        (400, 1, 0),
        # The key of a new intake: retried for `intake_key_propagation_delay`.
        # Attempts at 0, 1, 3, 7, 15 s, then every 10 s: the one at 605 s ends
        (422, 64, 605),
        # Errors that may not last: retried for one hour
        (503, 364, 3605),
    ],
)
def test_push_events_with_the_default_retry_policy(
    test_connector,
    mocked_trigger_logs,
    status_code,
    expected_attempts,
    expected_blocking,
):
    """Count the attempts of the default retry policy with a simulated clock"""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(url, status_code=status_code, text="error")
    # Use the retry policy of the connector instead of the one of the fixture
    del test_connector._retry

    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    with (
        patch("tenacity.nap.time.sleep", side_effect=sleep),
        patch("time.monotonic", side_effect=lambda: clock[0]),
    ):
        result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == []
    assert len(_batch_requests(mocked_trigger_logs)) == expected_attempts
    assert clock[0] == expected_blocking


def test_connector_next_run_counts_the_events_the_intake_accepted(
    faker, test_connector, requests_mock
):
    requests_mock.post(
        "https://intake.sekoia.io/batch",
        [
            {"json": {"event_ids": ["001", "002"]}},
            {"status_code": 400, "text": "Bad request"},
        ],
    )
    test_connector.set_events(
        [[faker.word(), faker.word()], [faker.word(), faker.word(), faker.word()]]
    )
    test_connector.put_forwarded_events = Mock()

    test_connector.next_run()

    test_connector.put_forwarded_events.assert_called_once_with(intake_key="", count=2)


def test_push_events_5xx_uses_standard_retry(test_connector, mocked_trigger_logs):
    """Test 5xx errors use the standard retry mechanism."""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 503, "text": "Service unavailable"},
            {"json": {"event_ids": ["001", "002"]}, "status_code": 200},
        ],
    )

    # Use standard retry with limited attempts for test
    test_connector._retry = lambda: Retrying(
        reraise=True, stop=stop_after_attempt(5), wait=wait_none()
    )

    result = test_connector.push_events_to_intakes(EVENTS)
    assert result == ["001", "002"]


def test_push_events_errors_of_the_intake_are_not_reported_to_sentry(
    test_connector, mocked_trigger_logs
):
    """The errors of the intake go to the local logs and to the API, not to Sentry"""
    url = "https://intake.sekoia.io/batch"
    mocked_trigger_logs.post(
        url,
        [
            {"status_code": 503, "text": "Try later"},
            {"status_code": 400, "text": "Bad request"},
        ],
    )
    # Use the real logging chain instead of the mock of the fixture
    del test_connector.log

    with (
        patch("sentry_sdk.capture_message") as capture_message,
        patch("sentry_sdk.capture_exception") as capture_exception,
        patch("sekoia_automation.connector.intake_logger.log") as local_log,
    ):
        result = test_connector.push_events_to_intakes(EVENTS, sync=True)

    assert result == []
    capture_message.assert_not_called()
    capture_exception.assert_not_called()

    # The local logs get the details
    local_log.assert_any_call(
        logging.WARNING,
        "Failed to push events to the intake, retrying: "
        "The intake answered HTTP 503: Try later (Try later)",
    )
    local_log.assert_any_call(
        logging.ERROR,
        "Failed to forward events: The intake answered HTTP 400: Bad request "
        "(2 events, response: Bad request)",
    )

    # The API gets the messages, once the ones still queued or being sent are sent
    test_connector._send_logs_to_api()
    api_logs = [
        (log["level"], log["message"])
        for request in mocked_trigger_logs.request_history
        if request.url == "http://sekoia-playbooks/logs"
        for log in request.json()["logs"]
    ]
    assert api_logs == [
        (
            "warning",
            "Failed to push events to the intake, retrying: "
            "The intake answered HTTP 503: Try later",
        ),
        (
            "error",
            "Failed to forward events: The intake answered HTTP 400: Bad request",
        ),
    ]


def test_push_events_errors_of_the_intake_are_ignored_by_the_logging_integration(
    test_connector, mocked_trigger_logs
):
    """Once enabled, it reports the errors written to the local logs"""
    mocked_trigger_logs.post(
        "https://intake.sekoia.io/batch", status_code=400, text="Bad request"
    )
    del test_connector.log
    events: list[dict] = []

    with sentry_sdk.isolation_scope() as scope:
        client = sentry_sdk.Client(
            dsn="https://key@sentry.invalid/1",
            integrations=[LoggingIntegration(event_level=logging.ERROR)],
            before_send=lambda event, _hint: events.append(event),
        )
        scope.set_client(client)

        test_connector.push_events_to_intakes(EVENTS, sync=True)
        assert events == []

        # The other errors of the connector are still reported
        test_connector._logger.error("Not an error of the intake")
        assert len(events) == 1


def test_push_events_creates_the_counters_before_the_threads(
    test_connector, mocked_trigger_logs
):
    mocked_trigger_logs.post(
        "https://intake.sekoia.io/batch", json={"event_ids": ["id"]}
    )
    created_in = []

    class Metrics(DummyConnector):
        @property
        def undelivered_events_counter(self):
            created_in.append(threading.current_thread())

    test_connector.__class__ = Metrics
    test_connector.push_events_to_intakes(EVENTS)

    assert created_in == [threading.current_thread()]


INVALID_INTAKE_KEY_RESULT = {
    "status": 422,
    "error": {"code": "INVALID_INTAKE_KEY", "message": "Invalid intake key"},
}


@pytest.mark.parametrize(
    "text,expected",
    [
        # The batch API describes the result of each event
        (
            meteorjson.dumps(
                {
                    "event_ids": [],
                    "errors": True,
                    "summary": {"total": 3, "success": 0, "error": 3},
                    "results": [
                        INVALID_INTAKE_KEY_RESULT,
                        INVALID_INTAKE_KEY_RESULT,
                        {
                            "status": 413,
                            "error": {"code": "MESSAGE_TOO_LARGE", "message": "Big"},
                        },
                    ],
                }
            ).decode(),
            "INVALID_INTAKE_KEY, MESSAGE_TOO_LARGE",
        ),
        # The other errors carry a detail
        (
            '{"detail": "No intake key found in headers"}',
            "No intake key found in headers",
        ),
        # Otherwise, the beginning of the body
        ('{"results": []}', '{"results": []}'),
        ("Bad gateway", "Bad gateway"),
        ("x" * 1000, "x" * 500),
    ],
)
def test_describe_intake_response(text, expected):
    assert describe_intake_response(text) == expected


BATCH_URL = "https://intake.sekoia.io/batch"
TOO_LARGE = (413, "INCOMING_MESSAGE_TOO_LARGE")
INTERNAL_ERROR = (500, "INTERNAL_ERROR")


def _pushed_events(requests_mocker) -> list[list[str]]:
    """The events of each request sent to the batch API of the intake"""
    return [request.json()["jsons"] for request in _batch_requests(requests_mocker)]


@pytest.fixture
def metrics(test_connector):
    """Record the metrics of the connector about the events pushed"""
    test_connector.put_discarded_events = Mock()
    test_connector.put_undelivered_events = Mock()
    return test_connector


def test_push_events_sends_again_only_the_events_refused_for_now(
    metrics, mocked_trigger_logs
):
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {
                "status_code": 202,
                "json": batch_response(
                    (200, "id-a"), INTERNAL_ERROR, TOO_LARGE, (200, "id-d"), (500, "")
                ),
            },
            {"status_code": 202, "json": batch_response(INTERNAL_ERROR, (200, "id-e"))},
            {"status_code": 202, "json": batch_response((200, "id-b"))},
        ],
    )

    result = metrics.push_events_to_intakes(["a", "b", "c", "d", "e"], sync=True)

    assert _pushed_events(mocked_trigger_logs) == [
        ["a", "b", "c", "d", "e"],
        ["b", "e"],
        ["b"],
    ]
    # In the order of the events, not of the responses
    assert result == ["id-a", "id-b", "id-d", "id-e"]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()
    metrics.log_exception.assert_not_called()
    metrics.log.assert_any_call(
        message="The intake refused events, which are discarded: "
        "HTTP 413 INCOMING_MESSAGE_TOO_LARGE",
        level="warning",
        propagate=False,
    )
    metrics.log.assert_any_call(
        message="Failed to push events to the intake, retrying: "
        "The intake refused some events of a batch: HTTP 500 INTERNAL_ERROR",
        level="warning",
        propagate=False,
    )


def test_push_events_keeps_the_accepted_ids_when_the_retries_stop(
    metrics, mocked_trigger_logs
):
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"json": batch_response((200, "id-a"), INTERNAL_ERROR, INTERNAL_ERROR)},
            # All the events are refused: the intake answers their highest status
            {
                "status_code": 500,
                "json": batch_response(INTERNAL_ERROR, INTERNAL_ERROR),
            },
        ],
    )

    result = metrics.push_events_to_intakes(["a", "b", "c"], sync=True)

    # The retry policy of the fixture stops after 3 attempts, resends included
    assert _pushed_events(mocked_trigger_logs) == [
        ["a", "b", "c"],
        ["b", "c"],
        ["b", "c"],
    ]
    assert result == ["id-a"]
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="500", count=2
    )
    metrics.put_discarded_events.assert_not_called()
    assert metrics.log.mock_calls[-1].kwargs["level"] == "error"


@pytest.mark.parametrize(
    "failure",
    [
        {"exc": requests.ConnectionError("Connection refused")},
        {"status_code": 503, "text": "Unavailable"},
    ],
)
def test_push_events_continues_after_a_failed_resend(
    metrics, mocked_trigger_logs, failure
):
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"json": batch_response((200, "id-a"), INTERNAL_ERROR)},
            failure,
            {"json": batch_response((200, "id-b"))},
        ],
    )

    result = metrics.push_events_to_intakes(["a", "b"], sync=True)

    assert _pushed_events(mocked_trigger_logs) == [["a", "b"], ["b"], ["b"]]
    assert result == ["id-a", "id-b"]
    metrics.put_undelivered_events.assert_not_called()


@pytest.mark.parametrize(
    "failure,reason,expected_requests",
    [
        ({"exc": requests.ConnectionError("Connection refused")}, "error", 3),
        ({"status_code": 503, "text": "Unavailable"}, "503", 3),
        # Neither a definitive error nor a response that is not JSON is retried
        ({"status_code": 400, "text": "Bad request"}, "400", 2),
        ({"status_code": 200, "text": "OK"}, "error", 2),
    ],
)
def test_push_events_keeps_the_accepted_ids_when_the_resend_fails(
    metrics, mocked_trigger_logs, failure, reason, expected_requests
):
    mocked_trigger_logs.post(
        BATCH_URL,
        [{"json": batch_response((200, "id-a"), INTERNAL_ERROR)}, failure],
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-a"]

    assert len(_batch_requests(mocked_trigger_logs)) == expected_requests
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason=reason, count=1
    )


def test_push_events_all_refused_discards_only_the_too_large_ones(
    metrics, mocked_trigger_logs
):
    """The highest status, 500, would otherwise have the 413 retried for one hour"""
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"status_code": 500, "json": batch_response(TOO_LARGE, INTERNAL_ERROR)},
            {"status_code": 202, "json": batch_response((200, "id-b"))},
        ],
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-b"]

    assert _pushed_events(mocked_trigger_logs) == [["a", "b"], ["b"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()


def test_push_events_all_refused_retries_the_events_that_are_not_too_large(
    metrics, mocked_trigger_logs
):
    """The highest status, 413, is the one of the discarded event"""
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {
                "status_code": 413,
                "json": batch_response(TOO_LARGE, (408, "TIMEOUT")),
            },
            {"status_code": 202, "json": batch_response((200, "id-b"))},
        ],
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-b"]

    assert _pushed_events(mocked_trigger_logs) == [["a", "b"], ["b"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_not_called()


def test_push_events_keeps_the_order_when_a_resend_has_no_results(
    metrics, mocked_trigger_logs
):
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"json": batch_response(INTERNAL_ERROR, (200, "id-b"))},
            {"json": {"event_ids": ["id-a"]}},
        ],
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-a", "id-b"]


def test_push_events_all_too_large(metrics, mocked_trigger_logs):
    mocked_trigger_logs.post(
        BATCH_URL, status_code=413, json=batch_response(TOO_LARGE, TOO_LARGE)
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == []

    assert len(_batch_requests(mocked_trigger_logs)) == 1
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=2)
    metrics.put_undelivered_events.assert_not_called()


def test_push_events_rejected_intake_key_is_not_a_discard(metrics, mocked_trigger_logs):
    """A 422 is about the intake key: the events stay undelivered"""
    metrics.intake_key_propagation_delay = 0
    refusal = (422, "INVALID_INTAKE_KEY")
    mocked_trigger_logs.post(
        BATCH_URL, status_code=422, json=batch_response(refusal, refusal)
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == []

    metrics.put_discarded_events.assert_not_called()
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="422", count=2
    )
    assert metrics._intake_key_rejected is True


def test_push_events_rejected_intake_key_is_not_a_discard_in_an_accepted_batch(
    metrics, mocked_trigger_logs
):
    metrics.intake_key_propagation_delay = 0
    mocked_trigger_logs.post(
        BATCH_URL,
        status_code=202,
        json=batch_response((200, "id-a"), (422, "INVALID_INTAKE_KEY")),
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-a"]

    assert len(_batch_requests(mocked_trigger_logs)) == 1
    metrics.put_discarded_events.assert_not_called()
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="422", count=1
    )


REFUSED = {"status": 500, "error": {"code": "INTERNAL_ERROR"}}
MALFORMED_RESULTS = [
    None,
    "results",
    {},
    [],
    [REFUSED],
    [REFUSED, REFUSED, REFUSED],
    ["accepted", REFUSED],
    [{"data": {"id": "id-a"}}, REFUSED],
    [{"status": "200"}, REFUSED],
    [{"status": True}, REFUSED],
    # Not consistent with the only id in `event_ids`
    [REFUSED, REFUSED],
    [{"status": 200}, {"status": 200}],
    [{"status": 200, "data": {"id": "another-id"}}, REFUSED],
]


@pytest.mark.parametrize("results", MALFORMED_RESULTS)
def test_push_events_malformed_results_never_sent_again(
    metrics, mocked_trigger_logs, results
):
    mocked_trigger_logs.post(
        BATCH_URL, status_code=202, json={"event_ids": ["id-a"], "results": results}
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-a"]

    assert len(_batch_requests(mocked_trigger_logs)) == 1
    metrics.put_discarded_events.assert_not_called()
    metrics.put_undelivered_events.assert_not_called()


def test_push_events_malformed_results_of_a_resend(metrics, mocked_trigger_logs):
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"json": batch_response(INTERNAL_ERROR, (200, "id-b"))},
            {"json": {"event_ids": ["id-a"]}},
        ],
    )

    result = metrics.push_events_to_intakes(["a", "b"], sync=True)

    assert sorted(result) == ["id-a", "id-b"]
    assert _pushed_events(mocked_trigger_logs) == [["a", "b"], ["a"]]


def test_push_events_response_is_not_an_object(metrics, mocked_trigger_logs):
    mocked_trigger_logs.post(BATCH_URL, status_code=202, json=["id-a"])

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == []

    assert len(_batch_requests(mocked_trigger_logs)) == 1
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="error", count=2
    )


def test_push_events_retry_policy_that_does_not_raise(metrics, mocked_trigger_logs):
    """An override of `_retry()` may give up without raising"""
    metrics._retry = lambda: Retrying(
        stop=stop_after_attempt(2),
        wait=wait_none(),
        retry_error_callback=lambda state: None,
    )
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {"json": batch_response((200, "id-a"), INTERNAL_ERROR)},
            {"json": batch_response(INTERNAL_ERROR), "status_code": 500},
        ],
    )

    assert metrics.push_events_to_intakes(["a", "b"], sync=True) == ["id-a"]

    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="500", count=1
    )


def test_push_events_resends_share_the_time_budget_of_the_push(
    metrics, mocked_trigger_logs
):
    """The resends end one hour after the first attempt, not after the first refusal"""
    del metrics._retry
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    def answer(request, context) -> dict:
        nb_events = len(request.json()["jsons"])
        if nb_events == 3 and clock[0] < 1800:
            context.status_code = 503
            return {}
        # One more event is accepted, as long as some others remain
        accepted = [(200, "id")] if nb_events > 1 else []
        refused = [INTERNAL_ERROR] * (nb_events - len(accepted))
        return batch_response(*accepted, *refused)

    mocked_trigger_logs.post(BATCH_URL, json=answer)

    with (
        patch("tenacity.nap.time.sleep", side_effect=sleep),
        patch("time.monotonic", side_effect=lambda: clock[0]),
    ):
        result = metrics.push_events_to_intakes(["a", "b", "c"], sync=True)

    assert result == ["id", "id"]
    # As for a push the intake refuses as a whole
    assert len(_batch_requests(mocked_trigger_logs)) == 364
    assert clock[0] == 3605


def test_next_run_counts_each_event_of_a_partially_accepted_batch_once(
    metrics, mocked_trigger_logs
):
    metrics.put_forwarded_events = Mock()
    metrics.set_events([["a", "b", "c", "d"]])
    mocked_trigger_logs.post(
        BATCH_URL,
        [
            {
                "json": batch_response(
                    (200, "id-a"), TOO_LARGE, INTERNAL_ERROR, INTERNAL_ERROR
                )
            },
            {"json": batch_response((200, "id-c"), INTERNAL_ERROR)},
            {"json": batch_response(INTERNAL_ERROR), "status_code": 500},
        ],
    )

    metrics.next_run()

    metrics.put_forwarded_events.assert_called_once_with(intake_key="", count=2)
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)
    metrics.put_undelivered_events.assert_called_once_with(
        intake_key="", reason="500", count=1
    )


def test_chunk_events_event_size_in_bytes(metrics):
    # 2 bytes per character
    largest = "é" * (EVENT_BYTES_MAX_SIZE // 2)

    chunks = list(metrics._chunk_events([largest, largest + "a", "b"]))

    assert chunks == [[largest, "b"]]
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)


def test_chunk_events_discards_the_event_of_the_ticket(metrics):
    # 200,008 characters, but 400,008 bytes
    assert list(metrics._chunk_events([{"m": "é" * 200000}])) == []
    metrics.put_discarded_events.assert_called_once_with(intake_key="", count=1)


def test_chunk_events_chunk_size_in_bytes(test_connector):
    with patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 8):
        assert list(test_connector._chunk_events(["éé", "éé", "a"])) == [
            ["éé", "éé"],
            ["a"],
        ]
        assert list(test_connector._chunk_events(["éé", "ééa"])) == [["éé"], ["ééa"]]


def test_chunk_events_no_empty_chunk(test_connector):
    """An event larger than a chunk is alone in its chunk, without an empty one"""
    with patch("sekoia_automation.connector.CHUNK_BYTES_MAX_SIZE", 2):
        chunks = list(test_connector._chunk_events(["large", "a", "large"]))

    assert chunks == [["large"], ["a"], ["large"]]


def test_push_events_lone_surrogate(test_connector, mocked_trigger_logs):
    """A string that cannot be encoded in UTF-8 is still pushed"""
    mocked_trigger_logs.post(BATCH_URL, json=batch_response((200, "id-a")))

    assert test_connector.push_events_to_intakes(["\ud800"], sync=True) == ["id-a"]
