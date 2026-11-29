---
name: omnigent-control
description: Read Omnigent 0.23.0 host, agent and session status using omnigent-ctl.
---

# Omnigent control

Install `omnigent-ctl` using the repository README. Use the operator's explicit HTTPS server or `OMNIGENT_CTL_SERVER`. Use the operator's configured authentication.

```sh
omnigent-ctl --server https://example.invalid --auth-loader cli hosts
omnigent-ctl --server https://example.invalid --auth-loader cli agents --limit 5
omnigent-ctl --server https://example.invalid --auth-loader cli sessions --limit 5
omnigent-ctl --server https://example.invalid --auth-loader cli session conv_example1
```

Use `plan` to inspect an explicitly supplied Host, Agent and absolute workspace path. An optional existing session ID checks the observed binding and runner liveness. Report unknown liveness and cost as unknown.

Keep real IDs, URLs and command output in the operator's environment. Use only synthetic values when documenting examples. The available commands are read-only. Experimental `run` and `dispatch` are disabled.
