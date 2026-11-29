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

## Second development increment

`omnigent-ctl --server https://example.invalid --auth-loader cli result --session-id conv_example --item-id item_example --limit 100 --max-pages 20`

The result command explicitly reads bounded session history and response
metadata via SDK 0.23.0. It requires permission to read conversation history
(the server returns item bodies, but the CLI never emits them). It matches an
exact persisted user message ID, obtains its response ID from that item, and
checks the response ID and conversation ID before accepting terminal status.
It does not return text, tool payloads or credentials. Native pending input IDs
which do not equal persisted item IDs remain unverified until a reliable
mapping is established; no time or text matching is attempted. A verified
terminal status is not necessarily successful: inspect status separately.

The isolated `write_transport` module uses a static bearer and the pinned SDK,
rejects a non-origin-only server URL, and consumes one exact POST permit
(destination and JSON body) before transmission. It rejects other write
methods, cross-origin requests and write redirects. This is not a public
CLI command or a substitute for cost/authorization and server-side binding
verification. The existing CLI GET-only hook remains unchanged. Deployment
must use one transport per operation, and verify actual SDK wire behavior
and effective routing, including native harness behavior.

No production write command is enabled. Live response availability, native
pending-item mapping, correlated SSE terminal evidence, full result text
delivery under explicit authorization, cross-node coordination, and atomic
turn reservations still require verification or implementation.

## Single-controller deployment and session serialization

The production topology is one logical control node with distributed execution
hosts. Do not deploy independent dispatcher journals to each executor. All
controller processes for one server must share the same durable SQLite journal
(on a local filesystem with SQLite locking support). Keep the journal outside
release directories and include it in the controller migration/backup plan.
The session reservation table prevents different operation IDs from sending
overlapping turns to the same session through that journal. It persists across
restart and is not an expiring lease. Release requires a trusted reconciler
with matching accepted input ID, session ID and verified terminal response.
Blocked or ambiguous writes retain reservations for evidence-based recovery.
This is cooperative controller-side serialization, not an Omnigent server-side
lock: external clients may still steer a session. The production CLI write gate
remains disabled until real routing, cost and ownership checks are verified.
