# Building a release wheel

The **Release wheel** GitHub Actions workflow runs on publication of a
GitHub release (including a published prerelease). Branch pushes, pull
requests, and tag creation alone do not trigger it. It runs on GitHub's
Ubuntu-hosted runner, never on the trading host or a self-hosted runner.

## Before publishing

Update the package version in `pyproject.toml`, regenerate the
`uv.lock` with `uv lock`, and merge the reviewed changes into the
appropriate release branch. Use a tag matching the exact package version,
prefixed with `v` (for example, `v0.5.0` or `v0.5.0.dev1`). Use a
canonical Python package version, such as `v0.5.0a1` for an alpha release.
Mark non-stable versions as prereleases. Stable release commits must be
ancestors of canonical `main`; prerelease builds may be made for UAT but
are not production deployment authorization.

Publish the release from the intended commit. The workflow checks out the
release event SHA (not the tip of main), checks that the tag resolves to
that commit, verifies the tag matches the package version and checks the
dependency lock. It builds a platform-independent wheel, exports
hash-pinned runtime dependencies with the MCP extra, smoke-tests the
installed wheel without brokerage credentials, and generates GitHub
build-provenance attestations.

## Retrieve the bundle

The wheel and its metadata are retained as a GitHub Actions artifact on the
successful **Release wheel** run for that release. The artifact is named
`tradeplans-release-<release ID>-<run attempt>`. It contains:

- `tradeplans-<version>-py3-none-any.whl`
- `uv.lock` copied from the tagged source
- `requirements.lock.txt`, the hash-pinned, cross-platform runtime
  dependency export (including MCP)
- `manifest.json` (repository, release ID, tag, commit SHA, package
  version, prerelease status, workflow run ID/attempt and file digests)
- `SHA256SUMS` for the wheel and both dependency locks

On the run page, download the artifact or use
`gh run download RUN_ID --name ARTIFACT_NAME`. Check `SHA256SUMS` after
extraction and verify the wheel and manifest using GitHub's build
provenance against the canonical repository and release workflow.
The workflow does not attach anything to the published release:
immutable GitHub releases cannot accept new assets after publication.
Actions artifacts are subject to repository retention settings and may
expire; they are distinct from permanent release assets.

A deployment consumer must independently validate the canonical
repository, release ID, immutable published release status, exact tag and
SHA, main ancestry, successful release workflow/run identity and
attestations, and reject prereleases for production. A manifest alone
is not authorization. The eventual permanent-release-asset alternative
would require building and attaching assets **before** publishing a draft
release. Neither deployment nor database migration is performed by this
workflow.
