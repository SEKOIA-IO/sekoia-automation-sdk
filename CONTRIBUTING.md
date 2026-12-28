# How to contribute

In order to run the test and the lint check of the project [`uv`](https://docs.astral.sh/uv/) must be installed.

## Installing dependencies

Once uv is installed, installing the project's dependencies is a matter of running the following command:

```shell
uv sync --all-extras
```

## Testing

To run the project tests simply run the following command:

```shell
uv run pytest
```

## Coding conventions

### Code formatting & linting

The Python files of the project are formatted using [Ruff](https://docs.astral.sh/ruff/).

To format the code before committing it you can run:

```shell
uv run ruff format .
```

### Code linting

To validate the code against the rules of the project [Ruff](https://docs.astral.sh/ruff/) is required.

Linting can be executed with the following command:

```shell
uv run ruff check --fix .
```

### Type checking

The project relies on [mypy](https://mypy.readthedocs.io/en/stable/) to type check python files.

Type checking can be achieved with the following command:

```shell
uv run mypy --install-types .
```

### Pre-commit hooks

Pre-commit hooks can be installed using the [pre-commit](https://pre-commit.com) tool.
Once the tool is installed the pre-commit hooks must be added to git by running the command

```shell
pre-commit install
```

## Releasing

Every pull request that changes the package is released once merged. A change to the package is a change to any file in `sekoia_automation/`, or to the package metadata in `pyproject.toml` (the `[project]` table, e.g. the dependencies, `[build-system]` or `[tool.hatch]`). Such a pull request must:

1. bump `version` in `pyproject.toml`, following [Semantic Versioning](https://semver.org/spec/v2.0.0.html), and run `uv lock` to update `uv.lock`;
2. add a `## X.Y.Z - YYYY-MM-DD` section for this version to `CHANGELOG.md`, describing the changes.

The `Check version bump` job fails until both are done. Pull requests that only change tests, CI, documentation or tooling configuration don't need a new version.

When a pull request is merged to `main` with a new version, the `Release` workflow publishes the version to PyPI, then creates the `vX.Y.Z` tag and the GitHub release, with the changelog section as release notes. If a release fails, re-run the failed jobs of its `Release` run.
