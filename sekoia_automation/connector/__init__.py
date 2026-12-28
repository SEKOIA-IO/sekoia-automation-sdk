import logging
import time
import uuid
from abc import ABC
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from datetime import UTC, datetime
from datetime import time as datetime_time
from functools import cached_property
from os.path import join as urljoin
from typing import Any, TypeAlias

import meteorjson
import requests
import sentry_sdk
from pydantic import BaseModel
from requests import Response
from sentry_sdk.integrations import logging as sentry_logging
from tenacity import Retrying, stop_after_delay, wait_exponential

from sekoia_automation.configuration.exception import MissingConfigurationError
from sekoia_automation.connector.batch import ChunkPush, Refusal, sort_batch_results
from sekoia_automation.connector.metrics import MetricsMixin
from sekoia_automation.constants import CHUNK_BYTES_MAX_SIZE, EVENT_BYTES_MAX_SIZE
from sekoia_automation.exceptions import IntakePushError, TriggerConfigurationError
from sekoia_automation.module import LogLevelStr
from sekoia_automation.storage import write_bytes
from sekoia_automation.trigger import Trigger
from sekoia_automation.utils import get_annotation_for, get_as_model

# Connector are a kind of trigger that fetch events from remote sources.
# We should add the content of push_events_to_intakes
# so that we are able to send events directly from connectors

EventType: TypeAlias = dict[str, Any] | str | BaseModel

# Logger of the errors of the intake. The logging integration of Sentry, which some
# versions of its SDK enable by default, would otherwise report each of them.
intake_logger = logging.getLogger("sekoia_automation.connector.intake")
sentry_logging.ignore_logger(intake_logger.name)
if hasattr(sentry_logging, "ignore_logger_for_events"):
    # Since sentry-sdk 3, `ignore_logger` is only about the logs sent to Sentry
    sentry_logging.ignore_logger_for_events(intake_logger.name)

# HTTP statuses of the intake, besides 5xx, on which a push may succeed later
RETRYABLE_INTAKE_STATUSES = frozenset({408, 429})

# HTTP status of the intake for an event that is too large. Unlike the other errors, it
# is about the event itself: the rest of the batch may be accepted without it.
EVENT_TOO_LARGE_STATUS = 413

# Number of characters of an intake response kept in the logs
INTAKE_RESPONSE_LOG_SIZE = 500


def describe_intake_response(text: str) -> str:
    """
    Describe an error response of the intake in a way that does not depend on the
    number of events pushed, so that the logs about it are rate limited

    The batch API answers the result of each event: its error codes describe the
    response (e.g. `INVALID_INTAKE_KEY`). The other errors carry a `detail`.

    Args:
        text: str: The body of the response

    Returns:
        str: The error codes, else the detail, else the beginning of the body
    """
    try:
        payload = meteorjson.loads(text)
    except meteorjson.JSONDecodeError:
        return text[:INTAKE_RESPONSE_LOG_SIZE]

    if isinstance(payload, dict):
        codes = {
            result["error"]["code"]
            for result in payload.get("results") or []
            if isinstance(result, dict)
            and isinstance(result.get("error"), dict)
            and isinstance(result["error"].get("code"), str)
        }
        if codes:
            return ", ".join(sorted(codes))

        if isinstance(detail := payload.get("detail"), str):
            return detail[:INTAKE_RESPONSE_LOG_SIZE]

    return text[:INTAKE_RESPONSE_LOG_SIZE]


def intake_push_error(status: int, text: str) -> IntakePushError:
    """
    Build the error of a push the intake answered with an HTTP error

    Args:
        status: int: The HTTP status of the intake
        text: str: The body of the response
    """
    return IntakePushError(
        f"The intake answered HTTP {status}: {describe_intake_response(text)}",
        status=status,
        body=text[:INTAKE_RESPONSE_LOG_SIZE],
    )


class DefaultConnectorConfiguration(BaseModel):
    intake_server: str | None = None
    intake_key: str


