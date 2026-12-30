# Contributing

This describes the flow this repository actually runs, not generic advice.
Read `backend/docs/conventions.md` **before** any change - it is the single
source of truth for the code rules (money, imports, monkey patching, naming,
comments). Release promotion lives in `RELEASING.md`; this file is how to
work and submit.

## Setup

From `backend/` (Python 3.12+ per `pyproject.toml`; CI runs 3.14):

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt   # pointer to the hash-pinned requirements.lock
cp .env.example .env              # then fill in values
```

`DJANGO_SECRET_KEY` needs a unique value (`openssl rand -hex 32`). Only the test
runner, and a `DJANGO_DEBUG=true` boot that sets `DJANGO_ENV=local` or `ci` with
loopback `DJANGO_ALLOWED_HOSTS`, start without one.

PostgreSQL is the engine CI certifies. With `DATABASE_URL` unset the settings
fall back to SQLite only in development (`DJANGO_DEBUG=true`; `.env.example`
ships `false`, which refuses the boot instead); an explicit `sqlite://` URL is
honoured in any environment. Never for evidence about locking, constraints or
concurrency.

## Test commands

Backend, from `backend/`:

```bash
python manage.py check
python manage.py makemigrations --check --dry-run   # zero migration drift
python -m coverage run manage.py test
python -m coverage report                          # gate: fail_under = 90 (.coveragerc)
```

For the PostgreSQL run, start a server and export `DATABASE_URL` (plus
`REDIS_URL` to execute the live-Redis throttle pins) before the two coverage
commands. `manage.py test` also accepts a label, e.g.
`python manage.py test orders.tests_returns`.

Frontend, from `frontend/`:

```bash
npm ci
npm run test       # vitest unit tests
npm run test:e2e   # playwright e2e (CI runs it only when E2E_ENABLED is set);
                   # cod.spec.ts needs the backend run with COD_ENABLED=true
npm run build      # next build
```

## Documentation gates

From the repo root, both take the base SHA your change is measured against
(CI runs them on every backend change):

```bash
python scripts/doc_claims.py --base <base-sha>
python scripts/changelog_figures.py check --base <base-sha>
```

`doc_claims` is stdlib-only. The nightly `doc-claims-nightly` workflow repeats
it over the whole corpus and also trends comment/doc volume. The ledgers live in
`backend/docs/`: `changes.md` (append-only, one row per task) and
`conventions.md`.

## Branches and pull requests

- `main` is the GitHub default branch and where ordinary changes land: cut
  from `origin/main` and open the pull request against it.
- `feat/add-frontend` is the other promotion target, `spec-comp`/`integration`
  are the dual-named integration pair, and `lane/a`/`lane/b` are the factory's
  permanent builder lanes. `RELEASING.md` owns how a release moves between
  them; an ordinary change does not touch them. The promotion PR is opened and
  merged only by the release-engineer, and only on an all-green gate.
- `master` is frozen legacy: never target it, merge into it, or deploy from it.
- One task per branch: a factory task commits on a lane branch
  (`lane/a`/`lane/b`), and the pull request that ships it is opened from a
  per-PR `agent/<slug>` branch; ordinary changes use a `fix/`, `feat/` or
  `docs/` prefix. One task per commit; fix cycles add commits rather than
  rewriting the branch.

## What CI checks

| Workflow | What it runs |
|---|---|
| `backend-tests` | Django check, migration drift, OpenAPI drift, the PostgreSQL suite behind coverage 90 and the certified failure set, doc-claims, changelog figures, `scripts/tests`, ruff check + format, pre-commit, mypy (scope from `backend/pyproject.toml`), pip-audit (high/critical) |
| `release-level` | the PR body's `Release-Level:` footer: present, one of `none`/`patch`/`minor`/`major`, at or above the path floor; `major` needs the owner's `semver:major-approved` label |
| `secret-scan` | gitleaks on the commits of each push and pull request, and weekly on the full history ("Secret scanning" below) |
| `ghcr-publish` | backend image build on backend-relevant pushes and PRs to the long-lived branches; publishes only from pushes |
| `frontend-tests` | vitest and the production build; playwright only when `E2E_ENABLED` is set |

`deploy` is separate: it requires a green `backend-tests` push run on a release
branch (`spec-comp`, `feat/add-frontend`, `main` by default), a green
`secret-scan` on the same commit, and `DEPLOY_ENABLED` set. `release` builds
and publishes the image from a `v*.*.*` tag. The scheduled workflows
(`doc-claims-nightly`, `sqlite-nightly`, `mutation-weekly`) are never PR gates.

## Secret scanning

| When | What runs | Blocks |
|---|---|---|
| `git commit` | gitleaks on staged changes (`pip install pre-commit && pre-commit install`, from the repo root) | the commit |
| `git push` | GitHub push protection (provider token formats it knows) | the push |
| push and pull request | the `gitleaks` check, on every commit in the range | the merge |
| weekly | gitleaks on the full history of every branch | nothing; the run fails |
| pull request | GitGuardian, an independent second opinion | nothing |

