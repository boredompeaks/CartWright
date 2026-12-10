"""The orders view layer, split by domain.

Callers import each view (and the helpers they test) from the module that
defines it -- ``orders.views.checkout``, ``orders.views.order`` and the rest.
This package deliberately re-exports nothing: a facade here would let tests
patch string paths or import internals through a second, layout-coupled name,
so the urlconf and the test suite import from the owning module instead.
"""
