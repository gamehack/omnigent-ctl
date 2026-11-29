---
name: omnigent-control
description: Inspect Omnigent Hosts, Agents and Sessions, and dispatch or recover authorized turns using omnigent-ctl.
---

# Omnigent control

Use the installed user launcher `$HOME/.local/bin/omnigent-ctl` from Kilo Bridge. Use `--server https://example.invalid --auth-loader cli` before each command or set `OMNIGENT_CTL_SERVER` to the same operator instance. Keep credentials and raw runner identifiers out of arguments and reports.

1. Use `hosts` and `agents` to find compatible targets. Use `plan --host-id <host> --agent-id <agent>` to validate the pair. For an existing Session add `--session-id <session>`.
2. Save one operation ID per authorized turn before dispatch. To create a Session, use `dispatch run --execute --operation-id <op> --host-id <host> --agent-id <agent> --workspace <absolute-path>`. To continue, use `dispatch resume --execute --operation-id <new-op> --host-id <host> --agent-id <agent> --session-id <session>`. Supply the prompt on stdin or through a private file with `--prompt-file`.
3. Inspect the receipt using `dispatch status --operation-id <op> --remote`. Use `dispatch watch --operation-id <op>` for progress. Reuse the saved operation ID for recovery after a timeout. A receipt such as `unknown_create`, `unknown_send`, or `unverified` needs reconciliation.
4. Use `result --operation-id <op> --allow-history` for the authorized operation. Use top-level `text` as the verified operation result only when `completion_verified` is true. If the old endpoint is unavailable, report `history_observation` separately with its own IDs and explicit relation; do not present a session-only observation as a verified task result. For session-level output without exact operation correlation, use `result --session-id <session> --allow-history`. Idle, SSE closure, and queue acceptance are session/progress states, not exact operation proof. Keep unrelated Session history private.

Use `sessions` and `session <session>` for metadata. Use `cancel --operation-id <op>` to report exact cancellation capability. Follow the repository's journal backup and recovery instructions for controller maintenance.
