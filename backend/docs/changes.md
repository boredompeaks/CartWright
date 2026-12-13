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

<!-- PR201-delta4: #71 section landed on feat after the cutover base; carried verbatim below the cutover notice. All pre-cutover rows remain in the archive above. -->
## 2026-12-13 — #71 (partial, step 1): strict error-envelope mode + unmatched-API-route envelope

- `common/errors.py` — `ERROR_ENVELOPE_STRICT` (env, default false): when true, `ErrorEnvelopeMiddleware` raises `NonEnvelopeErrorResponse` (logged) instead of rewriting an ad-hoc error body, so tests fail at the view site (#71 step 1). The DRF handler no longer double-wraps an already-enveloped body. Unmatched `/api/` routes (Django HTML 404, never seen by a view/handler) now synthesise the uniform `{"error","code","details"}` envelope centrally; non-API 404s and success responses untouched. The ad-hoc rewrite branch remains for production until the ~139 literal `"error":` sites across 14 non-test files raise DRF exceptions (#71 steps 2-3, follow-up).
- `config/settings.py` / `.env.example` — `ERROR_ENVELOPE_STRICT` env knob, default false.
- `tests/test_error_envelope.py` — wire-contract pins per error class (400 field details, 401, 403, 404 view+router, 405, 429 with `Retry-After`, debug-off 500 no-leak, malformed/non-object JSON) across accounts/orders/products/cart, plus strict-mode raise/pass cases.

## Entries

<!-- PR201-delta1: wt19-stringly row landed on feat after the cutover base; carried verbatim. All pre-cutover rows remain in the archive above. -->
| wt19-stringly | 2026-12-13 | backend/orders/models.py, backend/orders/inventory.py, backend/orders/webhooks.py, backend/orders/migrations/0035_held_for_refund_at.py, backend/products/models.py, backend/products/migrations/0021_stockmovement_order.py, backend/orders/tests_stringly_evidence.py, backend/orders/tests_stringly_migrations.py, backend/docs/changes.md | Fulfilment and held gates now read only relational evidence: StockMovement.order FK (set by the sole sale writer, note kept as display text) backs _sale_committed, and Order.held_for_refund_at (stamped once by the sole bind_held_capture writer shared by all five held sites, retained after settlement) backs the held gates, preserving the #193 refunded-hold confirm refusal; audit settlement detail stays a display/audit artifact and is never sniffed. Backfills parse legacy SALE notes and earliest audit markers (near-moot on fresh deploys). | REFUND_OVERSPEND | high |
| PR201-delta1 | 2026-12-13 | backend/tests/test_deployment_contract.py, scripts/doc_claims_restructure_map.json, cli package (launcher, tests, packaging), backend/docs/architecture.md, backend/docs/changes.md | Merge feat/add-frontend (3fc5ed0) into the rebrand branch resolving the changes.md cutover conflict by carrying the post-cutover wt19-stringly row verbatim; deployment-contract test pins the exact CARTWRIGHT_IMAGE override form on all three app services; doc-claims restructure map drops cites_in scopes naming archived docs and the seed_demo entry they emptied; CLI default image corrected to the published ghcr.io/boredompeaks/perfume-store-backend-backend and the wheel now bundles the root LICENSE; architecture staff-capability credit corrected to common/permissions.py. | RELEASE_DRIFT | high |
| PR201-delta2 | 2026-12-13 | cli/LICENSE, cli/pyproject.toml, cli/cartwright/cli.py, cli/tests/test_cli.py, cli/README.md, backend/ops/services.py, backend/ops/tests.py, backend/docs/changes.md | Cartwright up migrates before starting the backend so a fresh database is schema'd before any health poll, the health probe reports shipping unconfigured instead of failing when the database is unmigrated while other errors stay loud, and the CLI distribution bundles a license copy synced to the repository root so both built artifacts carry it. | RELEASE_DRIFT | high |
| PR201-delta3 | 2026-12-13 | cli/cartwright/cli.py, cli/tests/test_cli.py, cli/README.md, scripts/doc_claims.py, scripts/tests/test_doc_claims.py, backend/docs/changes.md | Cartwright up validates requested compose services before any action, auto-migrates a provably fresh table-less database, and skips migration on an existing or unverifiable database unless --migrate is given after pausing capture writers; the doc-claims index now covers the cli package so changelog cites to cli files verify against the tree. | RELEASE_DRIFT | high |
| PR203-delta1 | 2026-12-13 | docker-compose.monitoring.yml, monitoring/grafana/dashboards/cartwright-overview.json, monitoring/prometheus/alerts.yml, monitoring/prometheus/prometheus.yml, monitoring/README.md, scripts/deploy_guard.sh, backend/tests/test_deployment_contract.py, backend/docs/changes.md | Netdata runs as 201:201 on a pinned v2.13.0 (root under cap_drop ALL crash-looped on a fresh netdata-owned volume), the NUMA panel uses the emitted node_memory_numa_MemFree, RedisLatencyHigh pins quantile "99", floating image tags are explicit versions, the SMTP probe is off by default, and the contract tests assert the exact alert set plus flock/streak-reset guards. | TEST_GAP | high |
| PR203-delta2 | 2026-12-13 | docker-compose.monitoring.yml, monitoring/README.md, backend/tests/test_deployment_contract.py, backend/docs/changes.md | Merged feat/add-frontend resolving the changes.md cutover conflict by union (feat rows verbatim plus the PR203-delta1 row exactly once); removed the inert docker.sock mount from Netdata (as 201:201 it cannot read the root:docker 0660 socket, probed Permission denied against a root control that reads fine), corrected the README root-equivalent claim, and pinned the absence in the contract tests; cadvisor covers container metrics. | TEST_GAP | high |
| PR208-delta1 | 2026-12-13 | backend/accounts/models.py, backend/accounts/migrations/0005_wishlistitem.py, backend/accounts/views.py, backend/accounts/tests_wishlist.py, backend/docs/changes.md | WishlistItem drops the plain duplicate index on user and product so the unique constraint alone indexes that pair, with the viewset serializer helpers retained solely for browsable form rendering. | CODE_SMELL | high |
| PR212-delta1 | 2026-12-13 | backend/config/wsgi.py, backend/orders/checks.py, backend/shipping/checks.py, backend/shipping/lifecycle.py, backend/shipping/parcel.py, backend/shipping/provider.py, backend/shipping/tests_provider_seam.py, backend/docs/changes.md | A direct WSGI boot now refuses a bogus shipping adapter exactly like a bogus payment adapter, configured shipping adapters are tried in order with first success booking exactly once and failures falling through, `code` is part of boot conformance, tracking scans settle monotonically with exception above in_transit and below delivered, and a stored parcel weight of zero falls through the chain instead of booking a 0 g parcel. | BOOT_FAIL_OPEN | high |
