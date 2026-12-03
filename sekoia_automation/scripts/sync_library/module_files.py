import json
import re
from base64 import b64encode
from collections.abc import Collection
from pathlib import Path
from typing import NoReturn

import typer
import yaml
from rich import print
from slugify import slugify

from . import constants


def load_json_objects(module_path: Path, prefix: str) -> list:
    """Load the JSON files of a module whose name starts with a given prefix

    Args:
        module_path (Path): Path of the parent module
        prefix (str): Prefix of the files to load (action_, trigger_, connector_)

    Returns:
        list: List of objects related to the parent module
    """
    objects = []

    for filename in module_path.iterdir():
        if filename.name.endswith(".json") and filename.name.startswith(prefix):
            with filename.open() as fd:
                objects.append(json.load(fd))

    return objects


def load_actions(module_path: Path) -> list:
    """Load JSON files representing the actions linked to a module

    Args:
        module_path (Path): Path of the parent module

    Returns:
        list: List of actions related to the parent module
    """
    return load_json_objects(module_path, "action_")


def load_triggers(module_path: Path) -> list:
    """Load JSON files representing the triggers linked to a module

    Args:
        module_path (Path): Path of the parent module

    Returns:
        list: List of triggers related to the parent module
    """
    return load_json_objects(module_path, "trigger_")


def load_connectors(module_path: Path) -> list:
    """Load JSON files representing the connectors linked to a module

    Args:
        module_path (Path): Path of the parent module

    Returns:
        list: List of connectors related to the parent module
    """
    return load_json_objects(module_path, "connector_")


def hwl_action_to_payload(
    workflow: dict,
    filename: str,
    docker_image: str,
    module_properties: Collection[str] = (),
) -> dict:
    """Build the action object expected by the Playbook API from an HWL workflow

    The inputs and outputs of the workflow become the arguments and the results
    of the action, and its path the Docker parameters

    Args:
        workflow (dict): Content of the HWL action file
        filename (str): Path of the HWL action file in the module, which is its
            path in the HWL image
        docker_image (str): The docker image running the HWL actions of the module
        module_properties (Collection[str]): Names of the module configuration
            properties; the matching inputs are not arguments, the HWL runtime
            fills them from the module configuration

    Returns:
        dict: The action object

    Raises:
        typer.Exit: If the workflow has no name or no uuid, or invalid inputs or
            outputs
    """
    for field in ("name", "uuid"):
        if not isinstance(workflow, dict) or not workflow.get(field):
            print(f"[bold red][!] HWL action {filename} has no {field}")
            raise typer.Exit(code=1)

    inputs_definition = workflow.get("inputs") or {}
    outputs = workflow.get("outputs") or {}
    for key, value in (("inputs", inputs_definition), ("outputs", outputs)):
        if not isinstance(value, dict):
            print(f"[bold red][!] HWL action {filename}: {key} must be a mapping")
            raise typer.Exit(code=1)

    raw_inputs = {
        name: schema
        for name, schema in inputs_definition.items()
        if name not in module_properties
    }
    for name, schema in raw_inputs.items():
        if not isinstance(schema, dict):
            print(f"[bold red][!] HWL action {filename}: input {name} is invalid")
            raise typer.Exit(code=1)
    # Secret inputs are listed in the arguments instead of being flagged
    inputs = {
        name: {k: v for k, v in schema.items() if k != "secret"}
        for name, schema in raw_inputs.items()
    }
    secrets = [name for name, schema in raw_inputs.items() if schema.get("secret")]
    # Inputs having a default value or a constant do not need to be provided
    required = [k for k, v in inputs.items() if "default" not in v and "const" not in v]
    arguments: dict = {"type": "object", "properties": inputs}
    if required:
        arguments["required"] = required
    if secrets:
        arguments["secrets"] = secrets

    action = {
        "uuid": str(workflow["uuid"]),
        "name": workflow["name"],
        "slug": slugify(workflow["name"]),
        "docker": docker_image,
        "docker_parameters": filename,
        "arguments": arguments,
        "results": {"type": "object", "properties": outputs},
    }
    if workflow.get("description"):
        action["description"] = workflow["description"]

    return action


def _exit_invalid_hwl(message: str) -> NoReturn:
    print(f"[bold red][!] {message}")
    raise typer.Exit(code=1)


