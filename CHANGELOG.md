# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

## 1.33.1 - 2026-12-28

### Fixed

- `Connector` and `AsyncConnector` no longer lose silently the events the intake
  refuses in a batch it accepts. The ones refused with a status that may not last
  (e.g. 500) are sent again, without the accepted ones, within the same retry
  policy as the push. If they are still refused in the end, they are counted in
  `undelivered_events`, and `AsyncConnector` raises an `IntakePushError`.
- The events the intake refuses for good, such as the ones that are too large
  (413), are logged and counted in `discarded_events`. They are no longer retried
  with the other events of a batch refused as a whole, and a batch made only of
  them no longer makes `AsyncConnector` raise an `IntakePushError`.
- Connectors measure the size of the events and of the batches in UTF-8 bytes, as
  the intake does, instead of characters. An event over 250,000 bytes because of
  its non-ASCII characters is discarded before the push.
- Connectors no longer push an empty batch before a first event larger than a
  batch.

## 1.33.0 - 2026-12-28

### Added

- Connectors count the events the intake did not accept in the
  `undelivered_events` metric. Its `reason` label is the HTTP status of the
  intake, `error` without one, or `cancelled` for the chunks `AsyncConnector`
  gives up because another chunk of the push failed.

### Changed

- The `forwarded_events` metric counts the events the intake accepted, instead
  of every event collected, also when a push of `AsyncConnector` fails after
  the intake accepted other batches or chunks.
- Connectors log each failed attempt to push events as a warning. `Connector`
  used to log only the last one, after one hour. The HTTP errors of the intake
  are logged locally and sent to the logs API, rate limited, but no longer
  reported to Sentry.
- The message of `IntakePushError` is now `The intake answered HTTP <status>:
  <reason>`, without the chunk and the attempt, which are in the local logs. The
  class moved to `sekoia_automation.exceptions` and can still be imported from
  `sekoia_automation.aio.connector`.

### Fixed

- `Connector` no longer retries for one hour a push of events the intake rejects
  for good: only connection errors, timeouts, HTTP 408, 422, 429 and 5xx are
  retried, as `AsyncConnector` does. The other HTTP errors end the push at once,
  with the response of the intake in the logs.
- `Connector` and `AsyncConnector` retry a 422 for 10 minutes instead of one
  hour, the time the intake takes to know the key of a new intake. Once the key
  was rejected that long, the next 422 are not retried until the intake accepts
  events again.

## 1.32.2 - 2026-12-23

### Changed

- The test suite runs about twice as fast, mainly because a test no longer
  leaves its Sentry client active for the next ones.

### Fixed

- `synchronize-library --check-image-on-registry` requires the module image
  only for modules with actions, triggers or connectors, the only ones that run
  in it. A module made only of its manifest, which has no image, no longer fails
  with `Image ... not available on registry`.

## 1.32.1 - 2026-12-20

### Changed

- `Action.execute()` no longer sets up the object storage before the action
  starts: `data_path` sets it up on first use. An action that reads and writes
  no file reports itself running about 0.2 to 0.5 s sooner, as it no longer
  creates an S3 client and checks the bucket. A storage that cannot be reached
  now fails the action after it reported itself running, with the same error
  and logs as before.

## 1.32.0 - 2026-12-16

### Added

- `AsyncConnector.close_session()` closes the intake session and forgets it
  with the rate limiter, so that modules no longer reset `_session` and
  `_rate_limiter` themselves.

### Fixed

- `AsyncConnector` creates a new intake session and rate limiter when the event
  loop changes or the session is closed. A connector run again on a new loop,
  e.g. by `asyncio.run()` after an error, no longer fails each push with
  `RuntimeError: Event loop is closed`.
- `AsyncConnector` waits between two attempts of a push without blocking the
  event loop, stops retrying once the connector is stopped, even during the
  wait between two attempts, and retries only
  connection errors, timeouts and HTTP 408, 422, 429 and 5xx. Other errors,
  such as the other HTTP 4xx, fail on the first attempt. An override of
  `_retry()` still sets the stop and wait strategies. A failed attempt on a
  connection error or a timeout is logged as a warning, which is sent to the
  logs API with the next batch instead of at once with a blocking request.
- When a chunk of a push fails, `AsyncConnector` cancels the other chunks still
  being sent before raising the error.
