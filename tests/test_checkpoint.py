import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from threading import Lock
from unittest.mock import MagicMock, patch

import pytest

from sekoia_automation.checkpoint import (
    Checkpoint,
    CheckpointCursor,
    CheckpointDatetime,
    CheckpointDatetimeBase,
    CheckpointTimestamp,
    TimeUnit,
)
from sekoia_automation.storage import PersistentJSON


@pytest.fixture
def fake_time():
    yield datetime(2022, 11, 5, 11, 59, 59, tzinfo=UTC)


@pytest.fixture
def patch_datetime_now(fake_time):
    with patch("sekoia_automation.checkpoint.datetime") as mock_datetime:
        mock_datetime.now.return_value = fake_time
        mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)
        mock_datetime.fromtimestamp = lambda ts: datetime.fromtimestamp(ts)
        yield mock_datetime


def test_checkpoint_cursor(storage):
    check = CheckpointCursor(path=storage)
    assert check.offset is None

    check.offset = "cursor:123"
    assert check.offset == "cursor:123"


def test_checkpoint_datetime_without_data(storage, patch_datetime_now, fake_time):
    check = CheckpointDatetime(
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=30),
    )

    # try without any data
    datetime_expected = fake_time - timedelta(minutes=5)
    assert check.offset.isoformat() == datetime_expected.isoformat()


def test_checkpoint_datetime_old(storage, patch_datetime_now, fake_time):
    check = CheckpointDatetime(
        path=storage, start_at=timedelta(minutes=5), ignore_older_than=timedelta(days=7)
    )

    # try very old
    with check._context as cache:
        cache["most_recent_date_seen"] = "2022-02-22T16:16:46+00:00"

    datetime_expected = fake_time - timedelta(days=7)
    assert check.offset.isoformat() == datetime_expected.isoformat()


def test_checkpoint_datetime_subkey(storage, patch_datetime_now, fake_time):
    check = CheckpointDatetime(
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=30),
        subkey="thread-1",
    )

    check.offset = fake_time
    with check._context as cache:
        assert "thread-1" in cache
        assert "most_recent_date_seen" in cache["thread-1"]


def test_checkpoint_timestamp_seconds_without_data(
    storage, patch_datetime_now, fake_time
):
    check = CheckpointTimestamp(
        time_unit=TimeUnit.SECOND,
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=30),
    )

    # try without any data
    datetime_expected = fake_time - timedelta(minutes=5)
    assert check.offset == int(datetime_expected.timestamp())


def test_checkpoint_timestamp_seconds_old(storage, patch_datetime_now, fake_time):
    check = CheckpointTimestamp(
        time_unit=TimeUnit.SECOND,
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=7),
    )

    # try very old
    with check._context as cache:
        cache["most_recent_date_seen"] = "2022-02-22T16:16:46+00:00"

    datetime_expected = fake_time - timedelta(days=7)
    assert check.offset == int(datetime_expected.timestamp())


def test_checkpoint_timestamp_seconds(storage, patch_datetime_now, fake_time):
    check = CheckpointTimestamp(
        time_unit=TimeUnit.SECOND,
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=7),
    )

    # try specific checked time
    with check._context as cache:
        cache["most_recent_date_seen"] = "2024-05-16T13:36:47+03:00"

    assert check.offset == 1715855807


def test_checkpoint_timestamp_milliseconds_without_data(
    storage, patch_datetime_now, fake_time
):
    check = CheckpointTimestamp(
        time_unit=TimeUnit.MILLISECOND,
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=30),
    )

    # try without any data
    datetime_expected = fake_time - timedelta(minutes=5)
    assert check.offset == int(datetime_expected.timestamp() * 1000)


def test_checkpoint_timestamp_milliseconds_old(storage, patch_datetime_now, fake_time):
    check = CheckpointTimestamp(
        time_unit=TimeUnit.MILLISECOND,
        path=storage,
        start_at=timedelta(minutes=5),
        ignore_older_than=timedelta(days=7),
    )

    # try very old
    with check._context as cache:
        cache["most_recent_date_seen"] = "2022-02-22T16:16:46+00:00"

    datetime_expected = fake_time - timedelta(days=7)
    assert check.offset == int(datetime_expected.timestamp() * 1000)


