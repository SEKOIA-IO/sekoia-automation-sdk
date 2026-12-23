import io
import json
import os
import threading
import uuid
from pathlib import Path, PosixPath, WindowsPath
from unittest import mock

import boto3
import botocore.session
import pytest
from botocore.config import Config
from s3path import S3Path, configuration_map

from sekoia_automation import storage as storage_module
from sekoia_automation.storage import (
    SINGLE_PUT_MAX_SIZE,
    STORAGE_RETRY_TIMEOUT,
    PersistentJSON,
    _get_tls_client_credentials,
    get_data_path,
    get_s3_data_path,
    temp_directory,
    write,
    write_bytes,
)


def test_persistentjson(storage):
    # The first time, object should be an empty dict
    with PersistentJSON("test.json", data_path=storage) as cache:
        assert cache == {}
        cache["key"] = "value"

    # The second time, the object is retrieved
    with PersistentJSON("test.json", data_path=storage) as cache2:
        assert cache2 == {"key": "value"}

    # Make sure the file exists and has the correct content
    filepath = storage / "test.json"
    assert filepath.is_file()

    with filepath.open("r") as f:
        assert json.load(f) == {"key": "value"}


def test_persistentjson_writes_only_changes(storage):
    with PersistentJSON("test.json", data_path=storage) as cache:
        cache["key"] = "value"

    persistent = PersistentJSON("test.json", data_path=storage)
    with mock.patch.object(storage_module, "write_bytes") as write_mock:
        # Reading the data does not write the file again
        with persistent as cache:
            assert cache["key"] == "value"
        write_mock.assert_not_called()

        # Changing it does
        with persistent as cache:
            cache["key"] = "other"
        write_mock.assert_called_once_with(storage / "test.json", b'{"key":"other"}')

        # Setting the same value again does not
        with persistent as cache:
            cache["key"] = "other"
        write_mock.assert_called_once()


def test_persistentjson_creates_missing_file(storage):
    with PersistentJSON("test.json", data_path=storage) as cache:
        assert cache == {}

    assert (storage / "test.json").read_text() == "{}"


def test_persistentjson_rewrites_invalid_file(storage):
    (storage / "test.json").write_text("not json")

    with PersistentJSON("test.json", data_path=storage) as cache:
        assert cache == {}

    assert (storage / "test.json").read_text() == "{}"


def test_persistentjson_dump_always_writes(storage):
    persistent = PersistentJSON("test.json", data_path=storage)
    with persistent as cache:
        cache["key"] = "value"

    with mock.patch.object(storage_module, "write_bytes") as write_mock:
        persistent.dump()
    write_mock.assert_called_once()


def test_write_bytes_s3_single_put():
    resource = mock.Mock()
    path = S3Path("/bucket/dir/file.json")
    with mock.patch.object(
        configuration_map, "get_configuration", return_value=(resource, None)
    ) as get_configuration:
        write_bytes(path, b"data")

    get_configuration.assert_called_once_with(path)

    resource.meta.client.put_object.assert_called_once_with(
        Bucket="bucket", Key="dir/file.json", Body=b"data"
    )


def test_write_bytes_s3_single_put_applies_configured_arguments():
    resource = mock.Mock()
    s3_model = botocore.session.get_session().get_service_model("s3")
    resource.meta.client.meta.service_model = s3_model
    path = S3Path("/bucket/file.json")
    # Registered with `register_configuration_parameter(path, parameters=...)`
    parameters = {"ServerSideEncryption": "AES256", "ContinuationToken": "x"}
    with mock.patch.object(
        configuration_map, "get_configuration", return_value=(resource, parameters)
    ):
        write_bytes(path, b"data")

    # Like `S3Path.open()`: only the arguments PutObject accepts are passed
    resource.meta.client.put_object.assert_called_once_with(
        Bucket="bucket", Key="file.json", Body=b"data", ServerSideEncryption="AES256"
    )


def test_write_bytes_s3_large_payload_uses_multipart():
    resource = mock.Mock()
    path = S3Path("/bucket/file.json")
    data = b"x" * (SINGLE_PUT_MAX_SIZE + 1)
    with (
        mock.patch.object(
            configuration_map, "get_configuration", return_value=(resource, None)
        ),
        mock.patch.object(S3Path, "open", mock.mock_open()) as open_mock,
    ):
        write_bytes(path, data)

    resource.meta.client.put_object.assert_not_called()
    open_mock.assert_called_once_with("wb")
    written = b"".join(c.args[0] for c in open_mock.return_value.write.call_args_list)
    assert written == data


