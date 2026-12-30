import datetime
import json
import time
from datetime import UTC, timedelta
from functools import partialmethod
from http.server import HTTPServer
from pathlib import Path
from typing import ClassVar
from unittest.mock import PropertyMock, mock_open, patch

import botocore.exceptions
import pytest
import requests
import requests_mock
from pydantic import Field
from tenacity import wait_none

from sekoia_automation import SekoiaAutomationBaseModel
from sekoia_automation.exceptions import (
    EnvironmentRuntimeError,
    InvalidDirectoryError,
    SendEventError,
    TriggerConfigurationError,
)

# internal
from sekoia_automation.module import Module
from sekoia_automation.trigger import Trigger
from tests.conftest import TRIGGER_SECRETS
from tests.data.sample_module.sample import SampleModule


class DummyTrigger(Trigger):
    event: ClassVar[dict] = {}

    def run(self):
        self.send_event("test", self.event)


class ErrorTrigger(Trigger):
    ex = Exception()

    def run(self):
        raise self.ex


def test_token():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="token") as mock:
        assert trigger.token == "token"
    mock.assert_called_with(trigger.TOKEN_FILE_NAME)


def test_callback_url():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="callback") as mock:
        assert trigger.callback_url == "callback"
    mock.assert_called_with(trigger.CALLBACK_URL_FILE_NAME)


def test_secrets_url():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="secrets") as mock:
        assert trigger.secrets_url == "secrets"
    mock.assert_called_with(trigger.SECRETS_URL_FILE_NAME)


def test_intake_url():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="intake") as mock:
        assert trigger.intake_url == "intake"
    mock.assert_called_with(trigger.INTAKE_URL_FILE_NAME)


def test_logs_url():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="logs") as mock:
        assert trigger.logs_url == "logs"
    mock.assert_called_with(trigger.LOGS_URL_FILE_NAME)


def test_trigger_configuration():
    trigger = DummyTrigger()
    with (
        patch.object(Module, "load_config", return_value="trigger_conf") as mock,
        patch("sentry_sdk.set_context") as sentry_patch,
    ):
        assert trigger.configuration == "trigger_conf"
        sentry_patch.assert_called_with("trigger_configuration", "trigger_conf")
    mock.assert_called_with(trigger.TRIGGER_CONFIGURATION_FILE_NAME, "json")


def test_module_configuration():
    trigger = DummyTrigger()
    module_conf = {"conf_key": "conf_val"}
    with (
        patch.object(Module, "load_config", return_value=module_conf) as mock,
        patch("sentry_sdk.set_context") as sentry_patch,
    ):
        assert trigger.module.configuration == module_conf
        sentry_patch.assert_called_with("module_configuration", module_conf)
    mock.assert_called_with(Module.MODULE_CONFIGURATION_FILE_NAME, "json")


def test_module_community_uuid():
    trigger = DummyTrigger()
    with patch.object(Module, "load_config", return_value="some_uuid") as mock:
        assert trigger.module.community_uuid == "some_uuid"
    mock.assert_called_with(Module.COMMUNITY_UUID_FILE_NAME, non_exist_ok=True)


def test_send_event(mocked_trigger_logs):
    trigger = DummyTrigger()

    mocked_trigger_logs.post("http://sekoia-playbooks/callback")
    trigger.send_event("my_event", {"foo": "bar"})


@pytest.mark.parametrize("method", ["send_event", "send_normalized_event"])
def test_send_event_with_request_id(mocked_trigger_logs, method):
    trigger = DummyTrigger()
    callback = mocked_trigger_logs.post("http://sekoia-playbooks/callback")

    getattr(trigger, method)("my_event", {"foo": "bar"}, request_id="my-request-id")

    assert callback.last_request.json() == {
        "name": "my_event",
        "event": {"foo": "bar"},
        "request_id": "my-request-id",
    }


def test_send_event_default_request_id_is_unique(mocked_trigger_logs):
    trigger = DummyTrigger()
    callback = mocked_trigger_logs.post("http://sekoia-playbooks/callback")

    trigger.send_event("my_event", {"foo": "bar"})
    trigger.send_event("my_event", {"foo": "bar"})

    request_ids = [request.json()["request_id"] for request in callback.request_history]
    assert all(request_ids)
    assert len(set(request_ids)) == 2


