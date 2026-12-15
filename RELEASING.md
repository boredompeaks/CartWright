# Releasing & versioning

Cartwright uses [Semantic Versioning](https://semver.org/) and tags releases
`vMAJOR.MINOR.PATCH` (annotated tags, on the promoted commit).

Distribution is two layers: the **container image** is the product, and
**`cartwright-cli`** (PyPI) is the thin launcher that pulls and runs it. There
is no SDK yet; see `INTEGRATION.md`.

## Version sources of truth

| Where | What |
|---|---|
| `VERSION` (repo root) | canonical release version, one line — the single source of truth |
| `backend/VERSION` | Docker-context copy (the repo root is outside the image build context) |
| `backend/pyproject.toml` `[project].version` | backend package metadata |
| `cli/pyproject.toml` `[project].version` | CLI package metadata |
| `cli/cartwright/__init__.py` `__version__` | CLI runtime version |
| `frontend/package.json` `version` | storefront version — the same unified version, though it deploys separately |
| `frontend/package-lock.json` root `version` + `packages[""].version` | lockfile copies of the storefront version — synced by the script, never hand-edited |
| `backend/docs/openapi.yaml` `info.version` | generated from `VERSION` by `spectacular`, never hand-set |
| `CHANGELOG.md` | the human-readable release record |
| `backend/docs/changes.md` | the per-task engineering ledger (not a release log) |

Every copy carries the one version in root `VERSION`. Never edit a mirror by
hand — sync them with the script below. A CI guard
(`backend/tests/test_version_sync.py`) fails any change where a copy drifts
from `VERSION`, and `scripts/bump_version.py check` does the same locally.

## Syncing the version

```bash
python scripts/bump_version.py check                    # list any drifted copy, exit 1
python scripts/bump_version.py apply                    # sync every copy to VERSION, regenerate openapi.yaml
python scripts/bump_version.py apply --version 1.2.3    # set VERSION and every copy in one move
```

`apply` rewrites the mirrors first and regenerates `backend/docs/openapi.yaml`
last (its version is read from `VERSION`). `--skip-openapi` is for a tree with
no Django environment to regenerate in; `check` then still reports the stale
generated copy until it is regenerated.

## SemVer policy

Pre-1.0, so the 0.x rules apply:

- **PATCH (`0.y.Z`)** - bug fixes, security fixes, docs, internal changes that do
  not change the public API or the meaning of the data model.
- **MINOR (`0.Y.z`)** - a feature train, and (before 1.0) breaking changes.
  SemVer allows that; the changelog must call each break out under **Changed**
  or **Removed**.
- **MAJOR (`X.0.0`)** - reserved. `1.0.0` means the `/api/v1` contract and the
  order/payment model are stable and the first commercial release ships on it.

Pre-releases: `vX.Y.Z-rc.N` or `-beta.N`. Build metadata is informational and
never used for ordering; the git SHA goes in the image tag and label.

## Image tags and `:latest`

Every release image gets:

- `vX.Y.Z` - immutable, the tag to deploy
- `vX.Y` - moving tag within a minor line
- `sha-<full>` - traceability to the exact commit (40-hex SHA)
- `latest` - moving alias, **only** for the newest stable, non-prerelease tag

Rules:

- Pre-releases, lane builds and hotfix candidates never publish `latest`.
- Production deploys pin `vX.Y.Z` (or a digest), never `latest`.
- `latest` exists for local/dev convenience and for people who explicitly want
  the newest stable.

Compose reads `CARTWRIGHT_IMAGE`:

```bash
# dev (default): the locally built image
docker compose up -d --build

# release: pin the published image
CARTWRIGHT_IMAGE=ghcr.io/<owner>/<repo>-backend:v0.1.0 docker compose up -d
```

## Release checklist

1. Green `backend-tests` and `secret-scan` on the exact commit.
2. Decide the bump from the changelog entries since the last tag.
3. Set the version everywhere with `python scripts/bump_version.py apply --version X.Y.Z`
   (root `VERSION`, every mirror, and the regenerated `backend/docs/openapi.yaml`).
4. Move `[Unreleased]` entries in `CHANGELOG.md` under the new version + date.
5. Commit `chore(release): vX.Y.Z`, promote through the branch model, merge only
   on an all-green gate.
6. Tag the merged commit with an annotated tag whose message is the release
   notes: `git tag -a vX.Y.Z -m "Cartwright vX.Y.Z"`, then `git push origin vX.Y.Z`.
7. `.github/workflows/release.yml` builds and pushes the image tags and creates
   the GitHub Release from the tag message (prerelease automatically when the
   tag contains `-`).
8. Deploy with `CARTWRIGHT_IMAGE` pinned to the new tag.
9. Verify `/health/` and the staff `api/v1/admin/health/`.
10. Never call a BSL release "open source".

## Current recommendation

No release tag has been pushed yet. The current HEAD is a coherent baseline:

- **`v0.1.0`** - the baseline version in `VERSION`.
- **`0.1.x`** - fixes only.
- **`0.2.0`** - next minor, reserved for the breaking rename train
  (`razorpay_*` fields/env to provider-neutral names, repository and
  infrastructure rename, remaining payment-provider genericization).
- **`1.0.0`** - when the v1 contract is frozen and a commercial release is ready.

## Branch mapping

- `lane/a`, `lane/b` - work in progress, never tagged.
- `spec-comp`/`integration` - integration (dual names until the branch
  cutover); release candidates may be tagged here.
- `feat/add-frontend`/`main` - promotion target (dual names until the
  cutover); final tags land here (the `release.yml` ancestor gate accepts
  all four names).
- `master` - frozen legacy, never released from.
