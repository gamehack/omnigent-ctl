# Directed dispatch development

The production release provides read-only commands. Development version 0.2.0 contains a journal, a reconciliation API and a write protocol fixture. The CLI blocks `run` and `dispatch` before authentication. The SDK write adapter accepts only an in-process `httpx.MockTransport` and uses synthetic authentication. Keep this branch outside production while the gates below are unresolved.

## Offline SDK evidence

```sh
uv sync --locked --no-dev --no-editable --python 3.12
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

Tests use installed `omnigent-client` and `omnigent` 0.23.0 with HTTPX 0.28.1. They exercise the SDK's request hook and real request serialization, upstream Pydantic wire models, and SDK deserialization. The SDK returns `Session` and `Response` dataclasses. `list_items` returns `PaginatedList` with flattened dictionaries in its `data` field. The session stream parses `event:` and `data:` frames into upstream Pydantic event models. Stream end, idle status and an accepted input are observational signals.

The plain SDK follows same-origin redirects by default. The fixture gate rejects POST redirects before HTTPX can replay them or convert them to GET and consumes its exact destination/body permit once. The CLI authentication factory's routing transport can replay on `wrong_replica`. The fixture does not use that factory. Tests cover the redirect and replica cases and an indeterminate HTTP timeout. A host-targeted SDK create extends its HTTP read timeout to at least 3660 seconds. A client deadline can expire while server-side work continues.

## Server binding and cost gates

In the installed 0.23.0 server source, the ordinary JSON create persists the requested external `host_id`. `_bind_and_launch_on_caller_host` authorizes the caller's Host and Session and atomically sets an empty runner binding before sending the launch frame on the selected connection. A successful create can retain the binding after a launch refusal. The first message can wait for the Host or launch another runner on its persisted Host. The managed relaunch path requires a sandbox provider. The audited external path does not choose a different Host automatically.

The create-time atomic runner assignment is limited to that assignment. Other writers can change the session's runner and model. The message request has no compare-and-send precondition requiring the exact Host, runner and model observed by the client. The server's model-override reset path also documents native terminal fallback after a rejected model. A catalog result, launch acceptance, persisted model field, and pre-send snapshot leave effective model and routing unverified. The create SDK method does not accept a model override. Use an independently enforced server-side binding and model policy before enabling writes.

Cost authorization requires evidence for the exact effective model and single-run budget, such as verifiable official pricing and account allowance plus enforcement, or the user's explicit model and per-run budget with a verifiable cost check. Host configuration, login, and a caller's model string are descriptive data. The fixture policy is scoped to synthetic tests. There is no production authorization implementation.

## Journal and unknown outcomes

Use one logical controller with one journal shared by its processes. Put the SQLite journal under durable per-user state, outside releases, checkouts and temporary directories. Restrict its parent to 0700 and the database and sidecar files to 0600. Verify local filesystem locking, available storage, access by the intended controller, and a tested recoverable backup before writing. Use a consistent SQLite backup such as the backup API and preserve the live controller's exclusive ownership during migrations. This repository does not provision a production journal or service.

The journal commits write intent before the SDK call. `unknown_create` and `unknown_send` block blind replay, including after restart. Do not allocate a new operation ID to repeat an unknown write. A reservation serializes turns to one session across processes sharing that database. It does not expire. Release uses a fresh reconciliation of the exact accepted item and checks the matching reservation and accepted receipt in the same SQL statement. External writers and other journals are outside that lock.

## Result and native inputs

```sh
omnigent-ctl --server https://example.invalid --auth-loader cli result \
  --session-id conv_example --item-id item_example --allow-history
```

The development command requires explicit access to history. The upstream history and response endpoints can return message bodies. The CLI emits only status and reconciliation metadata with hashed identifiers. It checks the exact persisted user item, its response ID, the response's matching ID and conversation ID, and the terminal status. `completed`, `failed`, `cancelled`, and `incomplete` are terminal outcomes. A terminal result and a successful test marker are separate checks.

The native terminal event route can return `queued: true` and a `pending_id` without a persisted `item_id`. Such a receipt remains unknown for dispatch and unverified for results. It retains its reservation. The fixture confirms this behavior without time or text matching. Production must prove exact persisted correlation with the chosen harness before a live test.