class Connector(Trigger, MetricsMixin, ABC):
    CONNECTOR_CONFIGURATION_FILE_NAME = "connector_configuration"
    seconds_without_events = 3600 * 6

    # The intake answers 422 to the key of an intake created a few minutes ago,
    # until it refreshes its list of intakes (every 5 minutes). A 422 is retried
    # for this many seconds before being considered as definitive.
    intake_key_propagation_delay: float = 600

    # Required for Pydantic to correctly type the configuration object
    configuration: DefaultConnectorConfiguration  # type: ignore[override]

    @property
    def connector_name(self) -> str:
        """
        Get connector name.

        Returns:
            str:
        """
        return self.__class__.__name__

    def _apply_node_secrets(self) -> None:
        # Node-level secrets are supported for triggers only for now; connectors: no-op.
        return

    @property  # type: ignore[no-redef]
    def configuration(self) -> DefaultConnectorConfiguration:
        if self._configuration is None:
            try:
                self.configuration = self.module.load_config(
                    self.CONNECTOR_CONFIGURATION_FILE_NAME, "json"
                )
            except MissingConfigurationError:
                return super().configuration  # type: ignore[return-value]
        return self._configuration  # type: ignore[return-value]

    @configuration.setter  # type: ignore[override]
    def configuration(self, configuration: dict) -> None:
        """
        Set the connector configuration.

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
                "connector_configuration", self._configuration.model_dump()
            )

    def __init__(self, *args, **kwargs):
        executor_max_worker = kwargs.pop("executor_max_worker", 4)
        super().__init__(*args, **kwargs)
        self._executor = ThreadPoolExecutor(executor_max_worker)
        # Set once the intake kept answering 422 for `intake_key_propagation_delay`:
        # the next 422 are not retried, until the intake accepts events again
        self._intake_key_rejected = False

    def stop(self, *args, **kwargs):
        """
        Stop the connector
        """
        super().stop(*args, **kwargs)
        self._executor.shutdown(wait=True)

    def _retry(self):
        """
        Retry policy of the pushes to the intake that may succeed later

        Only the errors `_is_retryable_status` accepts, and the connection errors,
        are retried: the other HTTP errors end the push at once.
        """
        return Retrying(
            stop=stop_after_delay(3600),  # 1 hour without being able to send events
            wait=wait_exponential(multiplier=1, min=1, max=10),
            reraise=True,
        )

    def _is_retryable_status(self, status: int, started_at: float) -> bool:
        """
        Tell whether a push the intake answered with an HTTP error may succeed later

        Args:
            status: int: The HTTP status of the intake
            started_at: float: The `time.monotonic()` of the first attempt of the push

        Returns:
            bool:
        """
        if status >= 500 or status in RETRYABLE_INTAKE_STATUSES:
            return True

        # The key of a new intake is unknown to the intake for a few minutes
        if status == 422 and not self._intake_key_rejected:
            return time.monotonic() - started_at < self.intake_key_propagation_delay

        return False

    def _log_intake(
        self, message: str, level: LogLevelStr, details: str | None = None
    ) -> None:
        """
        Log a message about the pushes to the intake, locally and to the API

        The errors of the intake are not reported to Sentry: they are not bugs of the
        connector, and a push may fail on every attempt for a long time.

        Args:
            message: str: The message sent to the API. It must not change between
                attempts or pushes, so that the logs sent to the API are rate limited
            level: LogLevelStr
            details: str | None: Details only written to the local logs
        """
        intake_logger.log(
            logging.getLevelName(level.upper()),
            f"{message} ({details})" if details else message,
        )
        self.log(message=message, level=level, propagate=False)

    def _log_failed_attempt(self, error: str, details: str | None = None) -> None:
        """
        Log an attempt to push events that will be retried
        """
        self._log_intake(
            f"Failed to push events to the intake, retrying: {error}",
            level="warning",
            details=details,
        )

    def _on_intake_key_rejected(self, status: int, started_at: float) -> None:
        """
        Stop retrying the 422 once the intake rejected the key for longer than
        `intake_key_propagation_delay`

        Args:
            status: int: The HTTP status of the definitive error of a push
            started_at: float: The `time.monotonic()` of the first attempt of the push
        """
        if (
            status == 422
            and not self._intake_key_rejected
            and not self._is_retryable_status(status, started_at)
        ):
            self._intake_key_rejected = True
            self._log_intake(
                "The intake rejects the intake key (HTTP 422): the events are "
                "not forwarded and the next rejections will not be retried",
                level="error",
            )

    def _on_push_accepted(self) -> None:
        if self._intake_key_rejected:
            self._intake_key_rejected = False
            self._log_intake("The intake accepts the events again", level="info")

    def _on_push_failed(self, nb_events: int, reason: int | str = "error") -> None:
        """
        Account for events the intake did not accept

        Args:
            nb_events: int
            reason: int | str: The HTTP status of the intake, `cancelled` for a chunk
                given up because another one failed, else `error`
        """
        self.put_undelivered_events(
            intake_key=self.configuration.intake_key,
            reason=str(reason),
            count=nb_events,
        )

    def _settle_events(
        self, push: ChunkPush, payload: Any, is_retryable: Callable[[int], bool]
    ) -> list[Refusal] | None:
        """
        Apply the result the intake gave to each event of a batch: the accepted events
        and the ones refused for good are not pending anymore

        The events refused for good are discarded, not undelivered, and do not fail the
        push: the connector would otherwise fetch and push them again forever.

        Args:
            push: ChunkPush
            payload: Any: The decoded response of the intake
            is_retryable: Callable[[int], bool]: Tell whether an event refused with this
                status may be accepted later

        Returns:
            list[Refusal] | None: The refusals of the events still pending, or None if
                the response does not tell the result of each event
        """
        results = sort_batch_results(payload, push.nb_pending, is_retryable)
        if results is None:
            return None

        push.settle(results)

        if results.discarded:
            self.put_discarded_events(
                intake_key=self.configuration.intake_key, count=len(results.discarded)
            )
            for refusal, count in Counter(results.discarded.values()).items():
                # A warning: an error is sent at once to the API, which would block the
                # event loop of `AsyncConnector`
                self._log_intake(
                    f"The intake refused events, which are discarded: {refusal}",
                    level="warning",
                    details=f"{count} events",
                )

        return list(results.retryable.values())

    def _on_batch_accepted(
        self, push: ChunkPush, payload: Any, started_at: float
    ) -> IntakePushError | None:
        """
        Account for a successful response of the intake, which may refuse some events

        Args:
            push: ChunkPush
            payload: Any: The decoded response of the intake
            started_at: float: The `time.monotonic()` of the first attempt of the push

        Returns:
            IntakePushError | None: The error if some events are still pending
        """
        refusals = self._settle_events(
            push,
            payload,
            # A 422 is about the intake key: once it is not retried anymore, the event
            # is undelivered, not refused for good
            lambda status: (
                status == 422 or self._is_retryable_status(status, started_at)
            ),
        )
        if refusals is None:
            # Never send events again on a guess: the intake would duplicate them
            push.settle_all(payload.get("event_ids") or [])

        self._on_push_accepted()

        if not refusals:
            return None

        reasons = ", ".join(sorted({str(refusal) for refusal in refusals}))
        return IntakePushError(
            f"The intake refused some events of a batch: {reasons}",
            # As the intake does when it refuses all the events
            status=max(refusal.status for refusal in refusals),
            body=f"{len(refusals)} events refused",
        )

    def _on_batch_refused(
        self, push: ChunkPush, status: int, text: str
    ) -> IntakePushError | None:
        """
        Account for an HTTP error of the intake

        The intake answers the highest status of the events when it refuses all of them.
        The ones that are too large are discarded, to not be sent again with the others:
        the error is then about the remaining events. Any other error is about the whole
        push.

        Args:
            push: ChunkPush
            status: int: The HTTP status of the intake
            text: str: The body of the response

        Returns:
            IntakePushError | None: The error, unless no event is pending anymore
        """
        try:
            payload = meteorjson.loads(text)
        except meteorjson.JSONDecodeError:
            payload = None

        refusals = self._settle_events(
            push, payload, lambda event_status: event_status != EVENT_TOO_LARGE_STATUS
        )
        if refusals and status == EVENT_TOO_LARGE_STATUS:
            # The status of the events that were discarded, not of the remaining ones
            status = max(refusal.status for refusal in refusals)

        return intake_push_error(status, text) if push.nb_pending else None

    def _post_chunk(self, batch_api: str, push: ChunkPush) -> None:
        """
        Post a chunk of events to the intake, retrying the errors that may not last

        Each attempt only sends the events still pending. All the attempts share the
        same retry policy, whether the intake refused the whole batch or some events.

        Raises:
            IntakePushError: The intake answered a definitive error, or kept answering
                an error that may not last
            requests.RequestException: The intake could not be reached, or its response
                is not JSON
        """
        started_at = time.monotonic()
        last_error: Exception | None = None
        definitive_error: Exception | None = None

        for attempt in self._retry():
            with attempt:
                try:
                    res: Response = self._http_session.post(
                        batch_api,
                        json=self._batch_request_body(push),
                        timeout=30,
                    )
                except Exception as ex:
                    if isinstance(ex, requests.RequestException):
                        self._log_failed_attempt(type(ex).__name__, details=str(ex))
                    last_error = ex
                    raise

                error: IntakePushError | None = None
                if res.status_code >= 400:
                    error = self._on_batch_refused(push, res.status_code, res.text)
                else:
                    try:
                        error = self._on_batch_accepted(push, res.json(), started_at)
                    except Exception as ex:
                        # The intake may have accepted the events: do not retry
                        definitive_error = ex

                if error is not None:
                    if self._is_retryable_status(error.status, started_at):
                        self._log_failed_attempt(error.args[0], details=error.body)
                        last_error = error
                        raise error

                    # Ends the attempts without raising, to not be retried
                    definitive_error = error

        if isinstance(definitive_error, IntakePushError):
            self._on_intake_key_rejected(definitive_error.status, started_at)

        # An override of `_retry()` may give up without raising the last error
        failure = definitive_error or last_error
        if push.nb_pending and failure is not None:
            raise failure

    def _batch_request_body(self, push: ChunkPush) -> dict[str, Any]:
        return {
            "intake_key": self.configuration.intake_key,
            "jsons": push.pending,
        }

    @cached_property
    def _http_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": self._connector_user_agent})
        return session

    @cached_property
    def _connector_user_agent(self) -> str:
        return f"sekoiaio-connector-{self.configuration.intake_key}"

    @cached_property
    def http_default_headers(self) -> dict[str, str]:
        """
        Contains dict of predefined headers.

        This headers might be used by connector in requests to third party services.

        Returns:
            dict[str, str]:
        """
        return {
            "User-Agent": "sekoiaio-connector/{}-{}".format(
                self.module.manifest.get("slug"),
                self.module.manifest.get("version"),
            ),
        }

    def _send_chunk(
        self,
        batch_api: str,
        chunk_index: int,
        chunk: list[Any],
        collect_ids: dict[int, list[str]],
    ):
        push = ChunkPush(chunk)
        try:
            self._post_chunk(batch_api, push)
        except IntakePushError as ex:
            self._on_push_failed(push.nb_pending, ex.status)
            self._log_intake(
                f"Failed to forward events: {ex.args[0]}",
                level="error",
                details=f"{push.nb_pending} events, response: {ex.body}",
            )
        except Exception as ex:
            self._on_push_failed(push.nb_pending)
            message = f"Failed to forward {push.nb_pending} events"
            self.log(message=message, level="error")
            self.log_exception(ex, message=message)
        finally:
            # The intake may have accepted some events before the push failed
            collect_ids[chunk_index] = push.event_ids

    @property
    def frequency(self) -> int:
        """
        Get frequency.

        Returns:
            int:
        """
        return 0

    def push_events_to_intakes(
        self, events: list[EventType], sync: bool = False
    ) -> list[str]:
        """
        Push events to intakes.

        Args:
            events: list[str]
            sync: bool

        Returns:
            list[str]
        """
        # no event to push
        if not events:
            return []

        # Reset the consecutive error count
        self._error_count = 0
        self._last_events_time = datetime.now(UTC).replace(tzinfo=None)
        if intake_server := self.configuration.intake_server:
            batch_api = urljoin(intake_server, "batch")
        else:
            batch_api = urljoin(self.intake_url, "batch")

        # Dict to collect event_ids for the API
        collect_ids: dict[int, list] = {}

        # pushing the events
        chunks = self._chunk_events(events)

        # if requested, or if the executor is down
        if sync or not self.running:
            # forward in sequence
            for chunk_index, chunk in enumerate(chunks):
                self._send_chunk(batch_api, chunk_index, chunk, collect_ids)
        else:
            # Create the counters here: threads that create the same one at the same
            # time could leave the connector without it
            _ = self.undelivered_events_counter, self.discarded_events_counter

            # Parallelize the forwarding
            futures = [
                self._executor.submit(
                    self._send_chunk, batch_api, chunk_index, chunk, collect_ids
                )
                for chunk_index, chunk in enumerate(chunks)
            ]
            wait_futures(futures)

        # reorder event_ids according chunk index
        event_ids = [
            event_id
            for chunk_index in sorted(collect_ids.keys())
            for event_id in collect_ids[chunk_index]
        ]

        return event_ids

    def send_records(
        self,
        records: list,
        event_name: str,
        to_file: bool = True,
        records_var_name: str = "records",
    ) -> None:
        """
        Sends records to the intake.

        Optionally persists events to file.

        Args:
            records: list
            event_name: str
            to_file: bool
            records_var_name: str
        """
        if not to_file:
            self.send_event(event={records_var_name: records}, event_name=event_name)
            return

        # save event in file
        work_dir = self.data_path.joinpath(f"{self.name}_events").joinpath(
            str(uuid.uuid4())
        )
        work_dir.mkdir(parents=True, exist_ok=True)

        event_path = work_dir.joinpath("event.json")
        write_bytes(event_path, meteorjson.dumps(records))

        # Send Event
        directory = str(work_dir.relative_to(self.data_path))
        file_path = str(event_path.relative_to(work_dir))
        self.send_event(
            event_name=event_name,
            event={f"{records_var_name}_path": file_path},
            directory=directory,
            remove_directory=True,
        )

    def _chunk_events(
        self, events: Sequence[EventType]
    ) -> Generator[list[Any], None, None]:
        """
        Group events by chunk.

        The sizes are in UTF-8 bytes, as in the intake.

        Args:
            sequence events: Sequence: The events to group

        Returns:
            Generator[list[Any], None, None]:
        """
        chunk: list[Any] = []
        chunk_bytes: int = 0
        nb_discarded_events: int = 0

        # iter over the events
        for event in events:
            result_event = str(event)

            if isinstance(event, BaseModel):
                result_event = event.model_dump_json()

            elif isinstance(event, dict):
                result_event = meteorjson.dumps(event).decode("utf-8")

            # A lone surrogate, escaped in the request, cannot be encoded otherwise
            event_len = len(result_event.encode("utf-8", errors="surrogatepass"))

            if event_len > EVENT_BYTES_MAX_SIZE:
                nb_discarded_events += 1
                continue

            # if the chunk is full
            if chunk and chunk_bytes + event_len > CHUNK_BYTES_MAX_SIZE:
                # yield the current chunk and create a new one
                yield chunk
                chunk = []
                chunk_bytes = 0

            # add the event to the current chunk
            chunk.append(result_event)
            chunk_bytes += event_len

        # if the last chunk is not empty
        if len(chunk) > 0:
            # yield the last chunk
            yield chunk

        # if events were discarded, log it
        if nb_discarded_events > 0:
            self.put_discarded_events(
                intake_key=self.configuration.intake_key, count=nb_discarded_events
            )

            self.log(
                message=f"{nb_discarded_events} too long events "
                "were discarded (length > 250kb)"
            )

    def forward_events(self, events: Sequence[EventType]) -> None:
        try:
            chunks = self._chunk_events(events)
            _name = self.name or ""  # mypy complains about NoneType in annotation
            for records in chunks:
                self.log(message=f"Forwarding {len(records)} records", level="info")
                self.send_records(
                    records=list(records),
                    event_name=f"{_name.lower().replace(' ', '-')}_{datetime_time()!s}",
                )
        except Exception as ex:
            self.log_exception(ex, message="Failed to forward events")

    def iterate(self) -> Generator[tuple[list[EventType], datetime | None], None]:
        """Iterate over events."""
        yield [], None

    def next_run(self) -> None:
        processing_start = time.time()

        result_last_event_date: datetime | None = None
        total_number_of_events = 0
        total_number_of_forwarded_events = 0
        for data in self.iterate():
            events, last_event_date = data
            if last_event_date:
                if (
                    not result_last_event_date
                    or last_event_date > result_last_event_date
                ):
                    result_last_event_date = last_event_date

            if events:
                total_number_of_events += len(events)
                total_number_of_forwarded_events += len(
                    self.push_events_to_intakes(events)
                )

        processing_end = time.time()
        processing_time = processing_end - processing_start

        # Metric about processing time
        self.put_forward_events_duration(
            intake_key=self.configuration.intake_key,
            duration=processing_time,
        )

        # Metric about processing count: the events the intake accepted
        self.put_forwarded_events(
            intake_key=self.configuration.intake_key,
            count=total_number_of_forwarded_events,
        )

        # Metric about events lag
        if result_last_event_date:
            lag = (
                datetime.now(UTC).replace(tzinfo=None) - result_last_event_date
            ).total_seconds()
            self.put_events_lag(intake_key=self.configuration.intake_key, lag=lag)

        # Compute the remaining sleeping time.
        # If greater than 0 and no messages where fetched, pause the connector
        delta_sleep = self.frequency - processing_time
        if total_number_of_events == 0 and delta_sleep > 0:
            self.log(message=f"Next batch in the future. Waiting {delta_sleep} seconds")

            time.sleep(delta_sleep)

    def run(self) -> None:  # pragma: no cover
        while self.running:
            try:
                self.next_run()
            except Exception as e:
                self.log_exception(
                    e,
                    message=f"Error while running connector {self.connector_name}",
                )

                time.sleep(self.frequency)
