# Directed dispatch (0.2 development)

The deployed 0.1 CLI remains GET-only. This branch adds an experimental library
core, not an enabled production dispatch command. The default CLI write guard
and existing authentication transport are intentionally unchanged.

## Protocol

The adapter follows the version-tagged upstream SDK:
[create_from_agent_id and post_event](https://github.com/omnigent-ai/omnigent/blob/v0.23.0/sdks/python-client/omnigent_client/_sessions.py).
The user-message event is sent only after checking a freshly retrieved session
against the requested host, agent, harness, model and runner liveness.

Stages: claimed -> creating -> created -> sending -> accepted.
A continuation starts at claimed -> created using an explicit session ID.
Blocked means no message was sent. Unknown create/send means the server-side
outcome is unknown and must be reconciled, not blindly retried. Accepted means
only that the input was queued, not that inference completed.

A host-targeted create can outlive the caller's timeout. The private SQLite
journal commits write intent before the network call and forbids replay of a
recorded operation ID, including after process restart. The orchestrator must
persist the operation ID and journal outside disposable compute and reuse that
ID during reconciliation; new IDs must not be used to bypass an unknown outcome.
This is local at-most-once invocation protection, not server-side idempotency
or an exactly-once execution guarantee.

## Integration gates

- Independent authorization and billing/model verification must be implemented
  against the actual deployment. A model string, host capability or caller flag
  is not billing evidence. The trusted authorization callback is mandatory and
  is checked again before sending.
- A separate authenticated SDK transport must allow only the required write
  endpoints, disable automatic write retries and verify the server/package
  versions; do not weaken the existing read-only CLI client.
- Confirm exact host/session/model fields and input acknowledgement identifiers
  against real 0.23.0 responses. No host, runner or model fallback is permitted.
- SSE is live-only; the experimental observer returns event count and a
  reconciled metadata snapshot without exposing event bodies or runner IDs.
  Stream closure, idle state or a queued input does not establish completion.
  Correlation of persisted assistant output with the submitted item and
  terminal response, bounded history pagination, and a production result
  retrieval command remain to be implemented.
- The pre-send check is not an atomic server-side binding lock. Verify that
  the service/runner cannot reroute or change the model between check and
  dispatch before enabling real writes.
- Cross-node shared journal coordination and atomic session turn reservations
  are not provided by the SQLite fixture. Use a durable, appropriately
  permissioned journal; ensure exclusive dispatch ownership for a session.
- Live smoke tests require an explicitly authorized target, model/cost,
  isolated workspace and prompt. Do not perform real inference in CI.

The current tests use only synthetic identifiers, mock transports and an
in-memory SQLite journal. No live credentials, actual sessions, infrastructure
addresses, or model requests are required.
