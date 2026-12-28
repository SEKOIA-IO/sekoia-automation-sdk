import json
import signal
import time
from abc import abstractmethod
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cached_property
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any, ClassVar
from uuid import uuid4

import botocore.exceptions
import sentry_sdk
from cachetools import TLRUCache
from pydantic import BaseModel
from requests import HTTPError, Timeout
from tenacity import (
    RetryCallState,
    retry,
    stop_after_attempt,
    stop_any,
    wait_exponential,
)
from tenacity.stop import stop_base

from sekoia_automation.exceptions import (
    InvalidDirectoryError,
    ModuleConfigurationError,
    SendEventError,
    TriggerConfigurationError,
)
from sekoia_automation.metrics import PrometheusExporterThread, make_exporter
from sekoia_automation.module import LogLevelStr, Module, ModuleItem
from sekoia_automation.timer import RepeatedTimer
from sekoia_automation.utils import (
    capture_retry_error,
    get_annotation_for,
    get_as_model,
    validate_with_model,
)

SCALABILITY_LABEL_NAMES = ("scalable_horizontally", "scalable_vertically")


def _wait_before_logs_retry(retry_state: RetryCallState) -> None:
    """Wait before the next attempt to send logs, less if the trigger is exiting."""
    trigger: Trigger = retry_state.args[0]
    seconds = retry_state.next_action.sleep if retry_state.next_action else 0
    if trigger._logs_flushing.is_set():
        time.sleep(min(seconds, trigger._logs_flush_remaining_time()))
    else:
        trigger._logs_flushing.wait(seconds)


def _no_sleep(_seconds: float) -> None:
    """Replace the sleep of tenacity when `before_sleep` already waits."""


class _LogsFlushExpired(stop_base):
    """Stop the retries once the time given to the last logs is over."""

    def __call__(self, retry_state: RetryCallState) -> bool:
        trigger: Trigger = retry_state.args[0]
        return (
            trigger._logs_flushing.is_set()
            and trigger._logs_flush_remaining_time() <= 0
        )


