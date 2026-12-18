"""Import-graph ratchet for issue #70 (recon plan §1/§5/§7.4).

AST/Tarjan over the non-test, non-migration modules: direct top-level
imports only (submodule candidates expanded), ``TYPE_CHECKING`` imports
excluded as non-runtime edges. Two literal counts are pinned:

- top-level SCCs larger than one module: the module-level graph must
  stay acyclic, so this count never rises;
- top+function-level SCCs: falls as later #70 slices break each cycle.
  Update the literal in the same PR that breaks a cycle.

Slice 1 (ops hoists) removes function-level edges that were in no SCC,
so both counts are unchanged from the pre-slice tree. Slice 3 (common core
cycle, plan §4.1) breaks the 7-module SCC A down to the products pair
{products.models, products.notifications}: the count stays 4 until slice 4
(plan §4.3) breaks that pair. Slice 4 (products restock) removes the last
SCC A edges, leaving only SCCs B, C and D (orders inventory/webhooks/refunds,
shipping lifecycle/tasks, held-auto-refund/tasks): the count falls to 3.
Slice 5 (orders recorded-refunds, plan §4.2) breaks SCC B: the deadlock retry
moves to the ``orders._deadlock`` leaf and the recorded-refund reconciler to
``orders.recorded_refunds``, so the count falls to 2. Slice 6 (held-refund
worker, plan §4.4) breaks SCC D: the worker body moves to
``orders.held_refund_worker``, ``orders/tasks.py`` imports it at top level and
``orders.held_auto_refund`` imports the task at top level, so the count falls
to 1 (SCC C, shipping lifecycle/tasks, remains for slice 7). Slice 7
(shipping booking hook, plan §4.5) breaks SCC C: the sale-committed hook
and its enqueue move to ``shipping.booking_hook``, which imports the
worker at top level, so the count reaches 0.
"""

import ast
import sys
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def _module_name(path, root):
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_test_file(path, root):
    rel = path.relative_to(root)
    if "tests" in rel.parts[:-1]:
        return True
    return rel.name.startswith("test_") or rel.name.startswith("tests_")


def _resolve(node, pkg, universe):
    targets = []
    if isinstance(node, ast.Import):
        targets.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            parts = pkg.split(".") if pkg else []
            if node.level > len(parts):
                return set()
            prefix = ".".join(parts[: len(parts) - node.level + 1])
            mod = prefix + ("." + node.module if node.module else "")
            mod = mod.strip(".")
        else:
            mod = node.module or ""
        targets.append(mod)
        targets.extend(
            f"{mod}.{alias.name}" if mod else alias.name
            for alias in node.names
            if alias.name != "*"
        )
    out = set()
    for target in targets:
        if target in universe:
            out.add(target)
        parts = target.split(".")
        for i in range(len(parts), 0, -1):
            candidate = ".".join(parts[:i])
            if candidate in universe:
                out.add(candidate)
                break
    return out


def _collect(root):
    files = {}
    for path in sorted(root.rglob("*.py")):
        if "migrations" in path.parts or _is_test_file(path, root):
            continue
        files[_module_name(path, root)] = path
    universe = set(files)
    top_edges = {name: set() for name in universe}
    func_edges = {name: set() for name in universe}
    for name, path in files.items():
        if path.name == "__init__.py":
            pkg = name
        elif "." in name:
            pkg = name.rsplit(".", 1)[0]
        else:
            pkg = ""
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def visit_top(node, name=name, pkg=pkg):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    top_edges[name] |= _resolve(child, pkg, universe)
                elif isinstance(child, ast.If):
                    # TYPE_CHECKING imports are not runtime edges.
                    test = child.test
                    is_tc = (
                        isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"
                    ) or (
                        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
                    )
                    if not is_tc:
                        visit_top(child)
                elif isinstance(child, ast.Try):
                    visit_top(child)

        visit_top(tree)

        def visit_func(node, in_func=False, name=name, pkg=pkg):
            for child in ast.iter_child_nodes(node):
                nested = in_func or isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
                if in_func and isinstance(child, (ast.Import, ast.ImportFrom)):
                    func_edges[name] |= _resolve(child, pkg, universe)
                visit_func(child, nested)

        visit_func(tree)
    return universe, top_edges, func_edges


def _scc_count(nodes, edges):
    index_counter = [0]
    stack = []
    lowlink = {}
    index = {}
    on_stack = {}
    count = [0]

    def strongconnect(v):
        index[v] = index_counter[0]
        lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack[v] = True
        for w in edges.get(v, ()):
            if w not in index:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif on_stack.get(w):
                lowlink[v] = min(lowlink[v], index[w])
        if lowlink[v] == index[v]:
            size = 0
            while True:
                w = stack.pop()
                on_stack[w] = False
                size += 1
                if w == v:
                    break
            if size > 1:
                count[0] += 1

    for v in sorted(nodes):
        if v not in index:
            strongconnect(v)
    return count[0]


class ImportGraphTests(SimpleTestCase):
    def test_module_import_graph_scc_counts(self):
        sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))
        universe, top_edges, func_edges = _collect(BACKEND_ROOT)
        top_only = {name: edges - {name} for name, edges in top_edges.items()}
        top_plus_func = {
            name: (top_edges[name] | func_edges[name]) - {name} for name in universe
        }
        self.assertEqual(
            _scc_count(universe, top_only),
            0,
            "module-level import graph must stay acyclic",
        )
        self.assertEqual(
            _scc_count(universe, top_plus_func),
            0,
            "update only in a #70 slice PR that breaks a cycle",
        )
