# Releasing Rein

Pushing a version tag releases Rein: to PyPI as `rein-orchestrator`, to the MCP
Registry as `io.github.dklymentiev/rein-orchestrator`, and as a GitHub release.

## Before the release

1. `main` is green in CI.
2. Decide which open pull requests make the cut.
3. Run the checks locally, the same way CI does:
   ```bash
   make lint && make test
   ```
4. Check what will actually ship, not the working directory:
   ```bash
   git archive HEAD | tar -t
   ```
   The exported tree must not contain credentials, private host names,
   personal data or references to private trackers.

## Bump the version

1. Update `rein/__init__.py` (the package version is read from it) and both
   versions in `server.json`.
2. Update `CHANGELOG.md`: move the Unreleased items under the new version
   heading with today's date.

`tests/test_package.py` fails if these disagree. Merge the change to `main`
through a pull request.

## Tag

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

The tag starts `.github/workflows/release.yml`. It runs the tests, installs the
built wheel in a clean environment, then publishes in this order: PyPI, the MCP
Registry, the GitHub release with that version's `CHANGELOG.md` section.

## After the release

```bash
uvx rein-orchestrator@X.Y.Z --version
```

A version on PyPI cannot be replaced. If something is wrong, release the next one.

## Hotfix process

For an urgent fix against a released version:

1. Branch from the release tag: `git checkout -b hotfix/X.Y.Z+1 vX.Y.Z`
2. Apply the fix and bump the patch version.
3. Merge to `main`, tag, and release as above.