def list_hwl_files(module_path: Path) -> dict[str, list[Path]]:
    """List the HWL files of a module, by directory of `hwl`

    Every file of `hwl` must be a YAML file of one of its known directories:
    `actions` and the directories of the HWL documents. Hidden files (editor and
    system files) are ignored, as Symphony does; hidden directories are not.
    Symbolic links are refused, so that no file outside the module is read.

    Args:
        module_path (Path): Path of the module

    Returns:
        dict[str, list[Path]]: The sorted files of each directory that has some

    Raises:
        typer.Exit: If `hwl` is not a directory, if a file of `hwl` is elsewhere,
            is not a YAML file or is a symbolic link
    """
    root = module_path / constants.HWL_DIRECTORY
    if not root.exists() and not root.is_symlink():
        return {}
    if root.is_symlink() or not root.is_dir():
        _exit_invalid_hwl(f"{constants.HWL_DIRECTORY} must be a directory")

    directories = [constants.HWL_ACTIONS_DIRECTORY, *constants.HWL_DOCUMENT_KINDS]
    files: dict[str, list[Path]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_symlink():
            _exit_invalid_hwl(
                f"{constants.HWL_DIRECTORY}/{relative.as_posix()} is a symbolic link"
            )
        if path.is_dir() or path.name.startswith("."):
            continue
        directory = relative.parts[0] if len(relative.parts) == 2 else None
        if directory not in directories or path.suffix not in constants.HWL_SUFFIXES:
            _exit_invalid_hwl(
                f"{constants.HWL_DIRECTORY}/{relative.as_posix()} is not an HWL file: "
                "they are the YAML files of "
                + ", ".join(f"{constants.HWL_DIRECTORY}/{d}" for d in directories)
            )
        files.setdefault(directory, []).append(path)
    return files


def load_hwl_actions(
    module_path: Path, docker_image: str, module_properties: Collection[str] = ()
) -> list:
    """Load the HWL workflows of `hwl/actions` as actions of the module

    Args:
        module_path (Path): Path of the parent module
        docker_image (str): The docker image running the HWL actions of the module
        module_properties (Collection[str]): Names of the module configuration
            properties

    Returns:
        list: List of HWL actions related to the parent module

    Raises:
        typer.Exit: If an HWL file is misplaced or invalid, or if the module still
            has HWL actions at its root
    """
    misplaced = sorted(module_path.glob("action_*.yml"))
    if misplaced:
        _exit_invalid_hwl(
            f"HWL actions belong to {constants.HWL_DIRECTORY}/"
            f"{constants.HWL_ACTIONS_DIRECTORY}: move "
            + ", ".join(path.name for path in misplaced)
        )

    actions = []
    files = list_hwl_files(module_path).get(constants.HWL_ACTIONS_DIRECTORY, [])
    for path in files:
        relative = path.relative_to(module_path).as_posix()
        if not re.fullmatch(constants.HWL_ACTION_FILE_PATTERN, path.stem):
            _exit_invalid_hwl(
                f"HWL action {relative}: the file name must match "
                f"{constants.HWL_ACTION_FILE_PATTERN}"
            )
        try:
            with path.open() as fd:
                workflow = yaml.safe_load(fd)
        except yaml.YAMLError as e:
            _exit_invalid_hwl(f"HWL action {relative} is not valid YAML: {e}")
        # The HWL image holds the files of the module at the same paths
        actions.append(
            hwl_action_to_payload(workflow, relative, docker_image, module_properties)
        )

    return actions


def load_hwl_documents(module_path: Path) -> list[dict]:
    """Load the HWL documents of a module, as the Playbook API expects them

    The documents are the connection, tables and dialects of the module, whose
    kind is given by their directory. They are sent as written: Symphony
    validates them.

    Args:
        module_path (Path): Path of the module

    Returns:
        list[dict]: The path, kind and YAML text of each document

    Raises:
        typer.Exit: If an HWL file is misplaced, or a document is not UTF-8 text
    """
    documents = []
    for directory, paths in list_hwl_files(module_path).items():
        kind = constants.HWL_DOCUMENT_KINDS.get(directory)
        if kind is None:
            continue
        for path in paths:
            relative = path.relative_to(module_path).as_posix()
            try:
                source = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                _exit_invalid_hwl(f"HWL document {relative} is not UTF-8 text")
            documents.append({"path": relative, "kind": kind, "source": source})
    return sorted(documents, key=lambda document: document["path"])


def set_docker(manifests: list, module_docker_image: str) -> list:
    """Loops over the Docker name of objets linked to a module and adds the Docker
    version if missing

    Args:
        manifests (list): List of dict representing the objects to be checked
        module_docker_image (str): The docker image as defined in the module

    Returns:
        list: Modified version of the manifests received as parameter
    """

    for manifest in manifests:
        if "docker" not in manifest or manifest["docker"] != module_docker_image:
            manifest["docker"] = module_docker_image

    return manifests


def get_module_logo(module_path: Path) -> str | None:
    """Checks if a logo exists for a given module and returns its path

    Args:
        module_path (Path): Path to the module to be checked

    Returns:
        str | None: Path to the logo if it exists; None otherwise
    """
    svglogo_path = module_path / "logo.svg"
    pnglogo_path = module_path / "logo.png"

    if svglogo_path.is_file():
        prefix = "data:image/svg+xml;base64,"
        path_to_use = svglogo_path
    elif pnglogo_path.is_file():
        prefix = "data:image/png;base64,"
        path_to_use = pnglogo_path
    else:
        return None

    with path_to_use.open("rb") as f:
        return f"{prefix}{b64encode(f.read()).decode('utf-8')}"


def get_module_changelog(module_path: Path) -> str | None:
    """Checks if a changelog exists for a given module and returns its path

    Args:
        module_path (Path): Path to the module to be checked

    Returns:
        str | None: Path to the logo if it exists; None otherwise
    """
    changelog_path = module_path / "CHANGELOG.md"

    if not changelog_path.is_file():
        return None

    with changelog_path.open() as f:
        return f.read()
