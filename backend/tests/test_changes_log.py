"""The change log is a contract: one row per task id, no re-used ids."""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

ROW = re.compile(r"^\| ([^|]+) \| \d{4}-\d{2}-\d{2} \|")


class ChangesLogTests(SimpleTestCase):
    def test_task_ids_are_unique(self):
        # A duplicate id makes the row's provenance ambiguous (PR364-r6).
        text = (Path(settings.BASE_DIR) / "docs" / "changes.md").read_text(
            encoding="utf-8"
        )
        task_ids = [
            match.group(1).strip()
            for line in text.splitlines()
            if (match := ROW.match(line))
        ]
        duplicates = sorted(
            {task_id for task_id in task_ids if task_ids.count(task_id) > 1}
        )
        self.assertEqual(duplicates, [])