class Trigger(ModuleItem):
    configuration_model: BaseModel | None = None

    TRIGGER_CONFIGURATION_FILE_NAME = "trigger_configuration"

    # Number of seconds without sent events after which
    # the trigger is considered in error.
    # 0 means that the trigger is never considered in error
    seconds_without_events = 0
    # Limit in seconds since the last heartbeat to consider the trigger in error.
    # 0 means that the trigger is never considered in error
    last_heartbeat_threshold = 0
    LIVENESS_PORT_FILE_NAME = "liveness_port"
    METRICS_PORT_FILE_NAME = "metrics_port"

    LOGS_MAX_BATCH_SIZE = 50
    LOGS_MAX_DELTA = 5  # seconds
    # Logs kept while the logs API is unavailable. Beyond, the oldest are dropped.
    _LOGS_MAX_QUEUE_SIZE = 1000
    # Time given to the last logs to be sent when the trigger exits, in seconds.
    # Must fit, with `on_shutdown()`, in the grace period of Kubernetes (30 seconds).
    _LOGS_FLUSH_TIMEOUT = 10

    # Rate limit in seconds for logs
    LOGS_RATE_LIMIT: ClassVar[dict[str, int]] = {
        "debug": 60,
        "info": 60,
        "warning": 60,
        "error": 60,
        "critical": 0,
    }

    # Time to wait for stop event to be received
    _STOP_EVENT_WAIT = 120

    def __init__(self, module: Module | None = None, data_path: Path | None = None):
        super().__init__(module, data_path)
        self._configuration: dict | BaseModel | None = None
        self._error_count = 0
        self._last_events_time = datetime.now(UTC).replace(tzinfo=None)
        self._last_heartbeat = datetime.now(UTC).replace(tzinfo=None)
        self._startup_time = datetime.now(UTC).replace(tzinfo=None)
        sentry_sdk.set_tag("item_type", "trigger")
        self._secrets: dict[str, Any] = {}
        self._node_secrets: dict[str, Any] = {}
        self._stop_event = Event()
        self._critical_log_sent = False
        self._rate_limited_logs = TLRUCache(4096, self.log_ttl)
        # Logs waiting to be sent. `log()` can run in any thread, or in a signal handler
        # that interrupted it: it appends to this list without a lock, atomically.
        self._logs: list[dict] = []
        self._logs_dropped = 0
        # Held to remove logs from the list, or put them back. Never during a request,
        # and `log()` never waits for it. Reentrant, for a signal handler.
        self._logs_queue_lock = RLock()
        # Held during a request to the logs API, so never acquire it in `log()`
        self._logs_send_lock = RLock()
        # Set once the trigger exits, with the time at which it stops sending logs
        self._logs_flushing = Event()
        self._logs_flush_deadline = 0.0

        # Look the method up at each call, as it can be replaced on the instance
        self._logs_timer = RepeatedTimer(
            self.LOGS_MAX_DELTA, lambda: self._send_logs_to_api()
        )

        # Register signal to terminate thread
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)

        self._liveness_server = None
        self._exporter = None

    @retry(
        reraise=True,
        wait=wait_exponential(max=10),
        stop=stop_after_attempt(10),
        retry_error_callback=capture_retry_error,
    )
    def _get_secrets_from_server(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """
        Calls the API to fetch this trigger's secrets: its module's secrets (``value``)
        and its own, node-level secrets (``node_value``).

        ``node_value`` is keyed exactly as declared in the trigger manifest's
        ``arguments.secrets`` (computed server-side), so the SDK trusts those keys as-is
        instead of independently figuring out which configuration fields are secret.

        Returns:
            tuple[dict[str, Any], dict[str, Any]]: the module-level secrets and the
            node-level secrets, for ``_apply_node_secrets`` to overlay.
        """
        secrets: dict[str, Any] = {}
        node_secrets: dict[str, Any] = {}
        try:
            response = self._api_session.get(
                self.secrets_url,
                headers=self._headers,
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
            secrets = data.get("value", {})
            node_secrets = data.get("node_value") or {}
        except HTTPError as exception:
            self._log_request_error(exception)
            raise
        return secrets, node_secrets

    def _apply_node_secrets(self) -> None:
        """Overlay the trigger's own (node-level) secrets onto its configuration.

        The secrets were resolved by ``_get_secrets_from_server`` and stored on
        ``self._node_secrets``. If none were resolved (older platform not serving
        ``node_value`` yet, or the trigger declares none), the configuration file's own
        values (placeholders or not) are kept untouched.
        """
        resolved = {
            key: value for key, value in self._node_secrets.items() if value is not None
        }
        if not resolved:
            return

        # Overlay onto the loaded configuration in place (like Module.set_secrets), so
        # resolved secrets never go through the setter and never reach the Sentry
        # context (which only sees the sanitized configuration file).
        configuration = self.configuration
        if isinstance(configuration, BaseModel):
            for key, value in resolved.items():
                setattr(configuration, key, value)
        elif isinstance(configuration, dict):
            configuration.update(resolved)

    def stop(self, *args, **kwargs) -> None:  # noqa: ARG002
        """
        Engage the trigger exit
        """
        self._stop_event.set()
        self._logs_timer.stop()

    @property
    def running(self) -> bool:
        """
        Return if the trigger is still active or not
        """
        return not self._stop_event.is_set()

    @cached_property
    def descriptor_labels(self) -> dict[str, Any]:
        """
        Get the labels declared in the descriptor of the running trigger/connector.
        """

        command = self.module.command
        if not command:
            return {}

        try:
            base_directory = self.module._settings.base_directory
        except Exception as e:
            self.log(
                message=f"Unable to locate the descriptors to read the labels: {e}",
                level="warning",
            )
            return {}

        sorted_connectors_descriptors = sorted(base_directory.glob("connector_*.json"))
        sorted_triggers_descriptors = sorted(base_directory.glob("trigger_*.json"))
        descriptors = sorted_connectors_descriptors + sorted_triggers_descriptors

        for descriptor in descriptors:
            try:
                data = json.loads(descriptor.read_bytes())
            except (OSError, ValueError):
                continue

            if not isinstance(data, dict) or data.get("docker_parameters") != command:
                continue

            labels = data.get("labels")
            if isinstance(labels, dict) and labels:
                return labels

        return {}

    @cached_property
    def scalability_labels(self) -> dict[str, str]:
        """
        Get the scalability labels of the running trigger/connector
        """
        return {
            name: str(
                str(self.descriptor_labels.get(name, False)).lower() == "true"
            ).lower()
            for name in SCALABILITY_LABEL_NAMES
        }

    @property
    def configuration(self) -> dict | BaseModel | None:
        if self._configuration is None:
            self.configuration = self.module.load_config(
                self.TRIGGER_CONFIGURATION_FILE_NAME, "json"
            )

        return self._configuration

    @configuration.setter
    def configuration(self, configuration: dict) -> None:
        """
        Set the trigger configuration.

        Args:
            configuration: dict
        """
        try:
            self._configuration = get_as_model(
                get_annotation_for(self.__class__, "configuration"), configuration
            )
        except Exception as e:
            raise TriggerConfigurationError(str(e))

        if isinstance(self._configuration, BaseModel):
            sentry_sdk.set_context(
                "trigger_configuration", self._configuration.model_dump()
            )
        elif isinstance(self._configuration, dict):
            sentry_sdk.set_context("trigger_configuration", dict(self._configuration))
        elif self._configuration:
            sentry_sdk.set_context("trigger_configuration", self._configuration)

    def _execute_once(self) -> None:
        try:
            self.run()
        # Configuration errors are considered to be critical
        except (TriggerConfigurationError, ModuleConfigurationError) as e:
            self.log_exception(e)
            self.log("Configuration error", "critical")
        except (
            botocore.exceptions.ConnectionError,
            botocore.exceptions.HTTPClientError,
        ) as ex:
            # Error while communicating with the S3 storage
            # Don't increment the error count because this is an internal issue
            self.log_exception(ex)
        except botocore.exceptions.ClientError as ex:
            self._handle_s3_exception(ex)
        except SendEventError as ex:
            self._handle_send_event_exception(ex)
        except Exception as ex:
            self._handle_trigger_exception(ex)
        if self._critical_log_sent:
            # Prevent the trigger from running
            # and creating other errors until it is stopped
            self._stop_event.wait(self._STOP_EVENT_WAIT)

    def execute(self) -> None:
        self._logs_flushing.clear()
        try:
            self._ensure_data_path_set()
            # Always restart the trigger, except if the error seems to be unrecoverable
            self._secrets, self._node_secrets = self._get_secrets_from_server()
            self.module.set_secrets(self._secrets)
            self._apply_node_secrets()
            self._logs_timer.start()
            while not self._stop_event.is_set():
                try:
                    self._execute_once()
                except Exception:  # pragma: no cover
                    # Exception are handled in `_execute_once` but in case
                    # an error occurred while handling an error we catch everything
                    pass
        finally:
            # Send remaining logs if any
            self._flush_logs()

    def _flush_logs(self) -> None:
        """
        Send the remaining logs before the trigger exits, for a limited time.

        The thread of the timer sends them, as it may already be sending some.
        """
        self._logs_timer.stop()
        self._logs_flush_deadline = time.monotonic() + self._LOGS_FLUSH_TIMEOUT
        self._logs_flushing.set()
        if not self._logs_timer.flush(self._LOGS_FLUSH_TIMEOUT) or self._logs:
            self._logger.warning("Some logs could not be sent before exiting")

    def _logs_flush_remaining_time(self) -> float:
        return max(0.0, self._logs_flush_deadline - time.monotonic())

    def heartbeat(self):
        """
        Mark the trigger as alive.
        """
        self._last_heartbeat = datetime.now(UTC).replace(tzinfo=None)

    def _rm_tree(self, path: Path) -> None:
        """
        Delete a directory and its children.

        Args:
            path: Path: The directory to delete
        """
        # iter over children
        for child in path.iterdir():
            # if file, remove it
            if child.is_file():
                child.unlink()
            else:
                # explore the directory to remove children
                self._rm_tree(child)

        # remove the directory (only ones that still exists)
        if path.exists():
            path.rmdir()

    @contextmanager
    def _ensure_directory(
        self, directory: str | None = None, remove_directory: bool = False
    ) -> Generator[str | None, None, None]:
        """
        Make sure the directory exists.

        Args:
            directory: str | None
            remove_directory: bool

        Raises:
            InvalidDirectoryError: If the directory doesn't exist

        Returns:
            Generator[str | None, None, None]:
        """
        if directory:
            # This will work for both relative and absolute path
            directory_path = self.data_path.joinpath(directory)
            if not directory_path.is_dir():
                raise InvalidDirectoryError()

            # Make sure we send a relative directory
            try:
                yield directory_path.relative_to(self.data_path).as_posix()
            finally:
                # Remove directory if needed
                if remove_directory:
                    self._rm_tree(directory_path)
        else:
            yield None

    def send_normalized_event(
        self,
        event_name: str,
        event: dict,
        directory: str | None = None,
        remove_directory: bool = False,
    ) -> None:
        """
        Send a normalized event to Sekoia.io so that it triggers a playbook run.

        Args:
            event_name: str
            event: dict
            directory: str | None
            remove_directory: bool
        """
        # Reset the consecutive error count
        self._error_count = 0
        self._last_events_time = datetime.now(UTC).replace(tzinfo=None)

        # Add request_id to the data to be able to track the request
        data = {"name": event_name, "event": event, "request_id": str(uuid4())}

        with self._ensure_directory(directory, remove_directory) as directory_location:
            if directory_location:
                data["directory"] = directory_location

            self._send_request(data)

    def send_event(
        self,
        event_name: str,
        event: dict | BaseModel,
        directory: str | None = None,
        remove_directory: bool = False,
    ) -> None:
        """
        Send an event to Sekoia.io so that it triggers playbook runs.

        Makes sure `results_model` is used to validate/coerce the event if present

        Args:
            event_name: str
            event: dict
            directory: str | None
            remove_directory: bool
        """
        return self.send_normalized_event(
            event_name,
            validate_with_model(self.results_model, event),
            directory,
            remove_directory,
        )

    def log_exception(self, exception: Exception, **kwargs):
        super().log_exception(exception, **kwargs)
        # Send error to the API
        message = kwargs.get("message", "An exception occurred")
        self.log(f"{message}\n{exception}", level="error", propagate=False)

    def log_ttl(self, _key: str, _, now):
        ttu = self.LOGS_RATE_LIMIT.get(_key.split(":")[0], 0)
        return now + ttu

    def log(self, message: str, level: LogLevelStr = "info", *args, **kwargs) -> None:
        """
        Log a message and queue it for the logs API.

        Never waits for that API: a background thread sends the logs, at once for an
        error, a critical log or a full batch.
        """
        if level == "critical" and self._critical_log_sent:
            #  Prevent sending multiple critical errors
            level = "error"

        if kwargs.pop("propagate", True):
            super().log(message, level, *args, **kwargs)

        # Check rate limit
        key = f"{level.lower()}:{message}"
        if self._rate_limited_logs.get(key):
            return
        self._rate_limited_logs[key] = True

        self._logs.append(
            {
                "date": datetime.now(UTC).replace(tzinfo=None).isoformat(),
                "level": level,
                "message": message,
            }
        )
        self._drop_oldest_logs()

        if level == "critical":
            self._critical_log_sent = True

        if (
            level in ["error", "critical"]  # Don't wait for error or critical logs
            or len(self._logs) >= self.LOGS_MAX_BATCH_SIZE  # batch is full
        ):
            self._logs_timer.wake()

    def _drop_oldest_logs(self) -> None:
        """
        Drop the oldest logs beyond the limit, except the critical one: it is only sent
        once, and the platform relies on it to stop the trigger.
        """
        if not self._logs_queue_lock.acquire(blocking=False):
            # Another thread is already dropping logs, or taking them to send them: the
            # few logs beyond the limit are dropped by the next call
            return
        try:
            while len(self._logs) > self._LOGS_MAX_QUEUE_SIZE:
                self._logs.pop(1 if self._logs[0]["level"] == "critical" else 0)
                self._logs_dropped += 1
        finally:
            self._logs_queue_lock.release()

    def _logs_request_timeout(self) -> float:
        """
        Time given to a request to the logs API, limited to the one left on exit

        Raises:
            Timeout: There is no time left
        """
        if not self._logs_flushing.is_set():
            return 30
        if (remaining := self._logs_flush_remaining_time()) <= 0:
            raise Timeout("No time left to send the last logs")
        return min(30, remaining)

    @retry(
        reraise=True,
        wait=wait_exponential(max=10),
        stop=stop_any(stop_after_attempt(10), _LogsFlushExpired()),
        # Wait in `before_sleep`, which unlike `sleep` knows the trigger
        before_sleep=_wait_before_logs_retry,
        sleep=_no_sleep,
        retry_error_callback=capture_retry_error,
    )
    def _send_logs_to_api(self):
        """
        Send the queued logs in the calling thread, with retries: this can take minutes.
        """
        with self._logs_send_lock:
            with self._logs_queue_lock:
                # Only remove the logs taken: others may be added in the meantime
                logs = self._logs[:]
                del self._logs[: len(logs)]
                dropped = self._logs_dropped
            if not logs:
                return

            payload = logs
            if dropped:
                notice = {
                    "date": logs[0]["date"],
                    "level": "warning",
                    "message": f"{dropped} older logs were dropped "
                    "because they could not be sent",
                }
                payload = [notice, *logs]
            try:
                response = self._api_session.post(
                    self.logs_url,
                    json={"logs": payload},
                    headers=self._headers,
                    timeout=self._logs_request_timeout(),
                )
                response.raise_for_status()
            except Exception:
                # If the request failed, we put the logs back before the newer ones
                with self._logs_queue_lock:
                    self._logs[:0] = logs
                    self._drop_oldest_logs()
                raise
            with self._logs_queue_lock:
                self._logs_dropped -= dropped

    @abstractmethod
    def run(self) -> None:
        """
        Method that each trigger should implement to contain its logic.

        Should usually be an infinite loop, calling send_event when relevant.
        """

    def start_monitoring(self):
        # start the liveness server
        port = (
            self.module.load_config(self.LIVENESS_PORT_FILE_NAME, non_exist_ok=True)
            or 8000
        )
        LivenessHandler.trigger = self
        self._liveness_server = HTTPServer(("", int(port)), LivenessHandler)
        Thread(target=self._liveness_server.serve_forever, daemon=True).start()

        # start the metrics exporter
        metrics_port = (
            self.module.load_config(self.METRICS_PORT_FILE_NAME, non_exist_ok=True)
            or 8020
        )
        self._exporter = make_exporter(PrometheusExporterThread, int(metrics_port))
        self._exporter.start()

    def stop_monitoring(self):
        if self._liveness_server:
            self._liveness_server.shutdown()
            self._liveness_server.server_close()
            self._liveness_server = None

        # Stop the exporter
        if self._exporter:
            self._exporter.stop()
            self._exporter = None

    def is_alive(self) -> bool:
        """
        Return whether the trigger appears to be alive.

        This is based on the date of the last sent events
        compared to the `seconds_without_events` threshold
        or to the last heartbeat the trigger produced
        """
        if not self._events_alive():
            return False
        if not self._heartbeat_alive():
            return False
        return True

    def _events_alive(self) -> bool:
        delta = datetime.now(UTC).replace(tzinfo=None) - self._last_events_time
        if self.seconds_without_events <= 0 or delta < timedelta(
            seconds=self.seconds_without_events
        ):
            return True

        delta_seconds = delta.total_seconds()
        self.log(
            message=f"The trigger didn't send events for {delta_seconds} seconds, "
            "it will be restarted.",
            level="info",
        )
        return False

    def _heartbeat_alive(self) -> bool:
        heartbeat_delta = datetime.now(UTC).replace(tzinfo=None) - self._last_heartbeat
        if self.last_heartbeat_threshold <= 0 or heartbeat_delta < timedelta(
            seconds=self.last_heartbeat_threshold
        ):
            return True

        delta_seconds = heartbeat_delta.total_seconds()
        self.log(
            message=f"The trigger didn't produce heartbeat for {delta_seconds} seconds,"
            " it will be restarted.",
            level="error",
        )
        return False

    def liveness_context(self) -> dict:
        """Context returned when the health endpoint is requested."""
        return {
            "last_events_time": self._last_events_time.isoformat(),
            "last_heartbeat": self._last_heartbeat.isoformat(),
            "seconds_without_events_threshold": self.seconds_without_events,
            "last_heartbeat_threshold": self.last_heartbeat_threshold,
            "error_count": self._error_count,
        }

    def _handle_trigger_exception(self, e: Exception):
        self.log_exception(e)
        # Increase the consecutive error count
        self._error_count += 1

        # If there was more than 5 errors without any event being sent,
        # log a critical error.
        if self._is_error_critical():
            self.log(
                f"{self._error_count} successive uncatched errors", level="critical"
            )

    def _is_error_critical(self) -> bool:
        """
        Whether the next error should be considered as critical.

        A log can be critical if we got at least 5 consecutive errors
        and no critical logs have been already sent.
        Then a graceful period applies. This period depends on the time
        the trigger has been running.

        A trigger running for:
            * 1 hour  would exit after 12 minutes
            * 12 hours would exit after 3 hours
            * 1 day would exit after 5 hours
            * 2 days would exit after 10 hours
            * >=5 days would exit after 24 hours
        """
        if self._error_count < 5 or self._critical_log_sent:
            return False

        delta_since_last_event = (
            datetime.now(UTC).replace(tzinfo=None) - self._last_events_time
        ).total_seconds()
        delta_since_startup = min(
            datetime.now(UTC).replace(tzinfo=None) - self._startup_time,
            timedelta(days=5),
        ).total_seconds()
        if delta_since_startup < 1800:
            # Graceful 30 minutes period at startup
            return False
        return delta_since_startup / 5 <= delta_since_last_event

    def _handle_s3_exception(self, ex: botocore.exceptions.ClientError):
        """
        Handle errors coming from the S3 storage
        """
        error_code = ex.response.get("Error", {}).get("Code", 500)
        try:
            status_code = int(error_code)
        except ValueError:
            if error_code in [
                "InternalError",
                "ServiceUnavailable",
                "SlowDown",
                "503 SlowDown",
                "InsufficientCapacity",
            ]:
                status_code = 500
            else:
                status_code = 400
        if status_code < 500:
            # Let the exception follow the "normal flow"
            return self._handle_trigger_exception(ex)

        # We don't increment the error count because this is an internal issue
        self.log_exception(ex)

    def _handle_send_event_exception(self, ex: SendEventError):
        if ex.status_code >= 500:
            # We don't increment the error count because this is an internal issue
            self.log_exception(ex)
            return
        return self._handle_trigger_exception(ex)


class LivenessHandler(BaseHTTPRequestHandler):
    trigger: Trigger

    def do_GET(self):
        if self.path == "/health":
            self.send(
                200 if self.trigger.is_alive() else 500, self.trigger.liveness_context()
            )
            return
        self.send(404, {"status_code": 404, "reason": "Endpoint doesn't exist"})

    def send(self, status_code: int, content: dict):
        self.send_response(status_code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(content).encode())
