# Deploy a read-only release

Run as the user who owns the launcher and the existing Omnigent CLI login. Install Git, Python 3.12, and uv. From a clean GitHub checkout at the full passing `main` SHA, use the tracked deployment tool:

```sh
git fetch origin main
git switch --detach origin/main
git rev-parse HEAD
python3.12 scripts/deploy_readonly.py deploy "$(git rev-parse HEAD)"
python3.12 scripts/deploy_readonly.py status
```

The tool verifies the current GitHub `main` SHA and its successful push CI, fetches that exact SHA into a new release directory, and installs the CLI and its locked dependencies in a release-specific virtual environment. It keeps the upstream Omnigent tools and their virtual environment separate.

Set the private operator environment variable `OMNIGENT_CTL_SERVER` to an explicit HTTPS URL if the installed Skill should contain the local server reference. The repository Skill uses `https://example.invalid`. Provision the upstream CLI login separately. Keep instance URLs and authentication files out of Git.

The first switch preserves the existing launcher and Skill with their permissions in a private backup directory. Stable launcher and Skill links both resolve through the same `current` pointer. A single atomic pointer replacement activates the new pair. The previous pair stays available for rollback.

Run `omnigent-ctl --version` and `python3.12 scripts/verify_readonly.py` with the operator server variable set. The verifier uses the normal launcher and reports a restricted summary of the read-only checks. Its sample plan uses a compatible catalog pair only for inspection. This release provides host, catalog, session metadata and plan checks. Execution stays disabled and the release has no journal. Result verification based on persisted items requires permission to read history bodies and is outside this read-only release.

## Rollback

```sh
python3.12 scripts/deploy_readonly.py rollback
python3.12 scripts/deploy_readonly.py status
omnigent-ctl --version
```

Rollback switches the pointer to the preserved pair. Keep that pair and its underlying release directory while rollback is required.
