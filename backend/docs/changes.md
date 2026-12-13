# Changelog

Running log of repo-level changes. Keep updated with every commit that matters.

## CUTOVER NOTICE - 2026-12-13

The previous ledger reached 2,184 lines of dense task rows and is **closed**.
It is not lost:

- in git: `git show 04a8bce:backend/docs/changes.md`
- local archive: `~/archive/cartwright-docs-2026-12-13/backend/docs/changes.md`

Rules from here, so nobody is guessing:

- Append new rows **below this notice**, one row per task, same columns as before.
  Never rewrite rows above yours.
- Do not reconstruct or re-open the old ledger. If you need an old task's figure,
  read it from the archive path above.
- Figures are printed, not typed: `python scripts/changelog_figures.py floor --task <id>`.
- The byte-integrity gate refuses any shrink of this file. A cutover is the only
  sanctioned shrink and must be done with `python scripts/doc_claims.py
  --update-baseline` plus an owner decision recorded here.

## Entries
