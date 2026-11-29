# Deploy omnigent-ctl

Run Git, Python 3.12, and uv as the user that runs Kilo Bridge and owns the Omnigent CLI login. Use a clean GitHub checkout of the passing `main` commit.

```sh
git fetch origin main
git switch --detach origin/main
git rev-parse HEAD
python3.12 scripts/deploy.py deploy "$(git rev-parse HEAD)"
python3.12 scripts/deploy.py status
```

The script verifies the fixed GitHub commit and successful push CI, checks out that exact SHA into a new release directory, installs the locked independent venv, and verifies the separate persistent WAL journal. Stable CLI and Skill links share a single release pointer. A previous release or byte-identical legacy backup stays available for rollback. The official Omnigent CLI and SDK run in their original environment.

Set `OMNIGENT_CTL_SERVER` to the user's private HTTPS instance for Skill rendering and verification. The published template uses `https://example.invalid`. Keep the instance's configuration and credentials out of Git. The existing Kilo service user can discover the Skill in its user Skill directory and invoke the user launcher.

```sh
omnigent-ctl --version
python3.12 scripts/verify_readonly.py
omnigent-ctl journal backup --name deployment.sqlite3
```

For a live smoke test, select a registered compatible Host and Agent and a confirmed isolated workspace. Run the [dispatch sequence](../README.md#dispatch-through-kilo-bridge) once, using a new operation ID and the agreed smoke prompt. Verify the result on the same operation. If exact terminal status is unavailable, retain the receipt and reservation and report the observed state.

## Rollback

```sh
python3.12 scripts/deploy.py rollback
python3.12 scripts/deploy.py status
omnigent-ctl --version
```

Rollback switches both entry points to the previous release. The journal remains in persistent user state. Preserve it and the previous release while rollback is available.
