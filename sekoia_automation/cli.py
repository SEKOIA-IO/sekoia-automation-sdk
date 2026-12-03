import os
from enum import StrEnum
from pathlib import Path
from typing import Optional

try:
    import typer
    from cookiecutter.main import cookiecutter

    from sekoia_automation.scripts.action_runner import ModuleItemRunner
    from sekoia_automation.scripts.documentation.generate import (
        DocumentationGenerator,
        OutputFormat,
    )
    from sekoia_automation.scripts.files_generator import FilesGenerator
    from sekoia_automation.scripts.openapi import OpenApiToModule
    from sekoia_automation.scripts.sync_library import SyncLibrary
    from sekoia_automation.scripts.update_sdk_version import SDKUpdater
except ImportError as exc:  # pragma: no cover - tested in a subprocess
    raise SystemExit(
        "The sekoia-automation CLI requires optional dependencies "
        f"({exc.name} is missing).\n"
        "Install them with: pip install 'sekoia-automation-sdk[cli]'"
    ) from exc

app = typer.Typer(
    help="Sekoia.io's automation helper to generate playbook modules",
    rich_markup_mode="markdown",
)
OptionalStr = Optional[str]  # noqa: UP045


@app.command(name="generate-files-from-code")
def generate_files(
    module: Path = typer.Argument(
        Path("."),
        exists=True,
        file_okay=False,
        dir_okay=True,
        writable=True,
        help="Path to the module to work on",
    ),
):
    """
    Generate modules files from the actions and triggers python code.

    It will create:

        * The main python entrypoint

        * The actions manifests

        * The triggers manifests

        * Update the module manifest to add the configurations schema
    """
    FilesGenerator(module).execute()


class ModuleType(StrEnum):
    python = "python"
    hwl = "hwl"


@app.command(name="new-module")
def new_module(
    output_dir: Path = typer.Argument(
        ..., help="Path where the module must be created"
    ),
    module_name: str = typer.Option(..., help="Name of the module", prompt=True),
    description: str = typer.Option("", help="Description of the module", prompt=True),
    module_type: ModuleType = typer.Option(
        ModuleType.python, "--type", help="Kind of module to generate"
    ),
    overwrite_if_exists: bool = typer.Option(
        False, help="Overwrite the output directory if it exists"
    ),
    skip_hooks: bool = typer.Option(False, help="Skip hooks"),
):
    """
    Generate a new empty playbook module.

    The script will ask for:

        * The name of the module

        * Its description



    For a `python` module (default) it generates all the required files to have
    a working module:

        * The manifest

        * A docker file

        * The main entrypoint

        * A `pyproject.toml` file

        * A tests directory with some mocks

        * A base package for the module



    For a `hwl` module it only generates the manifest, a changelog and a logo.
    """
    module_dir = module_name.replace(" ", "")
    # The directory name must not escape output_dir
    if module_dir in ("", ".", "..") or Path(module_dir).name != module_dir:
        raise typer.BadParameter(
            "must not be empty or contain path separators", param_hint="module-name"
        )

    current_dir = Path(os.path.dirname(__file__)).resolve()
    template_dir = "template" if module_type == ModuleType.python else "template_hwl"
    template = current_dir / "scripts" / "new_module" / template_dir
    cookiecutter(
        template.as_posix(),
        overwrite_if_exists=overwrite_if_exists,
        output_dir=output_dir.as_posix(),
        no_input=True,
        extra_context={
            "module_name": module_name,
            "module_description": description,
            "module_dir": module_dir,
        },
        accept_hooks=not skip_hooks,
    )


