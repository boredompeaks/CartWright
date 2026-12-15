# Conventions

Rules for all future changes to this repo. Existing code predates some of these; align files when touching them (see fix plan Phase 0).

## Naming

- Models: singular, `CapWords` (`Product`, not `products`).
- Views: verb-first (`product_list_create`, not `product_list` handling 5 methods).
- View modules are never Python keywords: the HTTP views live in `orders/views/returns.py` (ratified for #73), while `orders/returns.py` stays the return lifecycle seam (`orders.views.returns` vs `orders.returns`).
- Private helpers prefixed `_` (existing pattern: `_send_email`).

## Django / DRF

- Prefer DRF class-based views (`generics.ListCreateAPIView`, `ModelViewSet`) over multi-method function views.
- Authorization via `permission_classes` (`IsAuthenticated`, `IsAdminUser`, custom object perms) — never inline `request.user.is_staff` checks.
- Money: `DecimalField(max_digits=10, decimal_places=2)` only; always `quantize` before comparing/serializing; never `float`.
- Side-effectful request flows (payments, stock, coupons) must run inside `transaction.atomic()` with `select_for_update()` on rows that gate concurrency.
- New unique/slug generation must handle `IntegrityError` retry, not check-then-act.
- Serializers: explicit `fields`, never `'__all__'`.
- Registration and password reset must run `validate_password` — the same policy everywhere.

## Security

- No secrets in code or docs. `.env` is git-ignored; `.env.example` documents keys.
- Every public mutating endpoint gets a throttle scope (see fix plan Phase 2).
- Uniform responses on anonymous flows (no existence leaks).
- New endpoints default to `IsAuthenticated`; open them deliberately.

## Testing

- Every view gets at least one unit test + one permission test before being modified.
- New features ship with tests in the same commit.
- Tests must not hit the network: Razorpay client gets faked/mocked in tests.
- Never patch by string path (`patch("orders.refunds.get_provider_adapter")`): use `patch.object` on the exact object the SUT resolves through (the SUT module for a from-imported binding, the defining module for a module-attribute/global lookup, the underlying module for a chain, `Model.objects` for a manager chain, the owning module for a constant), reusing the test file's existing import alias.

## Git

- Branch naming: `fix/<topic>`, `feat/<topic>`, `docs/<topic>`.
- Conventional commits: `feat:`, `fix:`, `docs:`, `chore:`, `test:`, `refactor:`.
- `master` stays deployable; feature work on branches.
- Never commit: `.env`, `db.sqlite3`, `media/`, `venv/` (all git-ignored).

## Evidence claims

This repo has an oracle for code (the suite) and, until recently, none at all
for prose. Every drift finding in the SPEC-1 run was a claim that no machine
could check: an unmeasured mutation count, a quoted test name that does not
exist, a byte count that moved because a shell write ate characters. Prose is
therefore held to the same standard as code.

- **A number is a claim until a command produced it.** If you write a figure
  into a report or into `docs/changes.md`, that figure came from a command you
  ran in this session. If you did not run it, do not write it. "Measured 11"
  with no command behind it is a fabrication, not a measurement.
- **In the changelog, the figure is printed, not typed.**
  `scripts/changelog_figures.py floor --task <id>` runs the suite with coverage
  on every engine it can resolve, saves what it measured to a per-task JSON
  artifact under `scripts/figures/`, and prints the bullet to paste;
  `mutation --task <id>` prints the same for one replayed mutation's verdict,
  failure count and test count. `check --base <sha>` then exits 1 on any
  changelog row whose floor figure or `failures=N` mutation figure has no
  artifact behind it, naming the row. It holds itself to the rules above: a
  green run's failure count is absent rather than zero, a floor measured on one
  engine is labelled `SINGLE-ENGINE`, and a figure it cannot measure is an
  error rather than a number. Two decisions about what it judges are worth
  stating here, because both were arrived at by making it red on correct prose:
  it reads an **agent-run row** as a table line whose first cell is a date, so
  the floors tables and before/after engine comparisons embedded in a section's
  prose are reported and counted rather than failed — failing them demanded
  artifacts named after table cells, which nothing can produce; and a figure that
  **no artifact can ever back** is exempted only by the committed inventory at
  `scripts/changelog_figures_baseline.json`, one entry per task carrying a
  written reason. The inventory is written only by an explicit
  `check --update-baseline`, never by the gate, and an entry whose reason does
  not clear a length floor is a hard error — so regenerating the file cannot
  turn a red gate green, and a **new** hand-typed figure is still red.
- **Never transcribe a number you were given.** When a review hands you the
  correct value, that value is a *hypothesis*, not the answer. Reproduce it or
  contradict it; either outcome is a fine report. This is not a formality — in
  SPEC-1-B07d cycle 2 a builder was handed a table of correct mutation counts
  and restated four of six without re-deriving them, and two of the five the
  brief supplied were themselves wrong.
- **A recomputed oracle is not an oracle.** A pin whose expected value is
  derived from the constant under test agrees with a wrong constant from both
  sides. Use hand-written literals.
- **Coverage measures lines executed, not states reasoned about.** A gate at
  100% can still be wrong about a value nothing drives it with. Enumerate every
  value a table admits and drive each one.
- **Count failures from the `FAILED (failures=N)` line**, never from a run
  summary: on a green run the summary reports nothing, and nothing is not zero.
- **Measure the instrument, not just the reading.** `black --quiet` prints no
  summary while still exiting 1, which is how "0 dirty everywhere" gets
  believed. Cross-check the exit code. Black's changed lines must be
  intersected with the diff's *added* lines — hunk granularity over-counts.
- **A file cannot count its own occurrences.** Any claim a document makes about
  its own contents is false the moment it writes the citation. Describe rather
  than count.
- **Docs are edited with the editor, never through a shell.** PowerShell
  `ReadAllText`/`WriteAllText`/`Set-Content`/`Out-File` and shell redirects
  have corrupted `docs/changes.md` by eating bytes invisibly. Measure bytes on
  the committed blob (`git cat-file blob`), never the worktree: `core.autocrlf`
  is on with no `.gitattributes`, so the checkout is CRLF and the commit is
  LF-only.

`scripts/doc_claims.py` enforces the mechanically decidable half of this in CI
(missing test names, missing paths, out-of-range line refs, byte integrity).
`scripts/mutation_evidence.py` replays recorded mutations so an inflated
figure cannot be published. Neither judges prose; both refuse to let a checkable
claim pass unlisted.

## Comments and documentation volume

Comment and docstring volume is measured, not asserted. `scripts/doc_metrics.py`
pins the definition and `scripts/doc_metrics_baseline.json` is the committed
baseline: physical lines in tracked app Python (`backend/**/*.py`, excluding
migrations and test modules) are classified once as blank, docstring, comment or
logic; docs are tracked `backend/docs/**/*.md` bytes, excluding the append-only
`backend/docs/changes.md` ledger (reported separately: one row per change is
mandatory, so its growth cannot be cut). The measurement reads the git index
(what the next commit contains), never the working tree, so a CRLF checkout and
an LF checkout produce the same numbers. Run
`python scripts/doc_metrics.py measure` to print the numbers and
`python scripts/doc_metrics.py check` to fail when a ratio rose above the
baseline.

**Baseline (2026-11-12, after the repo-wide comment prune).** App Python:
12,719 logic, 1,697 comment, 2,023 docstring lines — 0.293 comment/docstring
lines per logic line and 22.6% of non-blank lines. The docs:app-Python byte
ratio is recorded in the baseline artifact (≈1.14 bytes of cuttable docs per
byte of app code; the append-only ledger is ≈1.07 MB on top and is reported, not
ratcheted). Comment pruning shrank the app-code denominator, so the byte ratio
rose even though no doc was added; that increase is recorded with
`--accept-increase`, and it is not a licence to grow docs. These figures are a
snapshot; the artifact is the source of truth. The figures #80 filed (12,870 /
4,435 / 6,063) are reproduced exactly by this definition at the audit commit, so
the "unmeasured" half of the finding was the absence of a tool, not an
irreproducible number. The owner-directed prune that produced this baseline hit
backend code and tests, scripts, frontend, templates and configuration; it is a
one-off pass, not a standing invitation to mass-rewrite files.

