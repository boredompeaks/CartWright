# Conventions

Rules every change is held to. Much of the tree predates them: when you touch a file, bring it to the rule - targeted, never a mass rewrite. `CONTRIBUTING.md` owns how to set up, test and submit; `RELEASING.md` owns releases. This file owns what the code must look like.

## Moving code

- A move changes location, never API. When code moves to untangle imports, re-export it from the old module so every importer keeps working; delete the shim only in a separate, explicitly breaking change.
- A move is behaviour-preserving: same callables, same side effects, same URLs. The unchanged suite plus a pin that the old import path resolves to the same object is the proof.

## Imports and cycles

- No function-level imports to dodge an import cycle. Break the cycle by moving the leaf or the shared piece where it belongs; a deferred import hides the edge, it does not remove it.
- A function-level import is allowed only for a stated non-cycle reason (optional dependency, test isolation) - say which in a comment.
- The import-graph ratchet is the proof: `backend/tests/test_import_graph.py` requires an acyclic module-level graph and pins the remaining function-level SCC count. A slice that breaks a cycle lowers the literal in the same PR.
- `PLC0415` (import outside top level) comes last: enable it once the ratchet shows the cycles are gone, never as a substitute for breaking them.

## Monkey patching

- Patch the exact object the SUT resolves through, with `patch.object`: the SUT module for a from-imported binding, the defining module for a module attribute or global, the underlying module for a chain, `Model.objects` for a manager chain, the owning module for a constant. Reuse the test file's existing import alias.
- Never add an internal string-path patch (`patch("orders.refunds.get_provider_adapter")`). `backend/tests/test_patch_coupling_contract.py` is the AST ratchet: its enumerated baseline only shrinks, and a silently removed baseline site fails too.
- Do not patch a private name at a new site without a named seam - a public, stable attribute or function that is the SUT's resolution point. Patching `_helper` asserts that `_helper` is the seam; record that where the seam is defined.
- The goal is fewer patch sites, not prettier ones. Convert a site, then shrink the baseline; `patch.object` on a private name with no seam removes no coupling and is not progress.

## Naming

