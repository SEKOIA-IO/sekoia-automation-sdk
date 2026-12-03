DOCKER_REGISTRY = "ghcr.io"
DOCKER_NAMESPACE = "sekoia-io"
DOCKER_PREFIX = "automation-module"
HWL_IMAGE_SUFFIX = "-hwl"

# The HWL files of a module are the YAML files of the subdirectories of `hwl`
HWL_DIRECTORY = "hwl"
HWL_SUFFIXES = (".yml", ".yaml")
# The workflows run as actions by the HWL image of the module
HWL_ACTIONS_DIRECTORY = "actions"
# The directories of the HWL documents stored with the module, and their kind
HWL_DOCUMENT_KINDS = {
    "connections": "connection",
    "tables": "table",
    "dialects": "dialect",
}
# The file names, without suffix, that Symphony accepts for HWL actions
HWL_ACTION_FILE_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
# Seconds to connect to Symphony, and to wait for its answer, when synchronizing
# HWL documents, which Symphony validates before answering
HWL_DOCUMENTS_TIMEOUT = (10, 120)
# The error code of Symphony when no HWL runtime can validate the documents
HWL_RUNTIME_UNAVAILABLE_CODE = "SYM290"
# The error code of Symphony for a missing module, unlike a missing endpoint
MODULE_NOT_FOUND_CODE = "SYM114"