The policy:

- **A comment earns its place only by being non-obvious.** The test: would a
  competent reader know this from the code, the types, or git? If yes, delete
  it. Say *why*, an invariant, a concurrency authority, a deliberate omission,
  a cross-module coupling — never restate the next line (`# Check stock`),
  narrate the diff, or preserve history (`SPEC-`/`TIER-` ids, "used to",
  "previously"). History belongs to git and `docs/changes.md`; a decision that
  outlives its commit belongs in an ADR, starting from
  `docs/adr/0000-template.md`.
- **Docs are cut, not grown.** A change that raises the docs:code byte ratio
  must remove at least as many doc bytes, or carry an ADR that says why the
  growth earns its place. Prefer editing an existing doc to adding a new one;
  the ledger does not need a summary of every file it already names. The
  append-only ledger is exempt from the ratio for the same reason it is
  excluded from the measurement: its row is the record, not documentation
  that can be cut. A pure comment prune can raise this ratio mechanically by
  shrinking the denominator, which is why such an increase is recorded
  explicitly rather than paid for by deleting docs.
- **The baseline only ratchets down.** `doc_metrics.py baseline` refuses to
  record a higher ratio unless `--accept-increase` is passed, and an accepted
  increase needs its reason in the changelog row. Align existing comments when
  a file is next touched; the 2026-11-12 repo-wide prune is the one-off
  exception, and future cleanup stays targeted.
- **The nightly job reports the trend.** The `doc-metrics-trend` job in
  `.github/workflows/doc-claims-nightly.yml` checks the default branch; a red
  run is a finding to report, not a reason to raise the baseline.

## Style

- Black-compatible formatting (88 cols), no tabs.
- No commented-out code blocks; remove dead code.
- Comments explain *why*; the code explains *how*. Comment the WHY and the
  invariant, never the WHAT: a comment that restates the next line (`#
  Check stock` above a stock check, a banner naming the function beneath
  it) rots the moment the line changes and tells a reader nothing the code
  did not. The comment-worthy invariant is the one the code cannot show on
  its own — a concurrency authority, a deliberate omission, a cross-module
  coupling. Change history does not belong in a comment; it belongs in git and
  `docs/changes.md`, and a durable decision belongs in an ADR (see above).

  Before (what + history):

      # Check stock
      if quantity > product.stock:  # added after the oversell bug

  After (why + invariant):

      # Advisory only: stock can drop between here and capture, so the
      # authority for "enough stock" is commit_order_sale's summed
      # re-check at payment time, not this unlocked read.
      if quantity > product.stock:
