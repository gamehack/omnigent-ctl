# omnigent-ctl

A CLI and Skill for managing Omnigent 0.23.0 Hosts, Agents, and Sessions. The CLI uses Omnigent's configured harnesses and model defaults.

## Install

Use Python 3.12, Git, and uv in a clean checkout.

```sh
uv sync --locked --no-dev --no-editable --python 3.12
.venv/bin/omnigent-ctl --version
```

The dependency lock pins Omnigent and its SDK to 0.23.0 and HTTPX to 0.28.1. Set `--server` or `OMNIGENT_CTL_SERVER` to an explicit HTTPS URL. `--auth-loader cli` uses the account already authenticated by the official CLI. The default `env` loader uses `OMNIGENT_CTL_TOKEN`. Keep credentials out of command arguments, prompts, and command output.

For the shared Kilo Bridge entry point, use the [fixed-commit deployment and rollback procedure](docs/deployment.md) and [Skill template](examples/omnigent-control/SKILL.md).

## Find and validate a target

```sh
export OMNIGENT_CTL_SERVER=https://example.invalid
omnigent-ctl --auth-loader cli hosts
omnigent-ctl --auth-loader cli agents --limit 20
omnigent-ctl --auth-loader cli sessions --visibility mine --limit 10
omnigent-ctl --auth-loader cli session conv_example
omnigent-ctl --auth-loader cli plan \
  --host-id host_example --agent-id ag_example --workspace /workspace/example
```

Choose a registered online Host and Agent with a compatible harness. For an existing Session, pass `--session-id` to `plan` to verify its Host, Agent, harness, and runner liveness. `sessions` returns a bounded page with cursors. Session metadata omits runner identifiers and history.

## Dispatch through Kilo Bridge

Have ChatGPT use the installed `omnigent-control` Skill. Give the Host and Agent IDs, the intended workspace or existing Session ID, and one operation ID generated for the authorized turn. Keep that ID across bridge timeouts, restarts, and follow-up calls.

```sh
omnigent-ctl --auth-loader cli dispatch run --execute \
  --operation-id op_example --host-id host_example --agent-id ag_example \
  --workspace /workspace/example < prompt.txt
omnigent-ctl --auth-loader cli dispatch status --operation-id op_example --remote
omnigent-ctl --auth-loader cli --timeout 10 dispatch watch --operation-id op_example
omnigent-ctl --auth-loader cli result --operation-id op_example --allow-history
```

Use stdin or `--prompt-file` with a private UTF-8 file. Each `run` creates one Session on the specified registered Host, waits for a matching ready runner, and sends one message. To continue a Session, use `dispatch resume --execute --operation-id op_next --host-id host_example --agent-id ag_example --session-id conv_example` with the next prompt on stdin. After an uncertain invocation, use the same ID with `dispatch status` for recovery. Never allocate a new ID to replay an uncertain write.

`watch` reports SSE observation and fresh Session metadata. `result` checks the persisted input and matching typed Response. It returns a bounded final assistant message when terminal status is verified. Only request history for the intended turn. Native pending IDs and server deployments lacking exact Response lookup return `unverified`, keeping the Session reservation. When the legacy Response endpoint is unavailable, `history_observation` can still contain a bounded persisted assistant message. Its `relation` distinguishes matching Response IDs from session-only history. It is not a verified operation result and does not release the journal reservation. To inspect a Session directly without the deprecated Response endpoint, use `result --session-id conv_example --allow-history` (without an item ID). This returns the Session status and latest visible assistant output after the most recent visible user input, as a session observation, not exact completion. `cancel --operation-id op_example` reports exact cancellation as unsupported on Server 0.23.0.

See [SDK protocol and journal behavior](docs/dispatch.md) for binding and recovery details.