def test_write_bytes_local(storage):
    write_bytes(storage / "file.bin", b"data")
    assert (storage / "file.bin").read_bytes() == b"data"


def test_temp_directory(storage):
    directory = temp_directory(storage)
    assert (storage / directory).is_dir()


def test_write_basic(storage):
    filepath = write("test.txt", "content", temp_dir=False, data_path=storage)

    with (storage / filepath).open("r") as f:
        assert f.read() == "content"


def test_write_temp(storage):
    filepath = write("test.txt", "content", data_path=storage)
    dirname = os.path.dirname(filepath)

    assert storage.joinpath(dirname).is_dir()


def test_write_json(storage):
    filepath = write("test.txt", {"key": "value"}, data_path=storage)

    with (storage / filepath).open("r") as f:
        assert json.load(f) == {"key": "value"}


def test_get_data_path_for_local_storage():
    mock_file = mock.mock_open(read_data="local")
    with (
        mock.patch.object(Path, "is_file", return_value=True),
        mock.patch.object(Path, "open", mock_file),
    ):
        data_path = get_data_path()
        assert isinstance(data_path, PosixPath | WindowsPath)


def test_get_data_path_for_local_storage_sub_folder(config_storage):
    write_config_file(config_storage / "file_backend", "local")
    write_config_file(config_storage / "sub_folder", "sub")
    get_data_path.cache_clear()  # clear cache to avoid test isolation errors
    data_path = get_data_path()
    assert data_path == Path("/symphony_data/sub")


def write_config_file(filepath: Path, content: str | None):
    if content:
        with filepath.open("w") as f:
            f.write(content)


@pytest.mark.skipif(
    "{'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',"
    " 'AWS_BUCKET_NAME', 'AWS_DEFAULT_REGION'} \
    .issubset(os.environ.keys()) == False"
)
def test_get_data_path_for_remote_storage(config_storage):
    # arrange
    write_config_file(
        config_storage / "aws_access_key_id", os.environ["AWS_ACCESS_KEY_ID"]
    )
    write_config_file(
        config_storage / "aws_secret_access_key", os.environ["AWS_SECRET_ACCESS_KEY"]
    )
    write_config_file(config_storage / "aws_bucket_name", os.environ["AWS_BUCKET_NAME"])
    write_config_file(
        config_storage / "aws_default_region", os.environ["AWS_DEFAULT_REGION"]
    )
    write_config_file(
        config_storage / "aws_s3_endpoint_url", os.environ.get("AWS_S3_ENDPOINT_URL")
    )
    write_config_file(config_storage / "file_backend", "S3")

    # act
    data_path = get_data_path()
    assert isinstance(data_path, S3Path)

    filename = f"{uuid.uuid4()}.txt"
    write(filename, "hello", temp_dir=False, data_path=data_path)

    # assert
    session = boto3.session.Session()
    s3 = session.resource("s3", endpoint_url=os.environ.get("AWS_S3_ENDPOINT_URL"))
    bucket = s3.Bucket(os.environ["AWS_BUCKET_NAME"])
    buffer = io.BytesIO()
    bucket.download_fileobj(filename, buffer)
    assert buffer.getvalue().decode("utf-8") == "hello"


def test_get_tls_client_credentials_not_set():
    ca, cert, key = _get_tls_client_credentials()
    assert ca is None
    assert cert is None
    assert key is None


def test_get_tls_client_credentials(tls_storage):
    mocked = dict(CA_CERT="foo", CLIENT_CERT="bar", CLIENT_KEY="baz")
    with mock.patch.dict(os.environ, mocked):
        ca, cert, key = _get_tls_client_credentials()
        assert ca == Path(tls_storage).joinpath("ca.crt")
        assert Path(ca).exists()

        assert cert == Path(tls_storage).joinpath("client.crt")
        assert Path(cert).exists()

        assert key == Path(tls_storage).joinpath("client.key")
        assert Path(key).exists()


