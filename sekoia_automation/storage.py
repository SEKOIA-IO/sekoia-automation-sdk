import hashlib
import threading
import uuid
from functools import lru_cache
from json.decoder import JSONDecodeError
from pathlib import Path
from weakref import WeakValueDictionary

import boto3
import meteorjson
from botocore.config import Config
from loguru import logger
from s3path import S3Path, configuration_map, register_configuration_parameter
from tenacity import retry, stop_after_attempt, wait_exponential

from sekoia_automation import constants
from sekoia_automation.configuration import Configuration, get_configuration
from sekoia_automation.utils import capture_retry_error, chunks

FilePath = Path | str
UPLOAD_CHUNK_SIZE = 1024 * 1024 * 50  # 50MB

# Largest payload written to S3 with a single PutObject request. Bigger ones go
# through `S3Path.open()`, which uploads them in parts.
SINGLE_PUT_MAX_SIZE = UPLOAD_CHUNK_SIZE


@lru_cache
@retry(
    reraise=True,
    wait=wait_exponential(max=6),
    stop=stop_after_attempt(10),
    retry_error_callback=capture_retry_error,
)
def get_s3_data_path(configuration: Configuration | None = None) -> Path:
    configuration = configuration or get_configuration()

    ca_path, cert_path, key_path = _get_tls_client_credentials(configuration)
    config = Config()
    if cert_path and key_path:
        config = Config(client_cert=(cert_path, key_path))
    bucket_name = configuration.load("aws_bucket_name")

    boto3.setup_default_session(
        aws_access_key_id=configuration.load("aws_access_key_id"),
        aws_secret_access_key=configuration.load("aws_secret_access_key"),
        aws_session_token=configuration.load("aws_session_token", non_exist_ok=True),
        region_name=configuration.load("aws_default_region"),
    )
    base_path = S3Path(f"/{bucket_name}")

    # Allow to use S3 compatible backend (other than AWS)
    endpoint_url = configuration.load("aws_s3_endpoint_url")
    stack_resource = boto3.resource(
        "s3", endpoint_url=endpoint_url, verify=ca_path, config=config
    )
    register_configuration_parameter(base_path, resource=stack_resource)

    # This will also ensure that credentials are set and valid
    # It will raise NoCredentialsError or something similar in case of failure
    if not base_path.exists():
        raise ValueError("Bucket doesn't exist")
    return base_path