def test_send_event_4xx_error(mocked_trigger_logs):
    trigger = DummyTrigger()

    mocked_trigger_logs.post(
        "http://sekoia-playbooks/callback",
        status_code=401,
        json={"error": "Unauthorized"},
    )
    with pytest.raises(SendEventError):
        trigger.send_event("my_event", {"foo": "bar"})


def test_send_event_too_many_failures(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger._wait_exponent_base = 0

    mocked_trigger_logs.post(
        "http://sekoia-playbooks/callback",
        status_code=500,
        json={"error": "Unauthorized"},
    )
    with pytest.raises(SendEventError):
        trigger.send_event("my_event", {"foo": "bar"})


def test_send_event_timeout(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger._wait_exponent_base = 0

    mocked_trigger_logs.post(
        "http://sekoia-playbooks/callback", exc=requests.exceptions.Timeout
    )
    with pytest.raises(SendEventError):
        trigger.send_event("my_event", {"foo": "bar"})

    # Check that the request was retried 10 times and that the request_id is the same
    count = 0
    request_ids = set()
    for request in mocked_trigger_logs.request_history:
        if request.url == "http://sekoia-playbooks/callback":
            request_ids.add(request.json()["request_id"])
            count += 1
    assert count == 10
    assert len(request_ids) == 1


def test_trigger_execute(mocked_trigger_logs):
    class TestTrigger(Trigger):
        def run(self):
            raise NotImplementedError

    trigger = TestTrigger()

    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()

    with patch.object(Trigger, "send_event") as mock:
        DummyTrigger()._execute_once()
        mock.assert_called_with("test", {})


def test_trigger_configuration_setter():
    trigger = DummyTrigger()

    trigger.configuration = {"key1": "value1"}
    assert trigger.configuration == {"key1": "value1"}


def test_trigger_stop():
    trigger = DummyTrigger()
    assert trigger.running is True

    trigger.stop()
    assert trigger.running is False


def send_event_with_mock(
    name, event, directory, remove_directory=False, data_path=None
):
    trigger = DummyTrigger(data_path=data_path)

    mock = mock_open(read_data="token")
    mock_2 = mock_open(read_data="http://sekoia-playbooksapi/endpoint")
    mock.side_effect = [
        mock.return_value,
        mock_2.return_value,
    ]  # First call token and second url
    with (
        requests_mock.Mocker() as rmock,
        patch.object(Path, "is_file", return_value=True),
        patch.object(Path, "open", mock),
    ):
        rmock.post("http://sekoia-playbooksapi/endpoint")
        trigger.send_event(name, event, directory, remove_directory)

    return rmock


def test_trigger_directory_does_not_exist():
    with pytest.raises(InvalidDirectoryError):
        send_event_with_mock("test", {}, "directory")


def test_trigger_directory(storage, mocked_trigger_logs):
    trigger = DummyTrigger(data_path=storage)

    mocked_trigger_logs.post("http://sekoia-playbooks/callback")

    # Create a directory with some content
    dirpath = storage / "test_dir"
    dirpath.mkdir(parents=True)
    (dirpath / "test.txt").touch()

    # Send an event with an absolute path
    trigger.send_event("test", {}, dirpath)
    assert mocked_trigger_logs.last_request.json()["directory"] == "test_dir"

    # Send an event with a relative path
    trigger.send_event("test", {}, "test_dir")
    assert mocked_trigger_logs.last_request.json()["directory"] == "test_dir"

    # Make sure the directory still exists
    assert dirpath.exists()

    # Send an event with remove_directory set to True
    trigger.send_event("test", {}, "test_dir", remove_directory=True)
    assert mocked_trigger_logs.last_request.json()["directory"] == "test_dir"

    # Make sure the directory was deleted
    assert not dirpath.exists()


def test_trigger_event_normalization(mocked_trigger_logs):
    class TestResults(SekoiaAutomationBaseModel):
        field: str = "value"
        number: int = 0

    class TestTrigger(DummyTrigger):
        results_model = TestResults

    trigger = TestTrigger()

    with patch.object(trigger, "send_normalized_event") as send_normalized_event:
        # An empty event should use the default value
        trigger._execute_once()
        send_normalized_event.assert_called_with(
            "test", {"field": "value", "number": 0}, None, False, None
        )

        # The event value should be validated / coerced
        trigger.event = {"field": 42}
        trigger._execute_once()
        send_normalized_event.assert_called_with(
            "test", {"field": "42", "number": 0}, None, False, None
        )

        # Validation Errors should be raised when the event is wrong
        trigger.event = {"number": "NotANumber"}
        trigger._execute_once()

        log_request = mocked_trigger_logs.last_request.json()["logs"][0]
        assert log_request["level"] == "error"
        assert "Input should be a valid integer" in log_request["message"]


def test_trigger_configuration_as_model():
    class TestConfiguration(SekoiaAutomationBaseModel):
        number: int = 0

    class TestTrigger(DummyTrigger):
        configuration: TestConfiguration

    trigger = TestTrigger()

    # An empty configuration should use default values
    trigger.configuration = {}
    assert trigger.configuration.number == 0

    # The specified value should be validated / coerced
    trigger.configuration = {"number": "4"}
    assert trigger.configuration.number == 4

    # Validation errors should be raised if there is an issue with the configuration
    with pytest.raises(TriggerConfigurationError):
        trigger.configuration = {"number": "NotANumber"}


def test_trigger_log(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    assert mocked_trigger_logs.call_count == 0

    trigger.log("test message", "info")
    assert mocked_trigger_logs.call_count == 1
    log_request = mocked_trigger_logs.last_request.json()["logs"][0]
    assert log_request["date"] is not None
    assert log_request["level"] == "info"
    assert log_request["message"] == "test message"


def test_trigger_log_rate_limit(mocked_trigger_logs):
    trigger = DummyTrigger()
    trigger.LOGS_MAX_BATCH_SIZE = 0

    assert mocked_trigger_logs.call_count == 0

    trigger.log("test message", "info")
    trigger.log("test message", "info")
    assert mocked_trigger_logs.call_count == 1
    assert len(mocked_trigger_logs.last_request.json()["logs"]) == 1

    # Check that changing the rate limit allows more logs
    mocked_trigger_logs.reset()
    trigger._rate_limited_logs.clear()
    old_rate = DummyTrigger.LOGS_RATE_LIMIT
    DummyTrigger.LOGS_RATE_LIMIT = {
        "info": 0,
    }

    trigger.log("test message", "info")
    trigger.log("test message", "info")
    assert mocked_trigger_logs.call_count == 2
    DummyTrigger.LOGS_RATE_LIMIT = old_rate


def test_trigger_log_severity(mocked_trigger_logs):
    trigger = DummyTrigger()

    assert mocked_trigger_logs.call_count == 0

    trigger.log("test message", "info")
    assert mocked_trigger_logs.call_count == 0
    trigger.log("error message", "error")
    assert mocked_trigger_logs.call_count == 1

    log = mocked_trigger_logs.last_request.json()["logs"][0]
    assert log["date"] is not None
    assert log["level"] == "info"
    assert log["message"] == "test message"

    log = mocked_trigger_logs.last_request.json()["logs"][1]
    assert log["level"] == "error"


def test_trigger_log_batch_full(mocked_trigger_logs):
    trigger = DummyTrigger()

    for i in range(trigger.LOGS_MAX_BATCH_SIZE):
        assert mocked_trigger_logs.call_count == 0
        trigger.log(f"test message {i}", "info")

    assert mocked_trigger_logs.call_count == 1
    logs = mocked_trigger_logs.last_request.json()["logs"]
    assert len(logs) == trigger.LOGS_MAX_BATCH_SIZE


def test_trigger_log_time_elapsed(mocked_trigger_logs):
    DummyTrigger.LOGS_MAX_DELTA = 0.01
    trigger = DummyTrigger()
    trigger._logs_timer.start()

    trigger.log("test message", "info")
    try:
        assert mocked_trigger_logs.call_count == 0
        time.sleep(0.1)
        assert mocked_trigger_logs.call_count == 1

        logs = mocked_trigger_logs.last_request.json()["logs"]
        assert len(logs) == 1
    finally:
        trigger.stop()


def test_trigger_log_retry(mocked_trigger_logs):
    trigger = DummyTrigger()

    # Simulate an error followed by a success
    mocked_trigger_logs.register_uri(
        "POST",
        "http://sekoia-playbooks/logs",
        [{"status_code": 503}, {"status_code": 200}],
    )

    # Make sure we are retrying log registrations
    assert mocked_trigger_logs.call_count == 0
    trigger._send_logs_to_api.retry.wait = wait_none()
    trigger.log("test message", "error")

    assert mocked_trigger_logs.call_count == 2


@patch.object(Trigger, "_get_secrets_from_server", return_value=({}, {}))
def test_configuration_errors_are_critical(_, mocked_trigger_logs):
    class TestTrigger(Trigger):
        raised = False

        def run(self):
            if self.raised:
                raise SystemExit
            else:
                self.raised = True
                raise TriggerConfigurationError

    trigger = TestTrigger()
    trigger._STOP_EVENT_WAIT = 0.001
    with (
        pytest.raises(SystemExit),
        patch.object(Module, "load_config", return_value={}),
    ):
        trigger.execute()

    # configuration errors are directly considered to be critical
    assert mocked_trigger_logs.call_count == 2
    assert mocked_trigger_logs.request_history[0].json()["logs"][0]["level"] == "error"
    assert (
        mocked_trigger_logs.request_history[1].json()["logs"][0]["level"] == "critical"
    )
    trigger.stop()


@patch.object(Trigger, "_get_secrets_from_server", return_value=({}, {}))
def test_too_many_errors_critical_log(_, mocked_trigger_logs):
    class TestTrigger(Trigger):
        raised = False

        def run(self):
            if self.raised:
                raise SystemExit
            else:
                self.raised = True
                raise ValueError

    trigger = TestTrigger()
    trigger._error_count = 4
    trigger._startup_time = datetime.datetime.now(UTC).replace(tzinfo=None) - timedelta(
        hours=1
    )
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=5)
    trigger._STOP_EVENT_WAIT = 0.001
    with (
        pytest.raises(SystemExit),
        patch.object(Module, "load_config", return_value={}),
    ):
        trigger.execute()

    # 5th error triggers a critical log
    assert mocked_trigger_logs.call_count == 2
    assert mocked_trigger_logs.request_history[0].json()["logs"][0]["level"] == "error"
    assert (
        mocked_trigger_logs.request_history[1].json()["logs"][0]["level"] == "critical"
    )
    trigger.stop()


def test_trigger_log_critical_only_once(mocked_trigger_logs):
    trigger = DummyTrigger()
    # Make sure we are retrying log registrations
    assert mocked_trigger_logs.call_count == 0
    trigger.log("test message", "critical")
    trigger.log("test message", "critical")
    assert mocked_trigger_logs.call_count == 2
    assert (
        mocked_trigger_logs.request_history[0].json()["logs"][0]["level"] == "critical"
    )
    assert mocked_trigger_logs.request_history[1].json()["logs"][0]["level"] == "error"


@patch.object(
    Trigger,
    "secrets_url",
    new_callable=PropertyMock,
    return_value="http://sekoia-playbooks/secrets",
)
@patch.object(Trigger, "token", return_value="secure_token")
def test_get_secrets(_, __):
    trigger = ErrorTrigger(SampleModule())
    trigger.ex = SystemExit

    with (
        requests_mock.Mocker() as rmock,
        patch.object(
            Module,
            "load_config",
            return_value={
                "module_field": "foo",
                "api_key": "encrypted",
                "password": "secret",
            },
        ),
    ):
        rmock.get("http://sekoia-playbooks/secrets", json={"value": TRIGGER_SECRETS})

        with pytest.raises(SystemExit):
            trigger.execute()

        assert rmock.call_count == 1
        assert trigger._secrets == TRIGGER_SECRETS
        trigger.stop()


def test_get_secrets_http_error_retries(mocked_trigger_logs):
    trigger = DummyTrigger()
    # Avoid long waits during the test
    trigger._get_secrets_from_server.retry.wait = wait_none()
    trigger._send_logs_to_api.retry.wait = wait_none()

    mocked_trigger_logs.register_uri(
        "GET",
        "http://sekoia-playbooks/secrets",
        status_code=500,
    )

    with pytest.raises(requests.HTTPError):
        trigger._get_secrets_from_server()

    get_calls = [r for r in mocked_trigger_logs.request_history if r.method == "GET"]
    assert len(get_calls) == 10


class _NodeSecretConfiguration(SekoiaAutomationBaseModel):
    host: str = "host"
    token: str = Field(default="", json_schema_extra={"secret": True})


class NodeSecretTrigger(DummyTrigger):
    configuration: _NodeSecretConfiguration


@patch.object(Trigger, "token", new_callable=PropertyMock, return_value="secure_token")
@patch.object(
    Trigger,
    "secrets_url",
    new_callable=PropertyMock,
    return_value="http://sekoia-playbooks/secrets",
)
def test_get_secrets_from_server_stores_node_value(_, __):
    # node_value's keys are computed server-side from the trigger's declared
    # secrets, so the SDK trusts them as-is instead of figuring out locally
    # which fields are secret.
    trigger = DummyTrigger()
    with requests_mock.Mocker() as rmock:
        rmock.get(
            "http://sekoia-playbooks/secrets",
            json={
                "value": {"module_secret": "foo"},
                "node_value": {"token": "real-secret"},
            },
        )
        secrets, node_secrets = trigger._get_secrets_from_server()

    assert secrets == {"module_secret": "foo"}
    assert node_secrets == {"token": "real-secret"}


@patch.object(Trigger, "token", new_callable=PropertyMock, return_value="secure_token")
@patch.object(
    Trigger,
    "secrets_url",
    new_callable=PropertyMock,
    return_value="http://sekoia-playbooks/secrets",
)
def test_get_secrets_from_server_called_regardless_of_module_secrets(_, __):
    # No secret is declared anywhere (module or node): the endpoint is
    # still called, unconditionally.
    trigger = DummyTrigger()
    with requests_mock.Mocker() as rmock:
        matcher = rmock.get("http://sekoia-playbooks/secrets", json={"value": {}})
        _, node_secrets = trigger._get_secrets_from_server()

    assert matcher.call_count == 1
    assert node_secrets == {}


@patch.object(Trigger, "token", new_callable=PropertyMock, return_value="secure_token")
@patch.object(
    Trigger,
    "secrets_url",
    new_callable=PropertyMock,
    return_value="http://sekoia-playbooks/secrets",
)
def test_apply_node_secrets_overlays_resolved_values_on_model_configuration(_, __):
    trigger = NodeSecretTrigger()
    trigger._node_secrets = {"token": "real-secret"}
    with (
        patch.object(
            Module, "load_config", return_value={"host": "host", "token": "*****"}
        ),
        patch("sekoia_automation.trigger.sentry_sdk.set_context") as sentry,
    ):
        trigger._apply_node_secrets()

    assert trigger.configuration.token == "real-secret"
    assert trigger.configuration.host == "host"
    # The resolved secret must never reach the observability context.
    sentry.assert_called_with(
        "trigger_configuration", {"host": "host", "token": "*****"}
    )


def test_apply_node_secrets_overlays_resolved_values_on_dict_configuration():
    # A trigger without a configuration model (a plain dict) is overlaid the same way.
    trigger = DummyTrigger()
    trigger._node_secrets = {"token": "real-secret"}
    with (
        patch.object(
            Module, "load_config", return_value={"host": "host", "token": "*****"}
        ),
        patch("sekoia_automation.trigger.sentry_sdk.set_context") as sentry,
    ):
        trigger._apply_node_secrets()

    assert trigger.configuration == {"host": "host", "token": "real-secret"}
    # The Sentry context must hold a copy: the in-place overlay of the resolved
    # secret must not reach it.
    sentry.assert_called_with(
        "trigger_configuration", {"host": "host", "token": "*****"}
    )


def test_apply_node_secrets_noop_without_resolved_secrets():
    # No node secrets were resolved (older platform not serving node_value
    # yet, or the trigger declares none): the config file is never loaded.
    trigger = DummyTrigger()
    with patch.object(Module, "load_config") as mocked_load_config:
        trigger._apply_node_secrets()

    mocked_load_config.assert_not_called()


@pytest.fixture()
def monitored_trigger():
    trigger = DummyTrigger()
    # The liveness server checks for a shutdown request every 0.5 seconds by
    # default: check more often, so that stopping it does not slow down the tests
    with patch.object(
        HTTPServer,
        "serve_forever",
        partialmethod(HTTPServer.serve_forever, poll_interval=0.01),
    ):
        trigger.start_monitoring()
    try:
        yield trigger
    finally:
        trigger.stop_monitoring()


def test_trigger_liveness(monitored_trigger):
    res = requests.get("http://127.0.0.1:8000/health")
    assert res.status_code == 200


def test_trigger_liveness_error(monitored_trigger, mocked_trigger_logs):
    monitored_trigger.seconds_without_events = 1
    monitored_trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - datetime.timedelta(seconds=60)
    mocked_trigger_logs.register_uri(
        "GET", "http://127.0.0.1:8000/health", real_http=True
    )
    res = requests.get("http://127.0.0.1:8000/health")
    assert res.status_code == 500
    data = res.json()
    assert data["seconds_without_events_threshold"] == 1
    assert data["last_events_time"] is not None
    assert data["error_count"] is not None


def test_trigger_liveness_heartbeat_error(monitored_trigger, mocked_trigger_logs):
    monitored_trigger.last_heartbeat_threshold = 1
    monitored_trigger._last_heartbeat = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - datetime.timedelta(seconds=60)
    mocked_trigger_logs.register_uri(
        "GET", "http://127.0.0.1:8000/health", real_http=True
    )
    res = requests.get("http://127.0.0.1:8000/health")
    assert res.status_code == 500
    data = res.json()
    assert data["last_heartbeat_threshold"] == 1
    assert data["last_heartbeat"] is not None
    assert data["error_count"] is not None


def test_trigger_liveness_not_found(monitored_trigger):
    res = requests.get("http://127.0.0.1:8000/wrong")
    assert res.status_code == 404


def test_trigger_s3_connection_error(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = botocore.exceptions.ConnectionError(error="Err")

    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 0


def test_trigger_s3_server_error_int(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = botocore.exceptions.ClientError({"Error": {"Code": 500}}, "foo")
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 0


def test_trigger_s3_server_error_str(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = botocore.exceptions.ClientError(
        {"Error": {"Code": "ServiceUnavailable"}}, "foo"
    )
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 0


def test_trigger_s3_client_error_int(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = botocore.exceptions.ClientError({"Error": {"Code": 400}}, "foo")
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
        assert mocked_trigger_logs.call_count == 1
    assert trigger._error_count == 1


def test_trigger_s3_client_error_str(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = botocore.exceptions.ClientError(
        {"Error": {"Code": "NoSuchBucket"}}, "foo"
    )
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 1


def test_trigger_send_server_error(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = SendEventError("Server error", 500)
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 0


def test_trigger_send_client_error(mocked_trigger_logs):
    trigger = ErrorTrigger()
    trigger.ex = SendEventError("Client error", 400)
    with patch("sentry_sdk.capture_exception") as sentry_patch:
        trigger._execute_once()
        sentry_patch.assert_called()
        assert mocked_trigger_logs.called is True
    assert trigger._error_count == 1


def test_is_error_critical_errors():
    trigger = DummyTrigger()
    assert trigger._is_error_critical() is False
    trigger._error_count = 5
    assert trigger._is_error_critical() is False
    trigger._startup_time = datetime.datetime.now(UTC).replace(tzinfo=None) - timedelta(
        hours=1
    )
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=9)
    assert trigger._is_error_critical() is True


def test_is_error_critical_time_since_last_event():
    trigger = DummyTrigger()
    trigger._error_count = 5

    # Trigger that has been running for a long time
    trigger._startup_time = datetime.datetime(year=2021, month=1, day=1)
    assert trigger._is_error_critical() is False
    # Time without events is capped to 24 hours
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=23)
    assert trigger._is_error_critical() is False
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=24)
    assert trigger._is_error_critical() is True

    # Trigger that just started and already has 5 errors without sending any event
    trigger = DummyTrigger()
    trigger._error_count = 5
    assert trigger._is_error_critical() is False
    trigger._startup_time = datetime.datetime.now(UTC).replace(tzinfo=None) - timedelta(
        hours=1
    )
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=5)
    assert trigger._is_error_critical() is True

    # Trigger that has been running for 1 day should exit after 5 hours of errors
    trigger._last_events_time = datetime.datetime.now(UTC).replace(tzinfo=None)
    trigger._startup_time = datetime.datetime.now(UTC).replace(tzinfo=None) - timedelta(
        days=1
    )
    assert trigger._is_error_critical() is False
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=1)
    assert trigger._is_error_critical() is False
    trigger._last_events_time = datetime.datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(hours=5)
    assert trigger._is_error_critical() is True


def _write_descriptor(directory: Path, name: str, content: object) -> None:
    (directory / name).write_text(json.dumps(content))


@pytest.fixture
def descriptors_directory(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _trigger_with_command(command: str | None) -> DummyTrigger:
    trigger = DummyTrigger()
    trigger.module._command = command
    return trigger


def test_scalability_labels_from_connector_descriptor(descriptors_directory: Path):
    _write_descriptor(
        descriptors_directory,
        "connector_foo.json",
        {
            "docker_parameters": "foo",
            "labels": {"scalable_horizontally": True, "scalable_vertically": False},
        },
    )
    _write_descriptor(
        descriptors_directory,
        "trigger_foo.json",
        {
            "docker_parameters": "foo",
            "labels": {"scalable_horizontally": False, "scalable_vertically": True},
        },
    )

    trigger = _trigger_with_command("foo")

    assert trigger.descriptor_labels == {
        "scalable_horizontally": True,
        "scalable_vertically": False,
    }
    assert trigger.scalability_labels == {
        "scalable_horizontally": "true",
        "scalable_vertically": "false",
    }


@pytest.mark.parametrize("connector_labels", [None, {}, "invalid"])
def test_scalability_labels_fallback_to_trigger_descriptor(
    descriptors_directory: Path, connector_labels
):
    connector: dict = {"docker_parameters": "foo"}
    if connector_labels is not None:
        connector["labels"] = connector_labels
    _write_descriptor(descriptors_directory, "connector_foo.json", connector)
    _write_descriptor(
        descriptors_directory,
        "trigger_foo.json",
        {
            "docker_parameters": "foo",
            "labels": {"scalable_horizontally": False, "scalable_vertically": True},
        },
    )

    assert _trigger_with_command("foo").scalability_labels == {
        "scalable_horizontally": "false",
        "scalable_vertically": "true",
    }


def test_scalability_labels_select_descriptor_matching_command(
    descriptors_directory: Path,
):
    _write_descriptor(
        descriptors_directory,
        "connector_bar.json",
        {
            "docker_parameters": "bar",
            "labels": {"scalable_horizontally": False, "scalable_vertically": False},
        },
    )
    _write_descriptor(
        descriptors_directory,
        "connector_foo.json",
        {
            "docker_parameters": "foo",
            "labels": {"scalable_horizontally": True, "scalable_vertically": True},
        },
    )

    assert _trigger_with_command("foo").scalability_labels == {
        "scalable_horizontally": "true",
        "scalable_vertically": "true",
    }


def test_scalability_labels_ignore_invalid_descriptors(descriptors_directory: Path):
    (descriptors_directory / "connector_broken.json").write_text("{not json")
    _write_descriptor(descriptors_directory, "connector_list.json", ["foo"])
    _write_descriptor(
        descriptors_directory,
        "trigger_foo.json",
        {"docker_parameters": "foo", "labels": {"scalable_horizontally": "True"}},
    )

    assert _trigger_with_command("foo").scalability_labels == {
        "scalable_horizontally": "true",
        "scalable_vertically": "false",
    }


@pytest.mark.parametrize("command", [None, "unknown"])
def test_scalability_labels_default_to_non_scalable(
    descriptors_directory: Path, command
):
    _write_descriptor(
        descriptors_directory,
        "connector_foo.json",
        {
            "docker_parameters": "foo",
            "labels": {"scalable_horizontally": True, "scalable_vertically": True},
        },
    )

    trigger = _trigger_with_command(command)

    assert trigger.descriptor_labels == {}
    assert trigger.scalability_labels == {
        "scalable_horizontally": "false",
        "scalable_vertically": "false",
    }


class _SettingsWithoutBaseDirectory:
    @property
    def base_directory(self) -> Path:
        raise EnvironmentRuntimeError("no base directory")


def test_scalability_labels_unknown_base_directory():
    trigger = _trigger_with_command("foo")
    # Only break the settings of this module, not the Settings class globally
    trigger.module._settings = _SettingsWithoutBaseDirectory()  # type: ignore[assignment]

    assert trigger.scalability_labels == {
        "scalable_horizontally": "false",
        "scalable_vertically": "false",
    }
