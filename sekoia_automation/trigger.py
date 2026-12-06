import asyncio
import json
import random
import re
import signal
import time
import traceback
from abc import abstractmethod
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cached_property
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, ClassVar
from uuid import uuid4

import botocore.exceptions
import sentry_sdk
from cachetools import LRUCache, TLRUCache, TTLCache
from pydantic import BaseModel
from requests import HTTPError
from tenacity import retry, stop_after_attempt, wait_exponential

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

# Variable parts of a log message (identifiers, dates, large counters) that would
# otherwise make every occurrence of the same error look unique to the rate limit.
# Numbers of up to 3 digits are kept: they tell HTTP statuses apart.
_VARIABLE_PARTS = (
    (
        re.compile(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
        ),
        "<uuid>",
    ),
    (
        re.compile(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
        ),
        "<date>",
    ),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<hex>"),
    (re.compile(r"\d{4,}"), "<n>"),
)


def normalize_log_message(message: str) -> str:
    """Replace the variable parts of a message, to group its repetitions."""
    for pattern, placeholder in _VARIABLE_PARTS:
        message = pattern.sub(placeholder, message)
    return message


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

    # Rate limit in seconds for logs
    LOGS_RATE_LIMIT: ClassVar[dict[str, int]] = {
        "debug": 60,
        "info": 60,
        "warning": 60,
        "error": 60,
        "critical": 0,
    }

    # Levels whose messages are grouped by their normalized form for the rate
    # limit, so that an error repeated with a different identifier, counter or
    # date each time is still sent once per period
    LOGS_NORMALIZED_LEVELS: ClassVar[set[str]] = {"warning", "error"}

    # Seconds during which an exception already logged with its traceback is
    # logged again on one line, without its traceback nor a Sentry event
    TRACEBACK_DEDUP_TTL = 600

    # Number of errors logged in a row without any event sent, after which each
    # further logged error pauses the caller, for a delay doubling up to
    # ERROR_THROTTLE_MAX_WAIT seconds. 0 disables the pause.
    ERROR_THROTTLE_THRESHOLD = 0
    ERROR_THROTTLE_MAX_WAIT = 300

    # Whether errors logged with `log_exception`, and not only the exceptions
    # raised out of `run`, count towards the critical error that stops the item
    CRITICAL_ON_LOGGED_ERRORS = False

    # Two logged errors further apart than this many seconds do not belong to
    # the same streak: a quiet source with an occasional error never escalates
    ERROR_STREAK_MAX_GAP = 900
    # Errors logged less than this many seconds after the last counted one do
    # not lengthen the streak: a burst of errors within one cycle (one per
    # skipped item, say) is not a loop
    ERROR_COUNT_MIN_INTERVAL = 5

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
        self._suppressed_logs: LRUCache = LRUCache(4096)
        self._logged_tracebacks: TTLCache = TTLCache(1024, self.TRACEBACK_DEDUP_TTL)
        self._logged_tracebacks_lock = Lock()
        # Set instead of pausing when an error is logged from a running event
        # loop: see `_throttle_errors` and `async_wait_after_errors`
        self._pause_until: float | None = None
        self._last_error_time: datetime | None = None
        self._last_counted_error_time: datetime | None = None
        self._logs: list[dict] = []

        self._logs_timer = RepeatedTimer(self.LOGS_MAX_DELTA, self._send_logs_to_api)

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
            self.log_exception(e, throttle=False)
            self.log("Configuration error", "critical")
        except (
            botocore.exceptions.ConnectionError,
            botocore.exceptions.HTTPClientError,
        ) as ex:
            # Error while communicating with the S3 storage
            # Don't increment the error count because this is an internal issue
            self.log_exception(ex, throttle=False)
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
        self._ensure_data_path_set()
        # Always restart the trigger, except if the error seems to be unrecoverable
        self._secrets, self._node_secrets = self._get_secrets_from_server()
        self.module.set_secrets(self._secrets)
        self._apply_node_secrets()
        self._logs_timer.start()
        try:
            while not self._stop_event.is_set():
                try:
                    self._execute_once()
                except Exception:  # pragma: no cover
                    # Exception are handled in `_execute_once` but in case
                    # an error occurred while handling an error we catch everything
                    # i.e. An error occurred while sending logs to Sekoia.io
                    pass
        finally:
            # Send remaining logs if any
            self._send_logs_to_api()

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
        self.reset_error_count()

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

    def reset_error_count(self) -> None:
        """Mark the item as working: events were sent, its errors start over."""
        self._error_count = 0
        self._last_error_time = None
        self._last_counted_error_time = None
        self._pause_until = None
        self._last_events_time = datetime.now(UTC).replace(tzinfo=None)

    def log_exception(self, exception: Exception, **kwargs):
        """
        Log an exception: to the standard output with its traceback, to Sentry and
        to the API.

        The same exception logged again within TRACEBACK_DEDUP_TTL seconds is
        written on one line, without traceback nor Sentry event.

        Unless called with `throttle=False` (internal issues, such as the intake
        or the storage being unavailable), the error counts as one more error in
        a row: see `_count_error`.
        """
        throttle = kwargs.pop("throttle", True)
        message = kwargs.get("message", "An exception occurred")

        with self._logged_tracebacks_lock:
            signature = self._exception_signature(exception, message)
            already_logged = signature in self._logged_tracebacks
            if not already_logged:
                # Only on a full report: the window starts with the last one
                self._logged_tracebacks[signature] = True
        if already_logged:
            # Sentry's logging integration turns error logs into events: drop
            # the one this line would create, the exception was reported
            with sentry_sdk.new_scope() as scope:
                scope.add_event_processor(lambda _event, _hint: None)
                self._logger.error(
                    f"{message}: {type(exception).__name__}: {exception} "
                    "(traceback already logged)"
                )
        else:
            super().log_exception(exception, **kwargs)

        # Send error to the API
        self.log(f"{message}\n{exception}", level="error", propagate=False)

        # Only where logged errors matter: triggers keep counting nothing but
        # the exceptions raised out of `run`
        if throttle and (
            self.CRITICAL_ON_LOGGED_ERRORS or self.ERROR_THROTTLE_THRESHOLD > 0
        ):
            self._count_error()

    @staticmethod
    def _exception_signature(exception: Exception, message: str) -> str:
        """
        What tells two logged exceptions apart: where they were raised, the
        message they were logged with, their type and their normalized text.
        """
        origin = ""
        if frames := traceback.extract_tb(exception.__traceback__):
            origin = f"{frames[-1].filename}:{frames[-1].lineno}"
        # The origin is kept as is: its line number must not be normalized
        return (
            f"{origin}|{normalize_log_message(message)}|"
            f"{type(exception).__name__}: {normalize_log_message(str(exception))}"
        )

    def _count_error(self) -> None:
        """
        Count one more error in a row, without any event sent in between.

        With CRITICAL_ON_LOGGED_ERRORS, a long streak of errors sends the critical
        log that stops the item (see `_is_error_critical`). With
        ERROR_THROTTLE_THRESHOLD, the caller is paused for a growing delay once
        the streak is long enough, so that a module retrying a permanent error in
        a loop does not hammer the remote API and the logs.
        """
        now = datetime.now(UTC).replace(tzinfo=None)
        if (
            self._last_error_time is not None
            and (now - self._last_error_time).total_seconds()
            > self.ERROR_STREAK_MAX_GAP
        ):
            # Errors this far apart are not a loop
            self._error_count = 0
            self._last_counted_error_time = None
        self._last_error_time = now

        if (
            self._last_counted_error_time is None
            or (now - self._last_counted_error_time).total_seconds()
            >= self.ERROR_COUNT_MIN_INTERVAL
        ):
            self._last_counted_error_time = now
            self._error_count += 1

        if self.CRITICAL_ON_LOGGED_ERRORS and self._is_error_critical():
            self.log(
                f"{self._error_count} successive uncatched errors", level="critical"
            )

        self._throttle_errors()

    def _throttle_errors(self) -> None:
        if self.ERROR_THROTTLE_THRESHOLD <= 0:
            return
        excess = self._error_count - self.ERROR_THROTTLE_THRESHOLD
        if excess <= 0:
            return

        wait = float(min(2 ** min(excess - 1, 16), self.ERROR_THROTTLE_MAX_WAIT))
        if self._critical_log_sent:
            # The item is about to be stopped: keep quiet until then
            wait = float(self.ERROR_THROTTLE_MAX_WAIT)
        # Jitter, so that connectors failing together do not retry together
        wait *= random.uniform(0.8, 1.0)

        self.log(
            f"{self._error_count} errors in a row without any event sent. "
            f"Pausing {wait:.0f} seconds before the next attempt",
            level="warning",
        )

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._stop_event.wait(wait)
        else:
            # Never block an event loop: the async loops of the SDK wait for
            # this pause themselves, with `async_wait_after_errors`
            self._pause_until = time.monotonic() + wait

    async def async_wait(self, seconds: float) -> None:
        """Wait without blocking the event loop, until stopped at the latest."""
        deadline = time.monotonic() + seconds
        while self.running and (remaining := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(remaining, 1.0))

    async def async_wait_after_errors(self) -> None:
        """Wait for the pause decided by an error logged from the event loop."""
        if self._pause_until is None:
            return
        remaining = self._pause_until - time.monotonic()
        self._pause_until = None
        if remaining > 0:
            await self.async_wait(remaining)

    def log_ttl(self, _key: str, _, now):
        ttu = self.LOGS_RATE_LIMIT.get(_key.split(":")[0], 0)
        return now + ttu

    def log(self, message: str, level: LogLevelStr = "info", *args, **kwargs) -> None:
        if level == "critical" and self._critical_log_sent:
            #  Prevent sending multiple critical errors
            level = "error"

        if kwargs.pop("propagate", True):
            super().log(message, level, *args, **kwargs)

        # Check rate limit
        key = self._log_rate_key(level, message)
        if self._rate_limited_logs.get(key):
            self._suppressed_logs[key] = self._suppressed_logs.get(key, 0) + 1
            return
        self._rate_limited_logs[key] = True
        if suppressed := self._suppressed_logs.pop(key, 0):
            message = f"{message}\n({suppressed} similar messages suppressed)"

        self._logs.append(
            {
                "date": datetime.now(UTC).replace(tzinfo=None).isoformat(),
                "level": level,
                "message": message,
            }
        )
        if (
            level in ["error", "critical"]  # Don't wait for error or critical logs
            or len(self._logs) >= self.LOGS_MAX_BATCH_SIZE  # batch is full
        ):
            self._send_logs_to_api()

        if level == "critical":
            self._critical_log_sent = True

    def _log_rate_key(self, level: str, message: str) -> str:
        level = level.lower()
        if level in self.LOGS_NORMALIZED_LEVELS:
            message = normalize_log_message(message)
        return f"{level}:{message}"

    @retry(
        reraise=True,
        wait=wait_exponential(max=10),
        stop=stop_after_attempt(10),
        retry_error_callback=capture_retry_error,
    )
    def _send_logs_to_api(self):
        if not self._logs:
            return
        # Clear self._logs, so we won't lose logs that are added while sending
        logs = self._logs
        self._logs = []
        try:
            data = {"logs": logs}
            response = self._api_session.post(
                self.logs_url, json=data, headers=self._headers, timeout=30
            )
            response.raise_for_status()
        except Exception:
            # If the request failed, we add the logs back to the list
            self._logs.extend(logs)
            raise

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
        self.log_exception(e, throttle=False)
        # Count the error: an exception raised out of `run` always counts towards
        # the critical error, whatever CRITICAL_ON_LOGGED_ERRORS says
        self._error_count += 1

        # If there was more than 5 errors without any event being sent,
        # log a critical error.
        if self._is_error_critical():
            self.log(
                f"{self._error_count} successive uncatched errors", level="critical"
            )

        self._throttle_errors()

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
        self.log_exception(ex, throttle=False)

    def _handle_send_event_exception(self, ex: SendEventError):
        if ex.status_code >= 500:
            # We don't increment the error count because this is an internal issue
            self.log_exception(ex, throttle=False)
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
