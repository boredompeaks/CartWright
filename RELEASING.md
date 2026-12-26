# Releasing & versioning

Cartwright uses [Semantic Versioning](https://semver.org/) and tags releases
`vMAJOR.MINOR.PATCH` (annotated tags, on the promoted commit).

Distribution is two layers: the **container image** is the product, and
**`cartwright-cli`** (`cli/`, not yet on PyPI) is the thin launcher that pulls and runs it. There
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

Releases are `MAJOR.MINOR.PATCH`. Until `v1.0.0` ships the 0.x rules apply:

- **PATCH (`0.y.Z`)** - bug fixes, security fixes, docs, internal changes that do
  not change the public API or the meaning of the data model.
- **MINOR (`0.Y.z`)** - a feature train, and (before 1.0) breaking changes.
  SemVer allows that; the changelog must call each break out under **Changed**
  or **Removed**.
- **MAJOR (`X.0.0`)** - reserved. `1.0.0` means the `/api/v1` contract and the
  order/payment model are stable and the first commercial release ships on it.

From `v1.0.0` on, a level means:

| Level | Meaning |
|---|---|
| **major** | breaking `/api/v1` contract; order/payment data-model or money-semantics change; removed env/config/CLI surface; auth-posture break |
| **minor** | backward-compatible feature (additive endpoint, field or capability) |
| **patch** | fix, security fix, performance, or behavior-preserving refactor that ships a fix |
| **none** | non-substantial: docs-only, test-only, CI/tooling or chore with no shipped-behavior change - merged, but no version bump, tag or release page |

Pre-releases: `vX.Y.Z-rc.N` or `-beta.N`. Build metadata is informational and
never used for ordering; the git SHA goes in the image tag and label.

## Release levels: every PR states one

Every pull request body carries exactly one footer line:

    Release-Level: none | patch | minor | major

The author **proposes** the level, the auditor **verifies** it against the
diff, and the merger **ratifies** it by merging. `.github/workflows/release-level.yml`
runs `scripts/pr_release_level.py` on every PR and fails when:

- the line is missing, empty, not one of the four values, or two lines
  disagree (a commented-out template example does not count);
- the level is below the **path floor**: a change under `backend/`
  (excluding tests and docs), `cli/`, `frontend/src/` or `scripts/release*`
  may not be `none`; docs-, test- and CI-only changes have a floor of `none`;
- `major` is declared without the owner-applied `semver:major-approved`
  label.

Automation enforces presence and the floor only - it never guesses a level.
A level above the floor is allowed (a docs PR may still be judged a patch),
and the auditor can always ask for a higher one. The floor is what catches
`none` used to smuggle shipped changes; the level itself remains a human
decision.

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
2. Decide the bump from the merged PRs' `Release-Level:` footers and the
   changelog entries since the last tag.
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