`.gitleaks.toml` is the one policy for the hook and the check. GitHub does not
know this project's own formats (`cwk_`, `cw_live_`, `cw_test_` keys, or a
password inside a database URL), so gitleaks is the gate for them.

**A blocked push.** GitHub names the secret type, commit and file and gives a
link. Remove the value from every commit that holds it (`git commit --amend`,
or an interactive rebase for an older one) and push again. The link's bypass is
for a documented dummy or a false positive, never a real credential.

**A finding.** Assume the value is leaked if it was ever pushed: **rotate it
first**, then remove it. A later commit does not remove it from history.

**A false positive.** Add the exact value, as an escaped `^literal$` under an
`[[allowlists]]` entry that says why, then run
`python scripts/secret_scan_policy.py` to mirror it into `.gitguardian.yaml`
(used by the `ggshield` CLI). A value that could be a real weak password goes
under the reporting rule instead, limited to its file (`condition = "AND"` with
`paths`). Inline `gitleaks:allow` comments are ignored. A maintainer closes a
GitGuardian pull-request finding on its dashboard or with the check's Skip
buttons. In tests, build credential-shaped values at run time.

**Reviewers:** a pull request can allowlist its own secret, so read every
change to `.gitleaks.toml`, `.gitleaksignore` and `.gitguardian.yaml`.

## Type checking (mypy)

The mypy scope is `[tool.mypy]` `files=` in `backend/pyproject.toml`; CI runs
bare `mypy` from `backend/`, so run the same locally. A path argument on the
command line is not how you widen it - edit `files=` so the gate and your run
cannot diverge.

The scope grows through a ratchet: a module enters the `disallow_untyped_defs`
override list only when it is **fully annotated** and **base-clean** (zero
errors under the current scope and flags). Adding it then cannot introduce a
new error - it only locks in annotations the module already has - and entries
are removed only by an explicit ratchet-release diff. Never pre-populate the
list; annotate the module first.

## Changelog

Append exactly one row per task to the entries table in
`backend/docs/changes.md` - append-only below the cutover notice, never
rewrite rows above yours. Figures are printed, not typed:
`python scripts/changelog_figures.py floor --task <id>` runs the suite with
coverage and saves the artifact the changelog gate requires (`--pg-url` adds
the PostgreSQL leg; without it the floor is labelled `SINGLE-ENGINE`);
`mutation --task <id>` prints a mutation's verdict.

## Release level

Every PR body states one `Release-Level:` line (`none`, `patch`, `minor` or
`major`) - the PR template has the field. The author proposes, the auditor
verifies, the merger ratifies. `scripts/pr_release_level.py` (run by the
`release-level` workflow) enforces presence and the path floor: docs-, test-
and CI-only changes may be `none`; `backend/` code (excluding tests and docs),
`cli/`, `frontend/src/` and `scripts/release*` may not. `major` also needs the
owner's `semver:major-approved` label. See `RELEASING.md`.

## Commits

- Conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`, `test:`,
  `refactor:`, `style:`), with a scope when it helps: `fix(orders): ...`.
- Never commit `.env`, `db.sqlite3`, `media/`, or `venv/` (all git-ignored; CI
  also scans for secrets).

## Deploys

**Backend** — `.github/workflows/deploy.yml`, gated on a green `backend-tests`
run and a green `secret-scan` on the same commit, opt-in via the
`DEPLOY_ENABLED` repository variable. One ssh call executes the repo's release
script on the deploy host: `scripts/release-uat.sh` (the UAT flow over the
`cartwright-net` network; tracked executable, selected by deploy.yml's `-x`
test) when present, `scripts/release.sh` otherwise. `scripts/release.sh` is
also the manual/local release path, and its sequence is: build the image →
start db and redis (health-gated) → migration review (fail-closed
`makemigrations --check`) → migrate → collectstatic → recreate the backend
and wait for `/health/` → recreate worker and beat on the released image.

**Reference storefront** — `.github/workflows/frontend-deploy.yml` after a successful
`frontend-tests` push run on `spec-comp`/`integration` or `main` that touches
`frontend/**` or the workflow file itself: OpenNext build, then
`wrangler deploy` to the Cloudflare worker. It is not part of
`docker-compose.yml`; the backend compose stack never serves the storefront.

## Licensing

The work is source-available under the Business Source License 1.1 - see
`LICENSE` for the terms and `LICENSING.md` for the plain-language summary. It
is not OSI open source until each version's Change Date, when it converts to
Apache 2.0.

By opening a pull request you confirm that you wrote the contribution or have
the right to submit it, and you give Uzair Malkani a permanent, worldwide,
royalty-free right to use, change, sublicense, relicense and sell it as part of
Cartwright, under this or any other licence. You keep your own copyright.
Nothing needs to be signed. If you submit through an automated agent, you make
this confirmation as the person or organisation responsible for it. This does
not apply to third-party files that carry their own licence, such as fonts;
those stay under that licence.
