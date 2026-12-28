"""Contains connector with async version."""

import asyncio
import time
from abc import ABC
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from posixpath import join as urljoin

from aiohttp import ClientConnectionError, ClientError, ClientSession
from aiolimiter import AsyncLimiter
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_any,
    stop_when_event_set,
)

from sekoia_automation.aio.helpers import get_or_create_event_loop
from sekoia_automation.connector import (
    RETRYABLE_INTAKE_STATUSES,
    Connector,
    DefaultConnectorConfiguration,
    EventType,
)
from sekoia_automation.connector.batch import ChunkPush
from sekoia_automation.exceptions import IntakePushError
from sekoia_automation.module import Module

# HTTP statuses of the intake, besides 5xx, worth a retry. 422 is what the intake
# answers while it does not know the intake key yet: the connector retries it only
# for `intake_key_propagation_delay`.
TRANSIENT_INTAKE_STATUSES = RETRYABLE_INTAKE_STATUSES | {422}

# Seconds to wait before the next run after a failed one, when the connector has
# no frequency
RUN_ERROR_BACKOFF = 5

# Seconds between two checks of the stop of the connector while it waits
STOP_POLL_INTERVAL = 0.5


def is_transient_push_error(exception: BaseException) -> bool:
    """
    Tell whether a failed push to the intake is worth a retry.

    Connection errors, timeouts, HTTP 408, 422, 429 and 5xx are transient. Any other
    error would fail again on each attempt: another HTTP 4xx, an invalid URL, a
    response that is not JSON, or a `RuntimeError: Event loop is closed`.

    A 422 is transient only while the intake key propagates, which depends on the
    connector: see `Connector._is_retryable_status`.
    """
    if isinstance(exception, IntakePushError):
        return exception.status in TRANSIENT_INTAKE_STATUSES or exception.status >= 500

    return isinstance(exception, ClientConnectionError | TimeoutError)


