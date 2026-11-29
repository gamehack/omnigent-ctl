# Dispatch protocol

The controller uses the installed 0.23.0 SDK for Hosts, Agent catalog, directed Session creation, message events, persisted items, typed Responses, and SSE. Omnigent supplies the Agent's harness, model configuration, and native routing behavior. The controller sends no model override.

## Existing Hosts

In Server 0.23.0, the default JSON create with `host_id` and an absolute `workspace` targets an existing registration. The launch authorization checks access to the Host and Session and launches on that connection. This path accepts registered Hosts with or without a sandbox provider, subject to the server's workspace and sandbox-profile policies. Sending `host_type=managed` instead provisions a new sandbox. This CLI always uses the explicit existing-Host path.

Before a message, the controller checks the Session ID, Host ID, Agent ID, canonical harness, and reported liveness. The SDK event API has no atomic expected-binding precondition. The journal serializes controller-owned sends to a Session. Other Omnigent clients can independently change or steer Sessions.

## Transport and terminal evidence

The SDK's plain HTTP client uses an explicit transport with zero retries. A request hook allows only the exact armed POST and consumes its permit at most once. A response hook rejects write redirects before they can be replayed. The controller never retries a write on ambiguous errors.

An acknowledged `item_id` identifies a persisted input. A `pending_id` can be a native optimistic input with no independently verifiable mapping to a persisted item. The controller reports it as unverified. A Session stream provides progress events only.

Result reconciliation requires the exact user item, its matching Response ID, the matching typed Response's conversation ID, and terminal status. It emits only bounded visible assistant text from that response, excluding commentary, meta, reasoning, and tools. It withholds output matching credential patterns. Some 0.23.0 deployments expose persisted items and SSE but omit the legacy `GET /v1/responses/{id}` and response cancel routes. Exact terminal proof is unavailable on those deployments. The server assigns an input-side `turn_...` ID in [the server forwarder](https://github.com/omnigent-ai/omnigent/blob/v0.23.0/omnigent/server/routes/_sessions/orchestration.py#L8053-L8058) and passes the persisted item ID to the runner; the relay separately tracks the runner lifecycle response ID ([relay](https://github.com/omnigent-ai/omnigent/blob/v0.23.0/omnigent/server/routes/_sessions/orchestration.py#L10515-L10529)). Matching these IDs cannot be assumed. On an unavailable legacy endpoint the controller reports the exact input Response ID and, where present, a separate `history_observation` with its own item ID, Response ID, phase, and bounded visible text. `same_response_id` indicates a matching history ID; `session_history_only` indicates merely an observed output between the requested input and the next visible user input. Neither proves terminal status, and neither releases the reservation. A session-scoped `result --session-id ... --allow-history` uses the Session API only and reports the latest visible output after the latest user input plus the Session's lifecycle status. No text is selected by timestamp or similarity; history must fit the page budget. A Session-wide interrupt is distinct from canceling an exact operation.

## Journal and recovery

The journal is a per-user SQLite file under `$XDG_STATE_HOME/omnigent-ctl` or the default user state directory. It uses WAL, full synchronous commits, an owner-only 0700 directory, and 0600 files. The journal keeps operation IDs and routing metadata. It stores no prompt, history text, or credentials. Keep one journal per controller user across release changes and Bridge sessions.

Operation IDs are single-use. A repeated ID is recovered with `dispatch status`. A crash at a write boundary is reported as `unknown_create` or `unknown_send`. A reserved Session is released only when `result --operation-id … --allow-history` verifies the exact terminal response. The result check and reservation release are associated with the original server, Session, and item. Use a new operation ID for each new authorized turn.

```sh
omnigent-ctl journal init
omnigent-ctl journal backup --name controller-backup.sqlite3
omnigent-ctl journal restore --name controller-backup.sqlite3 --execute
```

Backups use SQLite's consistent backup API and an integrity check. A backup name is single-use, and restore requires an absent live database and sidecars and an exclusive file lock. Keep a protected copy of backups on durable storage. Before resuming writes after a recovery, account for operations newer than the restored snapshot.
