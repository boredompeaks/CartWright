"""CI measurement pin for #354.

Runs ``catalogue_bench`` on the PostgreSQL CI database (10k products / 20k
variants) and pins the variant rows each shape reads. The legacy shape is the
base commit's expression, reproduced by the command, so the same run shows
the before and after numbers; the printed report is the artifact evidence.
Skipped on SQLite, where EXPLAIN (ANALYZE, BUFFERS) does not exist.
"""

import io
import re
from unittest import skipUnless

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, tag

_LINE = re.compile(
    r"catalogue_bench (?P<kind>\w+) (?P<shape>\w+): queries=(?P<queries>\d+) "
    r"variant_rows=(?P<rows>\d+) variant_seq_rows=(?P<seq>\d+)"
)


@tag("bench")
@skipUnless(connection.vendor == "postgresql", "EXPLAIN needs PostgreSQL")
class CatalogueBenchTests(TestCase):
    def test_catalogue_list_reads_only_the_page_prefetch(self):
        output = io.StringIO()
        call_command(
            "catalogue_bench",
            "--products",
            "10000",
            "--variants-per-product",
            "2",
            stdout=output,
        )
        report = output.getvalue()
        # Keep the measured numbers in the CI log, not just in the assertion.
        print(report)

        measured = {}
        for line in report.splitlines():
            match = _LINE.match(line)
            if match:
                measured[(match["kind"], match["shape"])] = {
                    "queries": int(match["queries"]),
                    "rows": int(match["rows"]),
                    "seq": int(match["seq"]),
                }

        self.assertEqual(measured[("list", "legacy")]["queries"], 3)
        self.assertEqual(measured[("list", "current")]["queries"], 3)
        # Base-fail premise: the legacy shape reads the whole variant table.
        self.assertGreater(measured[("list", "legacy")]["rows"], 100_000)
        # Head: only the 20-product page prefetch (20 products x 2 variants).
        self.assertEqual(measured[("list", "current")]["rows"], 40)
        self.assertEqual(measured[("list", "current")]["seq"], 0)
        # Search may still probe SKUs, but never re-aggregates the table.
        self.assertLess(
            measured[("search", "current")]["rows"],
            measured[("search", "legacy")]["rows"],
        )
