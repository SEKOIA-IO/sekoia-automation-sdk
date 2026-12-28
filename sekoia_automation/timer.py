import logging
from collections.abc import Callable
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread

logger = logging.getLogger(__name__)


class RepeatedTimer:
    """
    Execute the given function every `interval` seconds, in a daemon thread.

    `wake()` executes it at once, still in that thread. It also works before `start()`
    and after `stop()`: the thread then ends as soon as it has nothing left to do.

    `start()`, `stop()` and `wake()` never wait for the function nor for a lock, so
    that they can be called from a signal handler, whatever the code it interrupted.
    They rely on `SimpleQueue.put()`, which is reentrant, unlike `Event.set()`.
    """

    def __init__(self, interval: float, function: Callable[[], object]):
        self.interval = interval
        self.function = function
        self.is_running = False
        self._stopped = False
        # Held by the thread as long as it lives, so that there is only one. Nothing
        # waits for it: if it is held, the thread sees the signal.
        self._thread_lock = Lock()
        # Ends the wait of the thread, which then looks at the attributes below
        self._signal: SimpleQueue[None] = SimpleQueue()
        self._wake_requested = False
        self._flush_requests: list[tuple[Event, Callable[[], object] | None]] = []

    def _run(self) -> None:
        while True:
            try:
                self._handle_signals()
            finally:
                self._thread_lock.release()
            # A signal sent just before the release did not start another thread
            if self._signal.empty() or not self._thread_lock.acquire(blocking=False):
                return

    def _handle_signals(self) -> None:
        while self.is_running or not self._signal.empty():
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
            for ended, on_end in flush_requests:
                try:
                    if on_end:
                        on_end()
                except Exception as e:
                    logger.warning(f"Error at the end of a repeated timer flush: {e!r}")
                finally:
                    ended.set()

    def _notify(self) -> None:
        # One pending signal is enough, whatever the number of calls
        if self._signal.empty():
            self._signal.put(None)
        if self._thread_lock.acquire(blocking=False):
            try:
                Thread(target=self._run, name="repeated-timer", daemon=True).start()
            except RuntimeError as e:
                # No more threads available, or the interpreter is shutting down
                self._thread_lock.release()
                logger.warning(f"Unable to start the thread of a repeated timer: {e}")

    def start(self) -> None:
        # Try again if a previous call could not start the thread
        if not self._stopped and not (self.is_running and self._thread_lock.locked()):
            self.is_running = True
            self._notify()

    def stop(self) -> None:
        """
        End the periodic calls, without waiting for a call in progress
        """
        self._stopped = True
        self.is_running = False
        if self._thread_lock.locked():
            self._notify()

    def wake(self) -> None:
        """
        Execute the function as soon as possible, without waiting for it
        """
        self._wake_requested = True
        self._notify()

    def flush(self, timeout: float, on_end: Callable[[], object] | None = None) -> bool:
        """
        Execute the function and wait up to `timeout` seconds for that call to end

        Args:
            timeout: float
            on_end: Callable[[], object] | None: Called in the thread when that call
                ends, even after the timeout

        Returns:
            bool: False if the call did not end in time
        """
        ended = Event()
        self._flush_requests.append((ended, on_end))
        self.wake()
        return ended.wait(timeout)