- Models: singular `CapWords` (`Product`, not `products`).
- One view per endpoint, named for what it does (`product_list`, `order_detail`, `admin_order_fulfill`); do not grow a dispatcher that handles unrelated methods.
- Private helpers are prefixed `_` (`_same_purchase`, `_maintenance_gated`).
- A view module is never named after a Python keyword: the HTTP views live in `orders/views/returns.py` (ratified for #73), while `orders/returns.py` stays the return lifecycle seam (`orders.views.returns` vs `orders.returns`).

## Django / DRF

- Keep the view's contract visible: `@api_view`, `@permission_classes`, and its throttle scope or class at the view. Function views and DRF classes both exist; one endpoint per view either way.
- Authorization via `permission_classes` (`IsAuthenticated`, `IsAdminUser`, custom object permissions) - never an inline `request.user.is_staff` check in a view.
- The default permission is `IsAuthenticated` (`config/settings/api.py`); opening an endpoint is a deliberate act.
- Serializers declare explicit `fields`, never `"__all__"`.
- New unique or slug generation handles `IntegrityError` with a retry, never check-then-act.
- Registration and password reset both run `validate_password` - the same policy everywhere.

## Money

- Money columns are `DecimalField(max_digits=10, decimal_places=2)`. Use `common/money.py` (`quantize_money`, `quantize_for_storage`, `to_minor_units`/`from_minor_units`); never `float`, and never compare or serialize an unquantized value.
- Exactness is not best-effort: a value a (10, 2) column cannot hold exactly is refused (`StorageInexactError`), never silently stored as a different amount. The configured currency must be exactly representable; `config.settings` refuses the others at boot.
- Side-effectful payment, stock and coupon flows run inside `transaction.atomic()` with `select_for_update()` on the rows that gate concurrency.
- A money-path change is mutation-proven with mutmut (pinned in `backend/requirements.lock`) before merge. The weekly job (`.github/workflows/mutation-weekly.yml`) is not a PR gate yet (#76), so the evidence belongs in the PR body.
- Money tests are literal oracles: expected amounts are hand-written literals, never recomputed from the constant or helper under test - a recomputed oracle agrees with a wrong constant from both sides.

## Lock order

Money-path writers acquire row locks left to right, never a left row while holding a right one:

`User -> Cart -> Order -> Product -> ProductVariant -> cart items -> Coupon -> ShippingRate -> ShippingMethod`

Order-owned children follow their order: `Order -> Refund / ReturnRequest`. The `Shipment` pair runs the other way: every parcel writer locks `Shipment` before `Order` (`shipping.lifecycle.sync_order_status`, `shipping.admin`), because a carrier scan is driven by the parcel and only then syncs its order - never take `Order` and then wait for a `Shipment` row.

- A credit note is written under its invoice's row lock (`orders.credit_notes._issue`), which takes no order or refund lock.
- Tax policy saves serialise on the advisory lock in `TaxPolicy.clean`, taken before any policy or rate row is written.
- A newly inserted row is not an existing-row lock, but every row its foreign keys reference is locked before the insert. PostgreSQL runs Django's deferred FK checks at COMMIT and takes KEY SHARE on the parent, so an unheld parent becomes a lock acquired after every row lock the transaction already took.
- Cart items come after products because a product or variant delete cascades into them; the sign-in merge and cart cleanup lock products and variants `FOR KEY SHARE`, so a sale does not block them. A sale takes no cart lock: its cleanup runs after commit (`cart.services.run_sale_cleanup`). Sign-in and that cleanup wait at most `CART_LOCK_WAIT_MS`, below `deadlock_timeout`, then leave the work for later, so they give way to any writer. A guest cart's advisory lock is taken just before its row, by every write and by the sign-in that reserves the cart for an account (`cart.services.locked_cart`).
- Lock product sets by ascending pk, products before variants (`orders.inventory.lock_product_rows`).
- A joined `select_for_update()` locks every joined table; pass `of=("self",)` when only the driving row is protected (`shipping.pricing`).
- A staff API key's refund locks its `ApiKey` row before the order (`orders.refunds.key_limits`), so its refunds on different orders share one daily total. Revoking a person's keys takes `User -> ApiKey`.
- The user row is outermost when a transaction locks it (`common.locking.lock_user`), because idempotency writers hold it while they probe orders and captures check their audit rows' user FK at COMMIT.
- Retries (`orders._deadlock.with_deadlock_retries`) are a backstop for a violation, never the ordering itself.

## Security

- No secrets in code or docs. `.env` is git-ignored; `.env.example` documents the keys.
- Every public mutating endpoint sets a throttle scope. `ScopedRateThrottle` is the default class and an unscoped view is unthrottled.
- Anonymous flows answer uniformly - a caller must not learn "exists but not yours" from "does not exist".
- Tests never hit the network; the payment client is faked at the SDK boundary.

## Testing

- New behaviour ships with its tests in the same commit.
- Every view gets at least one behaviour test and one permission test before it is modified.
- Drive every value a table admits, not just the happy line: full line coverage is not evidence that a state was reasoned about.
- Count failures from the `FAILED (failures=N)` line, never from a run summary - on a green run the summary reports nothing, and nothing is not zero.
- PostgreSQL is the CI engine (`backend-tests.yml`). SQLite is a nightly reference (`sqlite-nightly.yml`), never evidence for locking, constraints or concurrency.

## Evidence and claims

Prose is held to the same standard as code: a number is a claim until a command produced it.

- Never write a figure you did not measure in this session, and never transcribe one a review handed you - reproduce it or contradict it.
- Changelog figures are printed, not typed: `scripts/changelog_figures.py floor --task <id>` and `mutation --task <id>`; `check --base <sha>` fails a row with no artifact behind it. `scripts/mutation_evidence.py` replays recorded mutations.
- `scripts/doc_claims.py` enforces the mechanically decidable half (quoted test names, module paths, file:line references, changelog byte integrity). It judges no prose, but a checkable claim must not pass unlisted.
- Measure the instrument, not just the reading: cross-check exit codes (a quiet formatter can print nothing while exiting 1) and take counts from the line that reports them.
- A document cannot count its own occurrences - describe, never tally, your own contents.
- Edit docs with the editor, never through a shell write. With no `.gitattributes`, a Windows checkout (`core.autocrlf=true`) is CRLF while the committed blob is LF-only, so measure bytes on the blob (`git cat-file blob`), never on the worktree.

## Comments and documentation

Volume is measured, not asserted: `scripts/doc_metrics.py` pins the definition, `scripts/doc_metrics_baseline.json` is the baseline, and the `doc-metrics-trend` job in `doc-claims-nightly.yml` reports the default branch.

- A comment earns its place only by being non-obvious: say why, an invariant, a concurrency authority, a deliberate omission, a cross-module coupling. Never restate the next line, narrate the diff, or preserve history (`SPEC-` ids, "used to", "previously") - history belongs to git and `changes.md`, and a durable decision belongs in an ADR (`backend/docs/adr/0000-template.md`).
- Docs are cut, not grown. A change that raises the docs:code ratio removes at least as many doc bytes or carries an ADR saying why the growth earns its place. Prefer editing an existing doc to adding one; the append-only `changes.md` ledger is exempt because its row is the record.
- The baseline only ratchets down: `python scripts/doc_metrics.py baseline` refuses a higher ratio unless `--accept-increase` is passed with the reason recorded. Locally, `python scripts/doc_metrics.py measure` prints the numbers and `check` fails on a rise.
- A red nightly trend is a finding to report, not a reason to raise the baseline.

## Style

- `ruff check` and `ruff format` are the gate: 88 columns, no tabs. The formatter of record is ruff, not Black; config is `backend/pyproject.toml` and the version comes from `backend/requirements.lock`.
- No commented-out code blocks; remove dead code.
