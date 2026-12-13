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

<!-- PR201-delta1: wt19-stringly row landed on feat after the cutover base; carried verbatim. All pre-cutover rows remain in the archive above. -->
| wt19-stringly | 2026-12-13 | backend/orders/models.py, backend/orders/inventory.py, backend/orders/webhooks.py, backend/orders/migrations/0035_held_for_refund_at.py, backend/products/models.py, backend/products/migrations/0021_stockmovement_order.py, backend/orders/tests_stringly_evidence.py, backend/orders/tests_stringly_migrations.py, backend/docs/changes.md | Fulfilment and held gates now read only relational evidence: StockMovement.order FK (set by the sole sale writer, note kept as display text) backs _sale_committed, and Order.held_for_refund_at (stamped once by the sole bind_held_capture writer shared by all five held sites, retained after settlement) backs the held gates, preserving the #193 refunded-hold confirm refusal; audit settlement detail stays a display/audit artifact and is never sniffed. Backfills parse legacy SALE notes and earliest audit markers (near-moot on fresh deploys). | REFUND_OVERSPEND | high |
| PR201-delta1 | 2026-12-13 | backend/tests/test_deployment_contract.py, scripts/doc_claims_restructure_map.json, cli package (launcher, tests, packaging), backend/docs/architecture.md, backend/docs/changes.md | Merge feat/add-frontend (3fc5ed0) into the rebrand branch resolving the changes.md cutover conflict by carrying the post-cutover wt19-stringly row verbatim; deployment-contract test pins the exact CARTWRIGHT_IMAGE override form on all three app services; doc-claims restructure map drops cites_in scopes naming archived docs and the seed_demo entry they emptied; CLI default image corrected to the published ghcr.io/boredompeaks/perfume-store-backend-backend and the wheel now bundles the root LICENSE; architecture staff-capability credit corrected to common/permissions.py. | RELEASE_DRIFT | high |
| PR201-delta2 | 2026-12-13 | cli/LICENSE, cli/pyproject.toml, cli/cartwright/cli.py, cli/tests/test_cli.py, cli/README.md, backend/ops/services.py, backend/ops/tests.py, backend/docs/changes.md | Cartwright up migrates before starting the backend so a fresh database is schema'd before any health poll, the health probe reports shipping unconfigured instead of failing when the database is unmigrated while other errors stay loud, and the CLI distribution bundles a license copy synced to the repository root so both built artifacts carry it. | RELEASE_DRIFT | high |
| PR201-delta3 | 2026-12-13 | cli/cartwright/cli.py, cli/tests/test_cli.py, cli/README.md, scripts/doc_claims.py, scripts/tests/test_doc_claims.py, backend/docs/changes.md | Cartwright up validates requested compose services before any action, auto-migrates a provably fresh table-less database, and skips migration on an existing or unverifiable database unless --migrate is given after pausing capture writers; the doc-claims index now covers the cli package so changelog cites to cli files verify against the tree. | RELEASE_DRIFT | high |