def test_get_s3_data_path(tls_storage):
    mocked = dict(
        AWS_BUCKET_NAME="bucket",
        AWS_ACCESS_KEY_ID="access_key",
        AWS_SECRET_ACCESS_KEY="secret",
        AWS_DEFAULT_REGION="fr",
        AWS_S3_ENDPOINT_URL="https://aws-fake_url.com",
        CA_CERT="foo",
        CLIENT_CERT="bar",
        CLIENT_KEY="baz",
    )
    with mock.patch.dict(os.environ, mocked), mock.patch("boto3.resource") as m:
        get_s3_data_path()
        # write_bytes sends single requests through the registered resource
        resource, _ = configuration_map.get_configuration(S3Path("/bucket/file"))
        assert resource is m.return_value
        first_call = m.mock_calls[0]
        assert first_call.args == ("s3",)

        config: Config | None = first_call.kwargs.pop("config", None)
        assert config is not None
        assert config.client_cert == (
            Path(tls_storage).joinpath("client.crt"),
            Path(tls_storage).joinpath("client.key"),
        )
        assert first_call.kwargs == {
            "endpoint_url": "https://aws-fake_url.com",
            "verify": Path(tls_storage).joinpath("ca.crt"),
        }


def test_persistentjson_instances_on_same_file_share_data(storage):
    (storage / "sub").mkdir()
    first = PersistentJSON("test.json", data_path=storage)
    second = PersistentJSON(storage / "sub" / ".." / "test.json")

    with first as cache:
        cache["first"] = 1
    with second as cache:
        cache["second"] = 2
    with first as cache:
        cache["first"] = 3

    assert json.loads((storage / "test.json").read_text()) == {
        "first": 3,
        "second": 2,
    }


def test_persistentjson_instances_on_other_files_do_not_share_data(storage):
    with PersistentJSON("a.json", data_path=storage) as cache:
        cache["key"] = "a"
    with PersistentJSON("b.json", data_path=storage) as cache:
        assert cache == {}


def test_persistentjson_shared_state_does_not_reread_s3():
    path = S3Path("/bucket/context.json")
    opener = mock.mock_open(read_data=b'{"key": "value"}')
    with (
        mock.patch.object(S3Path, "is_file", return_value=True) as is_file,
        mock.patch.object(S3Path, "open", opener),
    ):
        first = PersistentJSON(path)
        second = PersistentJSON(S3Path("/bucket/context.json"))
        for _ in range(3):
            with first as cache:
                cache["first"] = True
            with second as cache:
                assert cache["key"] == "value"
                assert cache["first"] is True

    read_calls = [c for c in opener.call_args_list if c.args[0] == "rb"]
    assert len(read_calls) == 1
    assert is_file.call_count == 1


def test_persistentjson_invalid_content(storage):
    (storage / "test.json").write_text("not json")

    with PersistentJSON("test.json", data_path=storage) as cache:
        assert cache == {}


def test_get_s3_data_path_missing_bucket(tls_storage, fake_clock):
    mocked = dict(
        AWS_BUCKET_NAME="bucket",
        AWS_ACCESS_KEY_ID="access_key",
        AWS_SECRET_ACCESS_KEY="secret",
        AWS_DEFAULT_REGION="fr",
        AWS_S3_ENDPOINT_URL="https://aws-fake_url.com",
    )
    get_s3_data_path.cache_clear()
    with (
        mock.patch.dict(os.environ, mocked),
        mock.patch("boto3.resource"),
        mock.patch.object(S3Path, "exists", return_value=False),
        pytest.raises(ValueError, match="Bucket doesn't exist"),
    ):
        get_s3_data_path()
    get_s3_data_path.cache_clear()


def test_get_data_path_for_s3_storage(config_storage):
    write_config_file(config_storage / "file_backend", "S3")
    get_data_path.cache_clear()
    try:
        with mock.patch(
            "sekoia_automation.storage.get_s3_data_path",
            return_value=S3Path("/bucket"),
        ):
            assert get_data_path() == S3Path("/bucket")
    finally:
        get_data_path.cache_clear()


def test_persistentjson_releases_lock_when_load_fails(storage, fake_clock):
    persistent = PersistentJSON("test.json", data_path=storage)
    with (
        mock.patch.object(Path, "is_file", side_effect=OSError("unavailable")),
        pytest.raises(OSError, match="unavailable"),
    ):
        with persistent:
            pass  # pragma: no cover

    # Another thread can start a transaction on the file
    acquired: list[bool] = []

    def start_transaction():
        acquired.append(persistent._state.lock.acquire(timeout=1))
        if acquired[-1]:
            persistent._state.lock.release()

    thread = threading.Thread(target=start_transaction)
    thread.start()
    thread.join()
    assert acquired == [True]