- `AsyncConnector` refreshes the time of the last events, which the health
  check relies on, only after a successful push of at least one chunk. A
  connector whose pushes all fail is now reported unhealthy and restarted.
- After a failed run, `AsyncConnector.async_run()` waits 5 seconds before the
  next one when the connector has no frequency, instead of running again at
  once. This wait, like the one of `frequency`, ends as soon as the connector
  is stopped, so that `close_session()` and `on_shutdown()` run before the end
  of the shutdown grace period.

## 1.31.0 - 2026-12-15

### Changed

- `PersistentJSON` writes its file on leaving the context manager only when the
  data changed, instead of on every use, including read-only ones. A file that
  is only read keeps its last-modified date: an S3 lifecycle rule expiring
  objects by age would now expire a checkpoint that stays unchanged.
- Files of up to 50 MB written to S3 by `PersistentJSON`, `write`,
  `Action.json_result` and connectors' events are sent with a single PutObject
  request instead of a multipart upload of three requests. Like `S3Path.open()`,
  it applies the arguments registered with `register_configuration_parameter`
  (e.g. `ServerSideEncryption`).

## 1.30.1 - 2026-12-14

### Changed

- `get_configuration()` detects Fission itself (with `Settings().fission_enabled`)
  and no longer takes a `fission_mode` argument.

### Fixed

- On Fission, the actions read and write their files on the S3 storage given in
  the request instead of the local disk of the pod.

## 1.30.0 - 2026-12-12

### Added

- `sync-library` synchronizes the HWL documents of a module: the YAML files of
  `hwl/connections`, `hwl/tables` and `hwl/dialects` become the whole set of
  documents of the module on Symphony, so the documents removed from the module
  are deleted. Where Symphony has no HWL runtime to validate them, or does not
  support HWL documents, the documents are left as they are, with a warning, and
  the rest of the module is still synchronized.

### Changed

- Replace `orjson`, which has unpatched critical vulnerabilities, with
  `meteorjson[orjson]`, the Trail of Bits fork that keeps the orjson API and
  adds the security fixes. The `orjson` extra installs a shim, so packages that
  import `orjson` use `meteorjson` too.
- HWL actions move from `action_*.yml` files at the root of a module to
  `hwl/actions/<name>.yml`, where `<name>` is made of lowercase letters, digits
  and underscores. Their Docker parameters are their path in the module (e.g.
  `hwl/actions/get_track.yml`). `sync-library` fails on a module that still has
  HWL actions at its root, or on any other file or symbolic link in `hwl`.

## 1.29.1 - 2026-12-07

### Changed

- Add Gitbook support in the documentation generator for automation modules

### Fixed

- Share one in-memory copy and one lock per file between `PersistentJSON`
  instances, so checkpoints on the same `context.json` no longer overwrite
  each other's offsets and resume from `start_at` after a restart
- Log a warning when a checkpoint finds no saved offset and starts from
  `start_at`, and when the file of a `PersistentJSON` is not valid JSON or
  not valid UTF-8, instead of failing on the latter
- Convert `CheckpointTimestamp` offsets in `TimeUnit.NANOSECOND` with a
  factor of 10^9 instead of 10^6, which handled microseconds
- Clear, in `sync-library`, the feature flags of a connector whose JSON no
  longer declares `feature_flags`, instead of leaving it hidden behind its old
  flag

## 1.29.0 - 2026-11-30

### Changed

- Actions, triggers and account validators send their requests to the Sekoia.io
  API (callbacks, secrets, logs) through one `requests.Session` per instance,
  which keeps no cookie: an action sets its task as running then sends its
  results over the same connection, instead of opening a new connection, with
  its TLS handshake, for each request.
- The CLI and code generation dependencies (`typer`, `cookiecutter`,
  `python-slugify`, `PyYAML`, `Jinja2`, `black` and `uv`) are now in the `cli`
  extra, so modules no longer install them. To use the `sekoia-automation`
  command, install `sekoia-automation-sdk[cli]`.

## 1.28.1 - 2026-11-26

### Added

- Asset connectors apply a reset jitter: after a schema-change checkpoint
  reset, the next full fetch is delayed by a per-configuration jitter (up to
  `RESET_JITTER_DEFAULT_MAX`, 3 hours by default) to spread the re-fetch burst
  across all configurations of the same connector. The delay is derived from
  the connector configuration UUID (random when no UUID is available) and can
  be bounded or disabled (`0`) with the `ASSET_CONNECTOR_RESET_JITTER_MAX` env
  variable.
