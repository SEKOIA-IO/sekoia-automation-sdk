from threading import Event, Thread
from time import sleep
from unittest.mock import patch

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
