import tempfile
import unittest
from pathlib import Path

from core.channels import PersistentEventDeduper


class PersistentEventDeduperTests(unittest.TestCase):
    def test_duplicate_is_rejected_across_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.json"
            self.assertTrue(PersistentEventDeduper(path).mark_first("telegram:1"))
            self.assertFalse(PersistentEventDeduper(path).mark_first("telegram:1"))
            self.assertTrue(PersistentEventDeduper(path).mark_first("telegram:2"))


if __name__ == "__main__":
    unittest.main()