class AsyncConnector(Connector, ABC):
    """Async version of Connector."""

    configuration: DefaultConnectorConfiguration  # type: ignore[override]

    _session: ClientSession | None = None
    _rate_limiter: AsyncLimiter | None = None
    # The event loop the session and the rate limiter belong to
    _session_loop: asyncio.AbstractEventLoop | None = None

    def __init__(
        self,
        module: Module | None = None,
        data_path: Path | None = None,
        *args,
        **kwargs,
    ):
        """
        Initialize AsyncConnector.

        Optionally accepts event_loop to use, otherwise will use default event loop.

        Args:
            module: Module | None
            data_path: Path | None
            event_loop: AbstractEventLoop | None
        """
        self.max_concurrency_tasks = kwargs.pop("max_concurrency_tasks", 1000)
        super().__init__(module=module, data_path=data_path, *args, **kwargs)

    def _forget_session_of_other_loop(self) -> None:
        """
        Drop the session and the rate limiter if they belong to another event loop.

        A connector can run on several loops in a row, e.g. when `run()` calls
        `asyncio.run()` again after an error. A session of a previous loop can neither
        be used nor closed from the running one.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        if self._session_loop is not loop:
            self._session = None
            self._rate_limiter = None
            self._session_loop = loop

    def get_rate_limiter(self) -> AsyncLimiter:
        """
        Get or initialize rate limiter.

        Returns:
            AsyncLimiter:
        """
        self._forget_session_of_other_loop()
        if self._rate_limiter is None:
            self._rate_limiter = AsyncLimiter(1, 1)

        return self._rate_limiter

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[ClientSession, None]:
        """
        Get the client session, or create one if there is none yet, if it is closed
        or if it belongs to another event loop.

        Returns:
            ClientSession:
        """
        self._forget_session_of_other_loop()
        if self._session is None or self._session.closed:
            self._session = ClientSession()

        async with self.get_rate_limiter():
            yield self._session

    async def close_session(self) -> None:
        """
        Close the client session and forget it with the rate limiter.

        The next call to `session()` creates new ones. A session of another event loop
        is only forgotten: it cannot be closed from the running one.
        """
        session, loop = self._session, self._session_loop
        self._session = None
        self._rate_limiter = None
        self._session_loop = None

        if (
            session is not None
            and not session.closed
            and loop is asyncio.get_running_loop()
        ):
            await session.close()

    def _async_retry(self) -> AsyncRetrying:
        """
        Retry policy of the pushes to the intake.

        It keeps the stop and wait strategies of `_retry()`, but sleeps without blocking
        the event loop, retries only transient errors and stops once the connector is
        stopped, even during the wait between two attempts.
        """
        policy = self._retry()
        return AsyncRetrying(
            stop=stop_any(policy.stop, stop_when_event_set(self._stop_event)),
            wait=policy.wait,
            retry=retry_if_exception(is_transient_push_error) & policy.retry,
            before=policy.before,
            after=policy.after,
            before_sleep=policy.before_sleep,
            sleep=self._wait_unless_stopped,
            reraise=True,
        )

    async def _wait_unless_stopped(self, seconds: float) -> None:
        """
        Wait for `seconds` without blocking the event loop, or less if the connector
        is stopped meanwhile. Return at once if it is already stopped.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while self.running and (remaining := deadline - loop.time()) > 0:
            await asyncio.sleep(min(remaining, STOP_POLL_INTERVAL))

    async def _async_post_chunk(
        self, session: ClientSession, url: str, chunk_index: int, push: ChunkPush
    ) -> None:
        """
        Post a chunk of events to the intake, retrying the errors that may not last

        Each attempt only sends the events still pending. All the attempts share the
        same retry policy, whether the intake refused the whole batch or some events.

        Raises:
            IntakePushError: The intake answered a definitive error, or kept
                answering an error that may not last
            aiohttp.ClientError | TimeoutError: The intake could not be reached, or
                its response is not JSON
        """
        started_at = time.monotonic()
        last_error: Exception | None = None
        definitive_error: IntakePushError | None = None

        async for attempt in self._async_retry():
            if last_error is not None and not self.running:
                # The connector was stopped while waiting for this attempt
                raise last_error

            with attempt:
                # The logs sent to the API are rate limited by message: what changes
                # between attempts only goes to the local logs
                context = (
                    f"chunk {chunk_index}, attempt {attempt.retry_state.attempt_number}"
                )
                try:
                    async with session.post(
                        url,
                        headers={"User-Agent": self._connector_user_agent},
                        json=self._batch_request_body(push),
                    ) as response:
                        if response.status < 300:
                            error = self._on_batch_accepted(
                                push, await response.json(), started_at
                            )
                        else:
                            error = self._on_batch_refused(
                                push, response.status, await response.text()
                            )

                        if error is not None:
                            if self._is_retryable_status(error.status, started_at):
                                raise error

                            # Ends the attempts without raising, to not be retried
                            definitive_error = error
                except IntakePushError as ex:
                    self._log_failed_attempt(str(ex), details=f"{context}: {ex.body}")
                    last_error = ex
                    raise
                except (ClientError, TimeoutError) as ex:
                    if is_transient_push_error(ex):
                        self._log_failed_attempt(
                            type(ex).__name__, details=f"{context}: {ex!r}"
                        )
                    last_error = ex
                    raise

        if definitive_error is not None:
            self._on_intake_key_rejected(definitive_error.status, started_at)
            raise definitive_error

    async def _async_send_chunk(
        self,
        session: ClientSession,
        url: str,
        chunk_index: int,
        chunk: list[str],
        push: ChunkPush | None = None,
    ) -> list[str]:
        """
        Send one chunk of events to intakes

        Args:
            session: ClientSession
            url: str
            chunk_index: int
            chunk: list[str]
            push: ChunkPush | None: The progress of the push of the chunk, for a caller
                that needs the ids of the accepted events even if the push fails

        Returns:
            list[str]: The ids of the events the intake accepted

        Raises:
            IntakePushError: The intake did not accept all the events, besides the ones
                it refuses for good, which are discarded
        """
        if push is None:
            push = ChunkPush(chunk)

        try:
            await self._async_post_chunk(session, url, chunk_index, push)
        except IntakePushError as ex:
            self._on_push_failed(push.nb_pending, ex.status)
            raise
        except Exception:
            self._on_push_failed(push.nb_pending)
            raise

        return push.event_ids

    @property
    def _batchapi_url(self):
        if intake_server := self.configuration.intake_server:
            return urljoin(intake_server, "batch")
        else:
            return urljoin(self.intake_url, "batch")

    async def push_data_to_intakes(self, events: Sequence[EventType]) -> list[str]:
        """
        Custom method to push events to intakes.

        If a chunk fails, the chunks still being sent are cancelled before the error
        is raised. The time of the last events, which the health check relies on,
        only moves once at least one chunk is sent and all of them are.

        The intake may accept only some events of a chunk: the ones that may be accepted
        later are sent again, the ones refused for good are discarded without error.

        The caller gets no ids when a chunk fails: the events the intake accepted, in
        any chunk, are then counted here in the `forwarded_events` metric. The other
        ones of the cancelled chunks are counted as undelivered, although the intake may
        have received a chunk cancelled before its response.

        Args:
            events: list[str]

        Returns:
            list[str]:
        """
        result_ids: list[str] = []

        chunks = list(self._chunk_events(events))
        if not chunks:
            return result_ids

        pushes = [ChunkPush(chunk) for chunk in chunks]
        semaphore = asyncio.Semaphore(self.max_concurrency_tasks)

        async def send(session: ClientSession, index: int, chunk: list) -> list[str]:
            async with semaphore:
                return await self._async_send_chunk(
                    session, self._batchapi_url, index, chunk, pushes[index]
                )

        tasks: list[asyncio.Task[list[str]]] = []
        try:
            async with self.session() as session:
                tasks.extend(
                    asyncio.create_task(send(session, index, chunk))
                    for index, chunk in enumerate(chunks)
                )
                results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._account_for_failed_push(pushes, tasks)
            raise

        for ids in results:
            result_ids.extend(ids)

        self._last_events_time = datetime.now(UTC).replace(tzinfo=None)

        return result_ids

    def _account_for_failed_push(
        self, pushes: list[ChunkPush], tasks: list[asyncio.Task[list[str]]]
    ) -> None:
        """
        Count the events accepted or cancelled when a push fails.

        The events of the failed chunks the intake did not accept are already counted by
        `_async_send_chunk`. It cannot count the cancelled ones: a task cancelled before
        it starts never runs. There are no tasks if the push is cancelled while it waits
        for the session.
        """
        if not tasks:
            self._on_push_failed(sum(push.nb_pending for push in pushes), "cancelled")
            return

        nb_accepted = 0
        for push, task in zip(pushes, tasks, strict=True):
            nb_accepted += len(push.event_ids)
            if task.cancelled() and push.nb_pending:
                self._on_push_failed(push.nb_pending, "cancelled")

        if nb_accepted:
            self.put_forwarded_events(
                intake_key=self.configuration.intake_key, count=nb_accepted
            )

    async def async_iterate(
        self,
    ) -> AsyncGenerator[tuple[list[EventType], datetime | None], None]:
        """Iterate over events."""
        raise NotImplementedError  # To avoid type checking error

    async def async_next_run(self) -> None:
        processing_start = time.time()

        result_last_event_date: datetime | None = None
        total_number_of_events = 0
        total_number_of_forwarded_events = 0
        try:
            async for data in self.async_iterate():  # type: ignore
                events, last_event_date = data
                if last_event_date:  # pragma: no cover
                    if (
                        not result_last_event_date
                        or last_event_date > result_last_event_date
                    ):
                        result_last_event_date = last_event_date

                if events:
                    total_number_of_events += len(events)
                    total_number_of_forwarded_events += len(
                        await self.push_data_to_intakes(events)
                    )
        finally:
            # Metric about processing count: the events the intake accepted, also
            # counted when the push of a next batch fails. `push_data_to_intakes`
            # counts the ones of the batch that fails.
            self.put_forwarded_events(
                intake_key=self.configuration.intake_key,
                count=total_number_of_forwarded_events,
            )

        processing_end = time.time()
        processing_time = processing_end - processing_start

        # Metric about processing time
        self.put_forward_events_duration(
            intake_key=self.configuration.intake_key,
            duration=processing_time,
        )

        # Metric about events lag
        if result_last_event_date:
            lag = (
                datetime.now(UTC).replace(tzinfo=None) - result_last_event_date
            ).total_seconds()
            self.put_events_lag(intake_key=self.configuration.intake_key, lag=lag)

        # Compute the remaining sleeping time.
        # If greater than 0 and no messages where fetched, pause the connector
        delta_sleep = (self.frequency or 0) - processing_time
        if total_number_of_events == 0 and delta_sleep > 0:
            self.log(message=f"Next batch in the future. Waiting {delta_sleep} seconds")

            await asyncio.sleep(delta_sleep)

    async def on_shutdown(self) -> None:
        """
        Called when connector is finishing processing.

        Can be used for some resources cleanup.

        Basically it emits shutdown event.
        """

    # Put infinite arg only to have testing easier
    async def async_run(self) -> None:
        """Runs Connector."""
        while self.running:
            try:
                await self.async_next_run()
            except Exception as e:
                if isinstance(e, IntakePushError):
                    # The errors of the intake are not reported to Sentry
                    self._log_intake(
                        f"Failed to forward events: {e}",
                        level="error",
                        details=f"response: {e.body}",
                    )
                else:
                    self.log_exception(
                        e,
                        message=f"Error while running connector {self.connector_name}",
                    )

                await self._wait_unless_stopped(self.frequency or RUN_ERROR_BACKOFF)

        await self.close_session()

        await self.on_shutdown()

    def run(self) -> None:  # pragma: no cover
        """Runs Connector."""
        loop = get_or_create_event_loop()
        loop.run_until_complete(self.async_run())
