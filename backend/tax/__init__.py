"""Policy-driven tax engine: pure quoting, a regime registry and the rate table.

The seam is ``policy.quote_tax``: a pure function of a loaded policy and the
order's lines. GST (India), VAT (EU-style) and any downstream regime are policy
objects registered in :mod:`tax.regimes`, never forks of the engine.
"""