def _get_tls_client_credentials(
    configuration: Configuration | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    """
    Get the TLS client credentials if set. It returns the path to:
        * The certificate authority certificate
        * The client certificate
        * The client private key

    The cryptographic material is loaded from the following env variables/files:
        * CLIENT_CERT/client_cert
        * CLIENT_KEY/client_key
        * CA_CERT/ca_cert

    In order to be usable by the botocore lib the data is saved in the following files:
        * client.crt
        * client.key
        * ca.crt
    """
    configuration = configuration or get_configuration()

    volume = Path(constants.TLS_VOLUME_PATH)
    volume.mkdir(parents=True, exist_ok=True)

    ca_path = None
    if ca_cert := configuration.load("ca_cert", non_exist_ok=True):
        ca_path = volume.joinpath("ca.crt")
        ca_path.write_text(ca_cert)

    cert_path = None
    if client_cert := configuration.load("client_cert", non_exist_ok=True):
        cert_path = volume.joinpath("client.crt")
        cert_path.write_text(client_cert)

    key_path = None
    if client_key := configuration.load("client_key", non_exist_ok=True):
        key_path = volume.joinpath("client.key")
        key_path.write_text(client_key)

    return ca_path, cert_path, key_path


def write_bytes(filepath: Path, data: bytes) -> None:
    """Write `data` to `filepath`, replacing its content.

    On S3, a payload of up to `SINGLE_PUT_MAX_SIZE` bytes is sent with a single
    PutObject request. Writing through `S3Path.open()` always creates a
    multipart upload (three requests, and more I/O on the storage side), even
    for a file of a few bytes.
    """
    if isinstance(filepath, S3Path) and len(data) <= SINGLE_PUT_MAX_SIZE:
        # The resource and arguments `S3Path.open()` would use: registered or
        # default, e.g. ServerSideEncryption or ACL set with
        # `register_configuration_parameter(path, parameters=...)`
        resource, parameters = configuration_map.get_configuration(filepath)
        client = resource.meta.client
        accepted = client.meta.service_model.operation_model("PutObject").input_shape
        extra_args = {
            name: value
            for name, value in (parameters or {}).items()
            if name in accepted.members
        }
        client.put_object(
            Bucket=filepath.bucket, Key=filepath.key, Body=data, **extra_args
        )
        return

    with filepath.open("wb") as out:
        for chunk in chunks(data, UPLOAD_CHUNK_SIZE):
            out.write(chunk)


def get_local_data_path() -> Path:
    return Path(constants.DATA_STORAGE)


@lru_cache
def get_data_path(configuration: Configuration | None = None) -> Path:
    """Returns the Path object to use to manipulate files.

    It can be either an S3 Path or a regular one.

    If it is a S3 path it makes sure that the bucket exists
    and at the same time that the credentials are valid.

    For configuration options see
    https://boto3.amazonaws.com/v1/documentation/api/latest/guide/configuration.html
    """
    configuration = configuration or get_configuration()

    file_backend = configuration.load("file_backend", non_exist_ok=True)
    if file_backend is None or file_backend.upper() != "S3":
        path = get_local_data_path()
    else:
        path = get_s3_data_path(configuration)

    if sub_folder := configuration.load("sub_folder", non_exist_ok=True):
        path = path / sub_folder
    return path


def _digest(data: bytes) -> bytes:
    # A digest rather than the content, so big files are not kept in memory twice
    return hashlib.blake2b(data).digest()


class _SharedJSONState:
    """In-memory content of a JSON file and the lock guarding its transactions.

    One instance exists per file and process, shared by every `PersistentJSON`
    opened on that file.
    """

    __slots__ = ("__weakref__", "data", "loaded", "lock", "persisted")

    def __init__(self) -> None:
        self.data: dict = {}
        # Digest of the file content as last read or written,
        # None when unknown (file missing, unreadable or not loaded yet)
        self.persisted: bytes | None = None
        # Whether the file was read, even if it was missing or empty
        self.loaded = False
        self.lock = threading.RLock()


# Shared state per file, kept alive as long as a `PersistentJSON` uses it
_SHARED_STATES: "WeakValueDictionary[tuple[str, str], _SharedJSONState]" = (
    WeakValueDictionary()
)
_SHARED_STATES_LOCK = threading.Lock()


def _storage_key(filepath: Path) -> tuple[str, str]:
    """Return the identity of the file on its backend."""
    if isinstance(filepath, S3Path):
        return "s3", f"{filepath.bucket}/{filepath.key}"
    return "local", str(filepath.resolve())


def _get_shared_state(filepath: Path) -> _SharedJSONState:
    key = _storage_key(filepath)
    with _SHARED_STATES_LOCK:
        state = _SHARED_STATES.get(key)
        if state is None:
            state = _SharedJSONState()
            _SHARED_STATES[key] = state
        return state


class PersistentJSON:
    """This class can be used to easily synchronize JSON Serializable dicts
    with files on disk.

    It can be used as a faster / less risky alternative to `shelve` when
    the dict is JSON Serializable.

    All the instances opened on the same file in a process share the same data
    and lock: using the context manager is a transaction, so an instance never
    writes back keys that another instance changed in the meantime.

    Leaving the context manager writes the file only when the data differs
    from what was last read from or written to it.

    Args:
    ----
        filepath (str): path of the JSON file used to persist data.
    """

    def __init__(self, filepath: FilePath, data_path: Path | None = None):
        filepath = filepath if isinstance(filepath, Path) else Path(filepath)
        data_path = data_path or get_data_path()

        if filepath.is_absolute():
            self._filepath = filepath
        else:
            self._filepath = data_path / filepath

        self._state = _get_shared_state(self._filepath)

    @property
    def _data(self) -> dict:
        return self._state.data

    @_data.setter
    def _data(self, value: dict) -> None:
        self._state.data = value

    @retry(
        reraise=True,
        wait=wait_exponential(max=6),
        stop=stop_after_attempt(10),
        retry_error_callback=capture_retry_error,
    )
    def load(self):
        with self._state.lock:
            if self._state.loaded:
                return

            if self._filepath.is_file():
                with self._filepath.open("rb") as fd:
                    try:
                        self._data = meteorjson.loads(fd.read())
                        # Digest of the data serialized again, not of the bytes
                        # read: `__exit__` compares it with the serialized data,
                        # so a file written with another formatting would
                        # otherwise be rewritten once for nothing
                        self._state.persisted = _digest(meteorjson.dumps(self._data))
                    except JSONDecodeError:
                        # Leave persisted unset so the next exit rewrites the file
                        logger.warning(
                            "Invalid JSON content in {filepath}, starting empty",
                            filepath=str(self._filepath),
                        )
                        self._data = {}

            self._state.loaded = True

    def dump(self):
        with self._state.lock:
            self._write(meteorjson.dumps(self._data))

    @retry(
        reraise=True,
        wait=wait_exponential(max=6),
        stop=stop_after_attempt(10),
        retry_error_callback=capture_retry_error,
    )
    def _write(self, data: bytes) -> None:
        """Write the serialized data. The caller holds the lock."""
        write_bytes(self._filepath, data)
        self._state.persisted = _digest(data)

    def __enter__(self):
        self._state.lock.acquire()
        try:
            self.load()
        except BaseException:
            self._state.lock.release()
            raise

        return self._data

    def __exit__(self, _, __, ___):
        try:
            data = meteorjson.dumps(self._data)
            if _digest(data) != self._state.persisted:
                self._write(data)
        finally:
            self._state.lock.release()


@retry(
    reraise=True,
    wait=wait_exponential(max=6),
    stop=stop_after_attempt(10),
    retry_error_callback=capture_retry_error,
)
def temp_directory(data_path: Path | None = None) -> str:
    """Create a temporary directory inside data storage.

    Returns
    -------
        str: The name of the created directory.
    """
    data_path = data_path or get_data_path()
    name: str = str(uuid.uuid4())
    (data_path / name).mkdir(parents=True, exist_ok=True)

    return name


@retry(
    reraise=True,
    wait=wait_exponential(max=6),
    stop=stop_after_attempt(10),
    retry_error_callback=capture_retry_error,
)
def write(
    filename: str,
    content: dict | str,
    temp_dir: bool = True,
    data_path: Path | None = None,
) -> Path:
    """Write content to a file inside data Storage.

    Args:
        filename (str): name of the file to write data to.
        content (str/dict): content to write to the file.
        temp_dir (bool): set to False if there is no need to create
        a temporary directory for the file.

    Returns
    -------
        str: path of the file, relative to data Storage
    """
    data_path = data_path or get_data_path()
    directory: Path = data_path

    if temp_dir:
        directory = directory / temp_directory(data_path=data_path)

    filepath = directory.joinpath(filename)

    if isinstance(content, str):
        data = content.encode("utf-8")
    else:
        data = meteorjson.dumps(content)
    write_bytes(filepath, data)

    return filepath.relative_to(data_path)