@app.command(name="generate-documentation")
def generate_documentation(
    modules_path: Path = typer.Argument(..., help="Path to the playbook modules"),
    documentation_path: Path = typer.Argument(
        ..., help="Path to the documentation repository"
    ),
    module: OptionalStr = typer.Option(None, help="Module to deploy"),
    output_format: OutputFormat = typer.Option(
        OutputFormat.mkdocs, "--format", help="Documentation format"
    ),
    prune: bool = typer.Option(
        False,
        "--prune",
        help="GitBook, full run only: delete the pages of removed modules",
    ),
):
    """
    Generate modules documentation.

    This script generates modules documentation and add it to
    Sekoia.io's documentation repository.

    If a module is provided only the documentation for this module will be generated
    """
    DocumentationGenerator(
        modules_path=modules_path,
        documentation_path=documentation_path,
        module=module,
        output_format=output_format,
        prune=prune,
    ).generate()


class AuthenticationMode(StrEnum):
    basic = "basic"
    api_key = "apiKey"
    bearer = "bearer"


@app.command(name="openapi-to-module")
def openapi_to_module(
    modules_path: Path = typer.Argument(..., help="Path to the playbook modules"),
    swagger: str = typer.Argument(..., help="Path or URL to the swagger file"),
    tags: bool = typer.Option(False, help="Use Swagger Tags to get unique names"),
    authentication: AuthenticationMode | None = typer.Option(
        None,
        help="Authentication method to use."
        " It will override the one defined in the openapi file",
    ),
    auth_header: str = typer.Option(
        "Authorization", help="Authentication header to use"
    ),
):
    """
    This script generates a new module from an OpenAPI specification

    It will generate the module with the required code from a swagger file.
    """
    OpenApiToModule(
        modules_path=modules_path,
        swagger_file=swagger,
        use_tags=tags,
        authentication=authentication.value if authentication else None,
        auth_header=auth_header,
    ).run()


@app.command(name="synchronize-library")
def sync_library(
    playbook_url=typer.Argument(
        ..., envvar="PLAYBOOK_URL", help="URL of the Playbook API"
    ),
    api_key=typer.Argument(
        ..., envvar="PLAYBOOK_API_KEY", help="Secret key to connect to the Playbook API"
    ),
    modules_path: Path = typer.Option(".", help="Path to the playbook modules"),
    module: str = typer.Option("", help="Module to deploy. Default to all modules"),
    check_image_on_registry: bool = typer.Option(
        False, help="Whether to check registry for existing image"
    ),
    registry: OptionalStr = typer.Option(
        None, envvar="REGISTRY", help="Docker registry"
    ),
    namespace: OptionalStr = typer.Option(
        None, envvar="NAMESPACE", help="Docker namespace use by the images"
    ),
    registry_pat: OptionalStr = typer.Option(
        None, envvar="REGISTRY_PAT", help="Docker registry personal access token"
    ),
):
    """
    Synchronize the module library to Sekoia.io
    """
    SyncLibrary(
        playbook_url=playbook_url,
        api_key=api_key,
        modules_path=modules_path,
        module=module,
        registry_check=check_image_on_registry,
        registry=registry,
        namespace=namespace,
        registry_pat=registry_pat,
    ).execute()


@app.command(name="update-sdk-version")
def update_sekoia_library(
    modules_path: Path = typer.Option(".", help="Path to the playbook modules"),
):
    """
    Update SDK and bump version
    """
    SDKUpdater(modules_path=modules_path).update_sdk_version()


@app.command(name="run-action")
def run_action(
    data_path: Path = typer.Option(".", help="Path to the context data"),
    modules_path: Path = typer.Option(".", help="Path to the playbook modules"),
    module_name: str = typer.Option(..., help="Name of the module to test"),
    class_name: str = typer.Option(..., help="Class name of the action to test"),
    args: list[str] = typer.Argument(None, help="Module/Action configuration fields"),
):
    """
    Run an Action locally
    """
    kwargs = (
        {arg.split("=", maxsplit=1)[0]: arg.split("=", maxsplit=1)[1] for arg in args}
        if args
        else {}
    )
    module_runner = ModuleItemRunner(
        module_name=module_name,
        class_name=class_name,
        root_path=modules_path,
        data_path=data_path,
    )
    print(module_runner.run(args=kwargs))


if __name__ == "__main__":
    app()