def test_checkpoints_on_same_file_keep_each_other_keys(storage):
    """Regression: checkpoints with different subkeys on the same file used to
    write back stale copies of each other's offsets."""
    now = datetime.now(UTC)

    def checkpoint(subkey: str) -> CheckpointDatetime:
        return CheckpointDatetime(
            path=storage,
            start_at=timedelta(days=7),
            ignore_older_than=timedelta(days=7),
            subkey=subkey,
        )

    signin, directory = checkpoint("signin"), checkpoint("directory")
    context = PersistentJSON("context.json", storage)

    for i in range(3):
        offset = now - timedelta(minutes=10 - i)
        directory.offset = offset
        with context as cache:
            cache["dedup"] = [f"id-{i}"]
        # last cycle: only the directory stream advances
        if i < 2:
            signin.offset = offset

    expected_signin = now - timedelta(minutes=9)
    expected_directory = now - timedelta(minutes=8)

    # Read back from disk in a fresh process, so the shared in-memory state
    # cannot hide a persistence failure
    script = (
        "import json, sys\n"
        "from datetime import timedelta\n"
        "from pathlib import Path\n"
        "from sekoia_automation.checkpoint import CheckpointDatetime\n"
        "path = Path(sys.argv[1])\n"
        "kw = dict(start_at=timedelta(days=7), ignore_older_than=timedelta(days=7))\n"
        "print(json.dumps({\n"
        "    'signin': CheckpointDatetime(path, subkey='signin', **kw)"
        ".offset.isoformat(),\n"
        "    'directory': CheckpointDatetime(path, subkey='directory', **kw)"
        ".offset.isoformat(),\n"
        "    'file': json.loads((path / 'context.json').read_text()),\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(storage)],
        capture_output=True,
        text=True,
        check=True,
    )
    restarted = json.loads(result.stdout)

    assert restarted["signin"] == expected_signin.isoformat()
    assert restarted["directory"] == expected_directory.isoformat()
    assert restarted["file"]["dedup"] == ["id-2"]


def test_abstract_methods_raise(storage):
    check = CheckpointDatetime(path=storage)

    with pytest.raises(NotImplementedError):
        Checkpoint.offset.fget(check)
    with pytest.raises(NotImplementedError):
        Checkpoint.offset.fset(check, None)
    with pytest.raises(NotImplementedError):
        CheckpointDatetimeBase.from_datetime(check, datetime.now(UTC))
    with pytest.raises(NotImplementedError):
        CheckpointDatetimeBase.to_datetime(check, datetime.now(UTC))


def test_checkpoint_datetime_with_lock(storage, patch_datetime_now, fake_time):
    lock = MagicMock(wraps=Lock())
    check = CheckpointDatetime(path=storage, lock=lock)

    check.offset = fake_time
    assert lock.acquire.call_count == lock.release.call_count == 2

    with check._context as cache:
        assert cache["most_recent_date_seen"] == fake_time.isoformat()
    assert CheckpointDatetime(path=storage).offset == fake_time


def test_checkpoint_timestamp_nanoseconds(storage, patch_datetime_now, fake_time):
    check = CheckpointTimestamp(path=storage, time_unit=TimeUnit.NANOSECOND)

    # 2022-11-05T11:59:59Z, written independently of the conversion under test
    nanoseconds = 1_667_649_599_000_000_000
    assert check.to_datetime(nanoseconds) == fake_time
    assert check.from_datetime(fake_time) == nanoseconds


def test_checkpoint_timestamp_invalid_unit(storage):
    check = CheckpointTimestamp(path=storage, time_unit=None)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="no such time unit"):
        _ = check.multiplier


def test_checkpoint_cursor_with_lock_and_subkey(storage):
    lock = MagicMock(wraps=Lock())
    check = CheckpointCursor(path=storage, lock=lock, subkey="thread-1")
    other = CheckpointCursor(path=storage, subkey="thread-2")

    assert check.offset is None
    check.offset = "cursor:1"
    other.offset = "cursor:2"
    check.offset = "cursor:3"

    assert check.offset == "cursor:3"
    assert other.offset == "cursor:2"
    assert lock.acquire.call_count == lock.release.call_count == 4
