# ADR 0001 — Normative addendum for GH-119's missing contracts

- **Status:** accepted
- **Date:** 2026-12-06
- **Deciders:** GH-119 owner (scope) and the implementing agent (record)
- **Supersedes:** none

## Context

GH-119 verified six areas where the product specification states principles but
not the rules an implementer or test must follow: capture exceptions, tax and
invoicing, idempotency keys, progressive delivery, payment/refund edges, and
operational privacy. The 5,734-line specification is not versioned in this
checkout, so there is no spec file to edit, and implementing all six areas is
out of scope for this ticket. Leaving the gaps in prose in GH-119 alone gives
the related implementation tickets no stable text to cite.

The change adds documentation to a tree whose docs:app-Python byte ratio is
0.9446 against the committed 1.141443 baseline, so the growth stays inside the
recorded budget.

## Decision

Adopt `backend/docs/spec-contracts.md` as the in-repo normative supplement for
the six gaps, with stable `SC-1`..`SC-6` clause IDs, acceptance conditions and
traceability to the requirement IDs the repository already uses. Only the
missing clauses are written; existing specification requirements are preserved
by reference. No product behaviour changes. The related implementation tickets
remain the owners of code changes.

When the external specification absorbs these clauses, this addendum becomes a
pointer to it or is removed, rather than remaining a second source of truth.

## Consequences

Implementers and tests gain one citable text for the missing contracts, and the
PR stays docs-only. The cost is one normative document plus this ADR, and the
risk that the two texts drift until the merge happens; the stable clause IDs
and the explicit "text of record until folded in" status are the mitigation.

## Alternatives considered

- Implement the six areas now — rejected: broad product changes, explicitly
  outside GH-119's specification-debt scope.
- Split the clauses across six PRs — rejected: one coherent amendment is
  smaller to review and avoids six competing traceability tables.
- Do nothing — rejected: leaves implementers without testable rules and keeps
  the findings trapped in issue prose.