- Asset connectors can pace their pushes: the `batch_push_interval`
  configuration field (overridable with the
  `ASSET_CONNECTOR_BATCH_PUSH_INTERVAL` env variable) sets the delay, in
  seconds, between two consecutive batch pushes of a fetch cycle. Defaults to
  `0` (no delay).
- Export `AssetConnectorBase`, the base class shared by `AssetConnector` and
  `AsyncAssetConnector`.

### Changed

- Require `sekoia-automation-models>=1.7.0`. The `batch_push_interval`
  configuration field is declared since 1.4.0.

### Fixed

- `AsyncAssetConnector` now falls back to the trigger configuration when the
  `connector_configuration` file is missing: it was catching
  `MissingActionArgumentError`, which is never raised there, instead of
  `MissingConfigurationError`.

## 1.28.0 - 2026-11-26

### Added

- Expose the `scalable_horizontally` and `scalable_vertically` labels of the
  running trigger/connector, read from its descriptor (default to `false`).
- Add a `--type` option (`python` by default, or `hwl`) to the `new-module` command.
  An `hwl` module only contains the manifest, a changelog and a logo.

### Changed

- Asset connectors log the code, message and details of a push error response,
  instead of its raw body.
- On an HTTP 429, asset connectors tell a reached asset connector limit from a
  rate limit, and log which limits are reached. Both still pause the connector
  and do not move the checkpoint.
- Refactor the publication script for the automation modules

### Fixed

- Fix f-strings in the publication script
- Start `AsyncConnector` and `AsyncAssetConnector` on Python 3.14, where `run()` stopped with "There is no current event loop in thread 'MainThread'": a new event loop is created when the thread has none

## 1.27.2 - 2026-11-04

### Changed

- Bump minimal versions for `uv` and `black` (security fixes) and update locked versions in `uv.lock`

## 1.27.1 - 2026-10-30

### Added

- Revert PEP 561 until the exposed types are improved.

## 1.27.0 - 2026-10-06

### Added

- Make package PEP 561 compatible to let Mypy use type checks.

### Changed

- Merge `lint` and `dev` dependency groups.
- Remove the `orjson` dependency contraint.

## 1.26.1 - 2026-10-02

### Fixed

- Fix memory leaks when several actions run in the same process (e.g. in
  Fission):
  - Detach the action log handler from the root logger once the action is
    executed, instead of keeping every past action alive.
  - Reuse the Sentry client across `Module` instances when the DSN and
    environment are unchanged, instead of creating (and leaking) a new client
    on each instantiation.

## 1.26.0 - 2026-09-11

### Fixed

- Correctly define the base directory (where `manifest.json` is located) in
  Fission environment.

### Added

- Use `pydantic-settings` to manage environment variables and Fission specific
  configuration.

### Changed

- Raise an explicit `MissingConfigurationError` in case of configuration error
  where we were previously raising a `FileNotFoundError` or `KeyError` depending
  on the execution runtime.
- Update `ruff` and apply latest rules on code.

### Removed

- Remove `Module.set_working_directory()` that was only used in tests.

## 1.25.0 - 2026-09-03

### Added

- Asset connectors now wait for the Task API to confirm the assets pushed to Sekoia.io were ingested, and report the outcome of the push task. The polling is tunable with the `ASSET_CONNECTOR_TASK_POLL_INTERVAL` and `ASSET_CONNECTOR_TASK_POLL_TIMEOUT` environment variables
- Support for trigger-level secrets: trigger configuration fields marked with
  `Field(json_schema_extra={"secret": True})` are emitted as `secrets` in the
  generated trigger manifest, and their values are fetched at startup from the
  same `/secrets` call already used for module secrets (via its `node_value`
  field). Resolution is best-effort: when the API does not serve trigger-level
  secrets yet, the value from the configuration file is kept, so the SDK stays
  compatible with an older platform.

## 1.24.0 - 2026-07-30

### Added

- Improve `GenericAPIAction` HTTP error messages by including HTTP status code and retry information (attempt count and retry count) for both immediate client errors and final retry failures
- Surface the underlying exception (type and message) final retry failures in the action logs and the Sentry notification
- Always log JSON-serializable content when request body is not JSON
- Handle HTTP 429 rate limiting on the asset connector push endpoint by pausing for the `Retry-After` duration (default: 1h, configurable).
- Refetch assets when a field mapping change is detected

