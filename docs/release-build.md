# Building a release wheel

The **Release wheel** GitHub Actions workflow runs on publication of a
GitHub release (including a published prerelease), a push of a
`uat-*` tag, or manual dispatch. Ordinary branch pushes and pull
requests do not trigger it. It runs on GitHub's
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

## Build for UAT without publishing a release

To test an unmerged feature branch, push a fresh `uat-*` tag pointing
to its intended commit after reviewing and signing the branch commits:

```powershell
$tag = "uat-$(git rev-parse --short HEAD)"
git tag -s $tag -m "TradePlans UAT wheel"
git push origin "refs/tags/$tag"
```

This triggers the workflow from the tagged commit even before the
workflow is merged into the default branch. Once the workflow is on
the default branch, Actions also supports manual dispatch against a
branch or UAT tag. Neither path publishes a release. Both verify the
exact checkout SHA, use the same locked wheel build, smoke tests and
attestations, and produce an artifact named
`tradeplans-uat-<run ID>-<run attempt>`. The manifest marks these builds
with `build_kind: uat`, `release_id: null` and `prerelease: true`,
regardless of package version. Never use them for production.
Use a new tag for each changed commit; do not move existing tags.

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

Published immutable prereleases from signed canonical main can optionally
be delivered to an isolated Windows UAT inbox by the separate
[UAT artifact delivery workflow](uat-delivery.md). It is disabled by default
and does not install the wheel or change any service or database.
