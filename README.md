# omnigent-ctl

A Python CLI for reading Omnigent host status, the registered agent catalog, and session metadata. It also inspects candidate targets with a read-only `plan` command.

## Install

Use Python 3.12 or later and an isolated environment.

```sh
git clone https://github.com/gamehack/omnigent-ctl.git
cd omnigent-ctl
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/omnigent-ctl --version
```

The package pins [omnigent](https://pypi.org/project/omnigent/0.23.0/) and [omnigent-client](https://pypi.org/project/omnigent-client/0.23.0/) to 0.23.0. The CLI checks both installed distributions and the selected server's version before reading resources.

Set `--server` or the non-secret `OMNIGENT_CTL_SERVER` variable to an explicit HTTPS URL. A flag takes precedence over the variable. The default auth loader uses a bearer token already supplied in `OMNIGENT_CTL_TOKEN` for that server. With `--auth-loader cli`, the CLI uses the existing account login for the selected server. Provision authentication separately and keep bearer tokens out of shell arguments and source files.

The CLI auth option uses the internal `omnigent.cli_auth.load_token` helper. Session reads use the pinned SDK's HTTP transport and path builder to retain pagination and runner liveness fields. Review both integrations before upgrading Omnigent.

## Read-only commands

All examples use a reserved domain and fictional IDs.

```sh
export OMNIGENT_CTL_SERVER=https://example.invalid
.venv/bin/omnigent-ctl --auth-loader cli hosts
.venv/bin/omnigent-ctl --auth-loader cli agents --limit 5
.venv/bin/omnigent-ctl --auth-loader cli sessions --limit 5
.venv/bin/omnigent-ctl --auth-loader cli sessions --limit 5 --after conv_example1
.venv/bin/omnigent-ctl --auth-loader cli session conv_example1
.venv/bin/omnigent-ctl --auth-loader cli plan \
  --host-id host_example1 --agent-id ag_example1 --workspace /workspace/example
```

- `hosts` reports host connection and harness configuration. `configured` is a configuration flag.
- `agents --limit` caps the output after the SDK reads and deduplicates the catalog. The SDK controls its catalog requests.
- `sessions` requests a single page. Both list limits default to 20 and accept 1–1000. Keep the filters and sort order fixed when paging. Use `last_id` with `--after` or `first_id` with `--before`. The server supplies the boundaries and `has_more`. On a stale cursor, the command exits with an error.
- `session` reports a restricted set of metadata. Runner information is exposed as `runner_ready` (`true`, `false`, or `null` for unknown). Session list entries usually have unknown runner liveness. Output omits raw runner IDs, host and agent display names, titles, labels, and conversation content. Resource IDs and cursors are for local use.
- `plan` checks the requested Host, registered Agent, configured harness, and absolute workspace path syntax. Optional `--session-id` checks an existing session's exact Host, Agent and harness binding and its reported runner liveness. The path is syntax-checked locally. Cost and the event protocol remain unverified, including when a model is named with `--model`.

Output is JSON. Failed requests return a nonzero exit code and a fixed stderr message. The default request deadline is 15 seconds and can be set with `--timeout`.

## Verification status

Historical live read-only verification covered the upstream CLI's agent listing and host status checks and the server's version/health endpoints. This archive's commands, authentication branches, paging and output filtering were checked locally with fake SDK/server responses. Live authentication and the archived session reads remain to be verified for each deployment.

`run` and `dispatch` are experimental and disabled. Both exit before authentication or any server request, including when `--execute` is supplied. End-to-end cost confirmation, target binding, and the event protocol have not been verified for remote writes.

## Local tests

```sh
PYTHONPATH=src python3.12 -m unittest discover -s tests -v
python3.12 -m compileall -q src tests
PYTHONPATH=src python3.12 -m omnigent_ctl --help
```

These checks run without an Omnigent installation or account. The [Skill template](examples/omnigent-control/SKILL.md) can be copied into a compatible agent's skill directory.

## Deployment

Use the [fixed-commit deployment and rollback procedure](docs/deployment.md) to install from a passing GitHub `main` commit with a locked virtual environment.

## Dispatch development

See the [offline SDK protocol, journal, and production gates](docs/dispatch.md) for development version 0.2.0.