### Changed

- The asset-connector models are now provided by the standalone `sekoia-automation-models` package (`>=1.1.0`). The `sekoia_automation.asset_connector.models.ocsf.*` modules and `sekoia_automation.asset_connector.models.connector` (`AssetItem`, `AssetList`, `DefaultAssetConnectorConfiguration`) are thin re-exports, so existing import paths keep working unchanged.

### Fixed

- Clamp the parsed asset-connector `Retry-After` value to `[0, 1h]` and reject non-finite values so a malformed server header can never trigger a negative sleep or an arbitrarily long pause
- Bound the async asset-connector rate-limit pause with a stop-aware wait that no longer leaks a worker thread per pause
- Keep `AssetConnector`/`AsyncAssetConnector` backward compatible by shipping default no-op `reset_checkpoint`/`get_mapped_fields` implementations instead of new abstract methods
- Fix test suite compatibility with Python 3.14 by patching `aioresponses` usage in tests and updating a CLI exception assertion to `typer.Exit`
- Fix CI Codecov upload on Python 3.12 by switching the Codecov action to the PyPI CLI path (`use_pypi: true`) to avoid GPG key validation failures

## 1.23.1 - 2026-05-26

### Fixed

- Raise exception on error when retrieving secrets

## 1.23.0 - 2026-05-12

### Added

- Introduce a new `SekoiaAutomationBaseModel` (preconfigured Pydantic’s `BaseModel`) to avoid int-to-str issues.
- Test SDK with Python 3.13 and 3.14.
- Introduce the timestepper system that splits a time range into smaller steps.

## 1.22.5 - 2026-04-13

### Removed

- Remove AWS async client helper (`sekoia_automation.aio.helpers.aws`) and its `aiobotocore` dependency

### Fixed

- Fix http client session handling in async connectors
- Delete time field from OCSF vulnerability model
- Fix the template for generating new automation modules to work with uv

## 1.22.4 - 2026-03-05

### Fixed

- Fix OCSF device model: simplify `DeviceTypeId`/`DeviceTypeStr` enums, add `Full_qualified_domain_name` field to `DeviceDataObject`, and make `DeviceEnrichmentObject` fields optional
- Fix OCSF user model: add `last_time_password_change` field to `UserDataObject`, make `UserEnrichmentObject` fields optional, and simplify `UserTypeId`/`UserTypeStr` enums

## 1.22.3 - 2026-02-20

### Fixed

- Add missing aiolimiter dependency required by async connector.
- fix device field in OCSF schema for assets

### Changed

- Move to `uv` to build project
- Update Ruff and fix existing files.
- Move away from `datetime.utcnow()` that is deprecated.
- Remove warning with Sentry and stop client on each test
- Fully move to Pydantic v2 and drop usage of `pydantic.v1` compatibility layer, that is not compatible with Python
  3.14.

## 1.22.2 - 2026-02-05

### Changed

- Update project dependencies and configuration
- New async asset connector base class

## 1.22.1 - 2026-01-15

### Fixed

- Fix some OCSF schema fields

## 1.22.0 - 2025-12-15

### Added

- Rate limit connector and trigger logs

## 1.21.2 - 2025-12-10

### Added

- Add organization Asset connector fields

## 1.21.1 - 2025-10-28

### Added

- Add Asset connector fields

## 1.21.0 - 2025-09-30

### Added

- Add support for Fission-based runtime configuration

### Changed

- Introduce a unified configuration abstraction
- Update frequency and batch size configuration parameters
- Improve sending assets log

### Fixed

- Check an API key is provided in the configuration, and add it to the Authorization header,
  when no authentication method is set in an action

## 1.20.2 - 2025-09-19

### Added

- Provide a request identifier when calling a trigger callback

### Fixed

- Updated new module template with correct dependencies
- Added absent descriptions to CLI commands

## 1.20.1 - 2025-09-15

### Fixed

- Fix checkpoint updates
- Improve error handling for asset connectors

## 1.20.0 - 2025-09-09

### Changed

- Improvements for AsyncConnector.
- Improvements for Async Http workflow
- Remove duplicated parts and make the code more uniform for async http workflow

### Fixed

- Fix some typing issues
- Updated typer version to fix CLI issues

## 1.19.3 - 2025-09-01

### Changed

