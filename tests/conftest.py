import asyncio
import random
import threading
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from unittest.mock import Mock, PropertyMock, patch

import aioresponses.core
import pytest
import requests_mock
import sentry_sdk
from aiohttp.client_reqrep import ClientResponse as AioHttpClientResponse
from faker import Faker

from sekoia_automation import constants
from sekoia_automation import storage as storage_module
from sekoia_automation.configuration.filesystem import FileSystemConfiguration
from sekoia_automation.module import Module
from sekoia_automation.trigger import Trigger


class _CompatClientResponse(AioHttpClientResponse):
    def __init__(self, *args, stream_writer=None, **kwargs):
        if stream_writer is None:
            stream_writer = Mock()
        super().__init__(*args, stream_writer=stream_writer, **kwargs)


@pytest.fixture
def storage():
    new_storage = Path(mkdtemp())

    yield new_storage

    rmtree(new_storage.as_posix())


FAKE_URL = "http://sekoia-playbooks/endpoint"
DEFAULT_ARGUMENTS = {"key1": "value1"}
MANIFEST_WITH_SECRETS = {"configuration": {"secrets": ["a value"]}}
TRIGGER_SECRETS = {"api_key": "bar", "password": "baz"}


@pytest.fixture
def mock_volume():
    def mocked_load_config(module, file_name, type_="str", non_exist_ok=False):
        if "token" in file_name:
            return "token"
        elif "callback" in file_name:
            return FAKE_URL
        elif "sentry" in file_name:
            return None
        else:
            return DEFAULT_ARGUMENTS

    original_method = Module.load_config
    Module.load_config = mocked_load_config

    yield

    Module.load_config = original_method


@pytest.fixture
def config():
    return FileSystemConfiguration()


@pytest.fixture
def config_storage(config):
    old_config_storage = FileSystemConfiguration.VOLUME_PATH
    FileSystemConfiguration.VOLUME_PATH = mkdtemp()
    storage_module.VOLUME_PATH = FileSystemConfiguration.VOLUME_PATH

    yield Path(FileSystemConfiguration.VOLUME_PATH)

    rmtree(FileSystemConfiguration.VOLUME_PATH)
    FileSystemConfiguration.VOLUME_PATH = old_config_storage


@pytest.fixture
def tls_storage():
    old_tls_storage = constants.TLS_VOLUME_PATH
    constants.TLS_VOLUME_PATH = mkdtemp()
    storage_module.TLS_VOLUME_PATH = constants.TLS_VOLUME_PATH

    yield Path(constants.TLS_VOLUME_PATH)

    rmtree(constants.TLS_VOLUME_PATH)
    constants.TLS_VOLUME_PATH = old_tls_storage


@pytest.fixture
def mocked_trigger_logs():
    with (
        patch.object(
            Trigger,
            "logs_url",
            new_callable=PropertyMock,
            return_value="http://sekoia-playbooks/logs",
        ),
        patch.object(
            Trigger,
            "secrets_url",
            new_callable=PropertyMock,
            return_value="http://sekoia-playbooks/secrets",
        ),
        patch.object(
            Trigger,
            "callback_url",
            new_callable=PropertyMock,
            return_value="http://sekoia-playbooks/callback",
        ),
        patch.object(Trigger, "token", return_value="secure_token"),
    ):
        with requests_mock.Mocker() as mock:
            mock.post("http://sekoia-playbooks/logs")

            yield mock

            # Logs are sent in the background: don't let a thread outlive the mock, its
            # requests would reach the mock of the next test
            for thread in threading.enumerate():
                if thread.name == "repeated-timer":
                    thread.join(timeout=5)


@pytest.fixture(scope="session")
def event_loop():
    """
    Create event loop for pytest.mark.asyncio.

    Yields:
        loop:
    """
    policy = asyncio.get_event_loop_policy()
    loop = policy.new_event_loop()

    yield loop

    loop.close()


@pytest.fixture(scope="session")
def faker_locale() -> list[str]:
    """
    Configure Faker to use correct locale.

    Returns:
        List[str]:
    """
    return ["en"]


@pytest.fixture(scope="session")
def faker_seed() -> int:
    """
    Configure Faker to use correct seed.

    Returns:
        int:
    """
    return random.randint(1, 10000)


@pytest.fixture(scope="session")
def session_faker(faker_locale: list[str], faker_seed: int) -> Faker:
    """
    Configure session lvl Faker to use correct seed and locale.

    Args:
        faker_locale: List[str]
        faker_seed: int

    Returns:
        Faker:
    """
    instance = Faker(locale=faker_locale)
    instance.seed_instance(seed=faker_seed)

    return instance


@pytest.fixture(autouse=True)
def stop_sentry():
    yield
    client = sentry_sdk.get_client()
    client.close(timeout=2.0)
    # A closed client stays active: it would still serialize every exception
    # captured by the next tests. Remove it, so that they run without Sentry.
    sentry_sdk.get_global_scope().set_client(None)
    Module._sentry_client = None
    Module._sentry_options = None


@pytest.fixture(autouse=True)
def patch_aioresponses_client_response(monkeypatch):
    monkeypatch.setattr(
        aioresponses.core,
        "ClientResponse",
        _CompatClientResponse,
    )
