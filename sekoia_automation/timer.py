import logging
from collections.abc import Callable
from queue import Empty, SimpleQueue
from threading import Event, Thread, current_thread

logger = logging.getLogger(__name__)


class RepeatedTimer:
    """
    Execute the given function every `interval` seconds, in a daemon thread.

    `wake()` executes it at once, still in that thread. It also works before `start()`
    and after `stop()`: the thread then ends as soon as it has nothing left to do.

    `start()`, `stop()` and `wake()` never block and take no lock, so that they can be
    called from a signal handler, whatever the code it interrupted. They rely on
    `SimpleQueue.put()`, which is reentrant, unlike `Event.set()`.
    """

    def __init__(self, interval: float, function: Callable[[], object]):
        self.interval = interval
        self.function = function
        self.is_running = False
        self._stopped = False
        self._thread: Thread | None = None
        # Ends the wait of the thread, which then looks at the attributes below
        self._signal: SimpleQueue[None] = SimpleQueue()
        self._wake_requested = False
        self._flush_requests: list[Event] = []

    def _run(self) -> None:
        # If concurrent calls to `_notify()` started several threads, keep only one
        while self._thread is current_thread():
            try:
                self._signal.get(timeout=self.interval if self.is_running else 0)
                due = False
            except Empty:
                due = self.is_running

            # Reset the request before the call: one made during the call needs another
            if self._wake_requested:
                self._wake_requested = False
                due = True

            if due:
                self._call()

            if not self.is_running:
                # Forget the thread before the last check: a concurrent `_notify()`
                # is either seen here or starts a new thread
                self._thread = None
                if self._signal.empty():
                    return
                self._thread = current_thread()

    def _call(self) -> None:
        flush_requests = []
        while self._flush_requests:
            flush_requests.append(self._flush_requests.pop())
        try:
            self.function()
        except Exception as e:
            # Don't let an error end the thread: the next call may succeed
            logger.warning(f"Error in the function of a repeated timer: {e!r}")
        finally:
            for request in flush_requests:
                request.set()

    def _notify(self) -> None:
        # One pending signal is enough, whatever the number of calls
        if self._signal.empty():
            self._signal.put(None)
        if self._thread is None:
            thread = Thread(target=self._run, name="repeated-timer", daemon=True)
            self._thread = thread
            try:
                thread.start()
            except RuntimeError as e:
                # No more threads available, or the interpreter is shutting down
                self._thread = None
                logger.warning(f"Unable to start the thread of a repeated timer: {e}")

    def start(self) -> None:
        if not self._stopped and not self.is_running:
            self.is_running = True
            self._notify()

    def stop(self) -> None:
        """
        End the periodic calls, without waiting for a call in progress
        """
        self._stopped = True
        self.is_running = False
        if self._thread is not None:
            self._notify()

    def wake(self) -> None:
        """
        Execute the function as soon as possible, without waiting for it
        """
        self._wake_requested = True
        self._notify()

    def flush(self, timeout: float) -> bool:
        """
        Execute the function and wait up to `timeout` seconds for that call to end

        Returns:
            bool: False if the call did not end in time
        """
        request = Event()
        self._flush_requests.append(request)
        self.wake()
        return request.wait(timeout)