- Add a default logo in the template used to generate new modules
- Remove `[]` around `Unreleased` entry in the changelog
- Include CONFIGURE.md into the generated documentation of automation modules

### Fixed

- Add users fields to enrichment
- Fix asset connector post url
- Update OCSF fields for software, user and vulnerability
- Fix some typos
- Add some extra tests for updating connector fields

## 1.19.2 - 2025-07-31

### Fixed

- Fix aiohttp dependency

## 1.19.1 - 2025-07-30

### Fixed

- Set aiohttp as a mandatory dependency for the SDK

## 1.19.0 - 2025-07-21

### Added

- Add the asset connectors to the SDK

## 1.18.5

### Fixed

- Fix the pydantic import in models.py of the template used to generate new modules
- Fix the typing of the `send_event` method in the `Trigger` class

## 1.18.4

### Changed

- Update version of AWS libraries

## 1.18.3

### Changed

- Move to Pydantic V2 as dependency

## 1.18.2

### Changed

- Lock boto3 to versions lower than 1.36
  - The new integrity algorithm doesn't work with third party object storage implementations

### Fixed

- Fixed template for module generation

## 1.18.1 - 2024-12-04

### Added

- Add the support to list type for action response
- Add a configuration part for action documentation

### Fixed

- Fix checkpoint for timestamps

## 1.18.0 - 2024-11-26

### Changed

- Add additional values to log events sent to the API
- In Generic actions, in case of error use the message from the response if available

## 1.17.2 - 2024-11-06

### Fixed

- Fix callback URL file for account validation

## 1.17.1 - 2024-11-04

### Fixed

- Change the way to handle docker image information when publishing a module
- Fix the module synchronization script

## 1.17.0 - 2024-11-04

### Added

- Add account validation (beta)

## 1.16.1 - 2024-10-30

### Changed

- Specify docker image when publishing a module
- Move from error to info the message when no event was collected from severals seconds

### Fixed

- Replace ulrllib.parse.urljoin by posixpath.join in AsyncConnector
- Fix tests for async version of connector.
- Fix support for boolean arguments in the json_argument method

## 1.16.0 - 2024-10-16

### Changed

- Update documentation generation command to follow new structure

## 1.15.1 - 2024-10-04

### Changed

- Improve retry on some HTTP errors

## [1.15.0] - 2024-09-28

### Changed

- Make the minimal Python version to 3.10.
- Replace isort, black and autoflake with Ruff.
- Update Mypy configuration.
- Improve CI to test the package with several versions of Python.
- Update some dependencies to their latest version
  (`requests-ratelimiter`, `typer`, `prometheus-client`) and some
  devel ones (`pytest`, `pytest-asyncio`, `pytest-env`, `faker`).

## [1.14.1] - 2024-09-10

### Fixed

- For GenericAPIAction, handle when the response is a no content response
- Fix dependency issue

## [1.14.0] - 2024-08-30

### Added

- Added universal classes for a checkpoint

### Changed

- Increase number of retries and time between retries when sending requests

## [1.13.0] - 2024-04-22

### Changed

- Increase the allowed size for events to 250 kio (instead of 64 kio)

## [1.12.2] - 2024-03-26

### Fixed

- Use file for batch url computation

## [1.12.1] - 2024-03-22

### Fixed

- Fixes batch url computation

## [1.12.0] - 2024-02-27

### Added

- Limit the number of concurrent async tasks run at the same time

### Changed

- When forwarding events, use a http session to reuse the existing HTTP connection
- Improve concurrency of async tasks that forward events

## [1.11.1] - 2024-01-29

### Fixed

- Fixes connector configuration file name

## [1.11.0] - 2024-01-17

### Changed

- remove redundant logs for connectors
- Upload files by chunks to support files bigger than 100MB


## [1.10.0] - 2023-12-12

### Added

- Add heartbeat in triggers
  The heartbeat allows to mark the trigger as not alive if no heartbeat was received for a certain amount of time.
  To support this feature triggers must:
    - Set the `last_heartbeat_threshold` class attribute to a value greater than 0
    - Call periodically `self.heartbeat()` to update the last heartbeat date

## [1.9.0] - 2023-12-01

### Changed

- Thread to push logs at regular interval

### Fixed

- Remove redundant slash in URL path

## [1.8.2] - 2023-11-28

### Changed

- Improve retry for generic actions

## [1.8.1] - 2023-11-20

### Fixed

- Fix the initializer arguments for AsyncConnector