class FakeClock:
    """Stands for the `time` module in tenacity: sleeping moves the clock."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_clock():
    clock = FakeClock()
    with (
        mock.patch("tenacity.time", clock),
        mock.patch("tenacity.nap.time", clock),
    ):
        yield clock


def test_persistentjson_write_retries_past_ten_attempts(storage, fake_clock):
    persistent = PersistentJSON("test.json", data_path=storage)
    with mock.patch.object(
        storage_module,
        "write_bytes",
        side_effect=[OSError("unavailable")] * 12 + [None],
    ) as write_bytes_mock:
        with persistent as cache:
            cache["key"] = "value"

    assert write_bytes_mock.call_count == 13
    assert fake_clock.now < STORAGE_RETRY_TIMEOUT
    assert max(fake_clock.sleeps) == 30


def test_persistentjson_write_stops_retrying_after_timeout(storage, fake_clock):
    persistent = PersistentJSON("test.json", data_path=storage)
    with (
        mock.patch.object(
            storage_module, "write_bytes", side_effect=OSError("unavailable")
        ) as write_bytes_mock,
        pytest.raises(OSError, match="unavailable"),
    ):
        with persistent as cache:
            cache["key"] = "value"

    # Waits of 1, 2, 4, 8, 16 then 30 seconds until 300 seconds have passed
    assert fake_clock.now == 301
    assert write_bytes_mock.call_count == len(fake_clock.sleeps) + 1 == 15


def test_write_retries_only_the_failed_step(storage, fake_clock):
    with mock.patch.object(
        storage_module,
        "write_bytes",
        side_effect=[OSError("unavailable")] * 12 + [None],
    ) as write_bytes_mock:
        write("test.txt", "content", data_path=storage)

    # One temp directory and one 300 s budget: the retry is not stacked on another one
    assert len([p for p in storage.iterdir() if p.is_dir()]) == 1
    assert write_bytes_mock.call_count == 13
    assert fake_clock.now < STORAGE_RETRY_TIMEOUT


def test_write_stops_retrying_after_timeout(storage, fake_clock):
    with (
        mock.patch.object(
            storage_module, "write_bytes", side_effect=OSError("unavailable")
        ),
        pytest.raises(OSError, match="unavailable"),
    ):
        write("test.txt", "content", data_path=storage)

    assert fake_clock.now == 301


def test_persistentjson_nested_contexts_on_empty_file(storage):
    (storage / "test.json").write_text("{}")
    first = PersistentJSON("test.json", data_path=storage)
    second = PersistentJSON("test.json", data_path=storage)

    with first as outer:
        with second as inner:
            inner["inner"] = 1
        outer["outer"] = 2

    assert json.loads((storage / "test.json").read_text()) == {
        "inner": 1,
        "outer": 2,
    }


def test_persistentjson_reads_missing_file_once(storage):
    persistent = PersistentJSON("test.json", data_path=storage)
    with mock.patch.object(Path, "is_file", return_value=False) as is_file:
        for _ in range(3):
            with persistent as cache:
                assert cache == {}

    assert is_file.call_count == 1


def test_persistentjson_invalid_utf8(storage):
    (storage / "test.json").write_bytes(b"\xff\xfe{}")

    with PersistentJSON("test.json", data_path=storage) as cache:
        assert cache == {}


def test_get_data_path_for_s3_storage_on_fission():
    from flask import Flask

    app = Flask(__name__)
    body = {"file_backend": "S3", "aws_bucket_name": "bucket"}
    get_data_path.cache_clear()
    try:
        with (
            mock.patch.dict(os.environ, {"SYMPHONY_RUNTIME": "fission"}),
            app.test_request_context("/", method="POST", json=body),
            mock.patch(
                "sekoia_automation.storage.get_s3_data_path",
                return_value=S3Path("/bucket"),
            ) as get_s3_data_path_mock,
        ):
            assert get_data_path() == S3Path("/bucket")

            # The configuration sent in the request body is handed on
            configuration = get_s3_data_path_mock.call_args.args[0]
            assert configuration.load("aws_bucket_name") == "bucket"
    finally:
        get_data_path.cache_clear()
