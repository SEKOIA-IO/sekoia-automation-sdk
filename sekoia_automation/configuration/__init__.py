from sekoia_automation.configuration.base import Configuration
from sekoia_automation.configuration.filesystem import FileSystemConfiguration
from sekoia_automation.configuration.fission import FissionConfiguration
from sekoia_automation.settings import Settings


def get_configuration() -> Configuration:
    """
    Get the configuration instance to use in the module.

    On Fission, the configuration comes from the body of the current request;
    otherwise, it comes from the filesystem and the environment variables.
    """
    if Settings().fission_enabled:
        return FissionConfiguration()
    else:
        return FileSystemConfiguration()