## [1.8.0] - 2023-11-13

### Added

- Add graceful delay on startup where unhandled errors won't trigger a critical exit

## [1.7.0] - 2023-11-07

### Added

- Add property to connector with `User-Agent` header to third party services
- Forward exceptions to the API

## [1.6.2] - 2023-11-06

### Fixed

- Fix json_argument fonction when url arg is empty or None

## [1.6.1] - 2023-11-06

### Fixed

- Fixes batch url computation

## [1.6.0] - 2023-10-20

### Added

- Added support for Connectors
- In script to generate new modules lock requirements

### Fixed

- In script to generate new modules fix module import for modules with spaces

## [1.5.2] - 2023-10-04

### Fixed

- Store TLS related files in a writable storage

## [1.5.1] - 2023-10-04

### Changed

- Improve error message when it is not possible to access the data storage
- Remove `chunk_size` parameter from configuration
- Try to take Intake URL from an environment var first

### Fixed

- Create volume storage if it doesn't exist before writing cert files

## [1.5.0] - 2023-09-19

### Added

- Add new wrappers to work with aio libraries such as aiohttp, aiobotocore, etc.
- New AsyncConnector that contains async implementation of push events

## [1.4.1] - 2023-09-13

### Added

- Add retry when accessing the storage

## [1.4.0] - 2023-09-09

### Added

- On critical error wait until the pod is killed instead of keep running

### Changed

- Increase time to wait without events before restarting the pod
- Send logs by batch

## [1.3.9] - 2023-08-21

### Added

- Add support for base64 encoded env variables

## [1.3.8] - 2023-07-13

### Fixed

- Fix secrets handling for triggers/connectors

## [1.3.7] - 2023-07-12

### Changed

- Retry to up to 1 hour before discarding events

## [1.3.6] - 2023-07-11

### Added

- Script to bump SDK version in all modules

### Fixed

- Fixes retry when pushing events to Sekoia.io

## [1.3.5] - 2023-06-23

### Fixed:

- Handle potential errors while handling exceptions

## [1.3.4] - 2023-06-21

### Fixed:

- Change HTTP header to check if an image exists in the registry

## [1.3.3] - 2023-06-13

### Fixed:

- In `synchronize-lib` error display docker image name used previously
- In module template don't use a specific python package index

## [1.3.2] - 2023-06-09

### Changed

- In `synchronize-lib` script:
    - Specify the registry in the image name
    - Improve checking the existence of the image in the registry

## [1.3.1] - 2023-06-08

### Changed

- In `synchronize-lib` script add support for slug based docker names
- In `synchronize-lib` script allow to use environment variable for secrets

## [1.3.0] - 2023-06-06

### Added

- Add support for TLS client authentication in S3 storage
- Launch the metrics exporter when the trigger starts
- Do not exit on critical
- Add graceful period before logging a critical error
- Add command to synchronize the module library

### Fixed

- Fix secret handling for `BaseModel` module configurations

## [1.2.0] - 2023-05-10

### Added

- Handle internal errors without increasing the error count
- Add helpers to define threads in a connector

### Fixed

- Exit infinite loop when stop event is set
- Reset error counter when pushing events to intake
- Fix logging

## [1.1.2] - 2023-04-24

### Fixed

- Fix the last event date computation used for automatic restart of connectors
- Fix threading error on shutdown

## [1.1.1] - 2023-03-28

### Fixed

- Fix setting Module configuration with Model object

## [1.1.0] - 2023-03-27

### Added

- Triggers can retrieve module's configuration secrets by REST call to API
- Secrets can be set in Pydantic models used for generating a manifest (e.g. `api_key: str = Field(secret=True)`)
- add the ability to handle the trigger exit
- parallelize the forward of chunks of events
- Add module to create metrics in triggers
- Add support for config stored inside env variables
- Add liveness HTTP endpoint to check if the trigger is still working

### Changed

- Don't retry requests to Sekoia.io with a status code of 4xx and ignore 409 errors

### Fixed

- When updating a module's configuration, a verification is made on potential missing required properties
- Specify timeout to HTTP requests


### Fixed

- Small fixes in cli commands
- Better handling of error on data path access
- Ignore tests packages to find code in the `generate-files-from-code` command
- Don't remove other menu items when generating the documentation for a single module

## [1.0.0] - 2023-02-16

### Added

- Initial release of the SDK
