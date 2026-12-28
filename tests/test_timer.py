from queue import SimpleQueue
from threading import Event, Thread, current_thread
from time import sleep
from unittest.mock import Mock, patch

from sekoia_automation.timer import RepeatedTimer


def test_timer():
    a = 0

    def timed():
        nonlocal a
        a += 1

    timer = RepeatedTimer(0.1, timed)
    timer.start()

    assert timer.is_running is True
    sleep(0.15)
    assert a >= 1

    # Check stop
    timer.stop()
    assert timer.is_running is False


def test_timer_survives_an_error():
    calls = []
    called_again = Event()

    def fail():
        calls.append(1)
        if len(calls) == 3:
            called_again.set()
        raise ValueError

    timer = RepeatedTimer(0.01, fail)
    timer.start()
    assert called_again.wait(10)
    timer.stop()


def test_timer_wake():
    called = Event()
    timer = RepeatedTimer(3600, called.set)

    # Without `start()`, the thread only lives for the call
    timer.wake()
    assert called.wait(10)

    called.clear()
    timer.start()
    timer.wake()
    assert called.wait(10)

    timer.stop()
    called.clear()
    timer.wake()
    assert called.wait(10)


def test_timer_no_wake_lost_when_the_thread_ends():
    calls = 0

    def count():
        nonlocal calls
        calls += 1

    timer = RepeatedTimer(3600, count)
    for i in range(1, 2001):
        assert timer.flush(10)
        assert calls == i


def test_timer_flush_timeout():
    release = Event()
    timer = RepeatedTimer(3600, lambda: release.wait(10))
    assert timer.flush(0.01) is False
    release.set()
    assert timer.flush(10) is True


def test_timer_thread_cannot_start():
    called = Event()
    timer = RepeatedTimer(3600, called.set)
    with patch.object(Thread, "start", side_effect=RuntimeError("no thread")):
        timer.wake()
    assert not called.is_set()
    # The next call tries again
    timer.wake()
    assert called.wait(10)


def test_timer_start_tries_again_when_the_thread_cannot_start():
    called = Event()
    timer = RepeatedTimer(0.01, called.set)
    with patch.object(Thread, "start", side_effect=RuntimeError("no thread")):
        timer.start()
    timer.start()
    assert called.wait(10)
    timer.stop()


def test_timer_never_runs_two_calls_at_once():
    """Even when the timer is woken up while its thread ends"""
    concurrent = 0
    max_concurrent = 0

    def count():
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        sleep(0.01)
        concurrent -= 1

    # Without `start()`, the thread ends as soon as it has nothing left to do
    timer = RepeatedTimer(3600, count)

    class WokenUpQueue:
        """Wake the timer up each time its thread checks if it can end"""

        def __init__(self):
            self.queue = SimpleQueue()
            self.get, self.put = self.queue.get, self.queue.put
            self.waking_up = False
            self.nb_left = 10

        def empty(self):
            if (
                current_thread().name == "repeated-timer"
                and self.nb_left
                and not self.waking_up
            ):
                self.nb_left -= 1
                self.waking_up = True
                timer.wake()
                self.waking_up = False
            return self.queue.empty()

    timer._signal = WokenUpQueue()
    timer.wake()
    while timer._signal.nb_left:
        assert timer.flush(10)

    assert timer.flush(10)
    assert max_concurrent == 1


def test_timer_flush_calls_on_end_even_after_the_timeout():
    release, ended = Event(), Event()
    timer = RepeatedTimer(3600, lambda: release.wait(10))
    assert timer.flush(0.01, on_end=ended.set) is False
    assert not ended.is_set()
    release.set()
    assert ended.wait(10)


def test_timer_survives_an_error_of_on_end():
    calls = []
    called_again = Event()

    def count():
        calls.append(1)
        if len(calls) == 3:
            called_again.set()

    timer = RepeatedTimer(0.01, count)
    # Both are pending when the thread starts
    ended = Event()
    timer._flush_requests.append((ended, None))
    assert timer.flush(10, on_end=Mock(side_effect=ValueError)) is True
    assert ended.wait(10)

    timer.start()
    assert timer.flush(10, on_end=Mock(side_effect=ValueError)) is True
    calls.clear()
    assert called_again.wait(10)
    timer.stop()
