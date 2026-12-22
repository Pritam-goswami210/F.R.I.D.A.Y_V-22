"""Local tests for the shared integration registry and Obsidian adapter."""

import tempfile
import unittest
from pathlib import Path

from core.integrations import IntegrationRegistry, ObsidianAdapter, ToolPermissionRegistry, _HealthState


class ObsidianAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.adapter = ObsidianAdapter(self.root, health_state=_HealthState(self.root / "health.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_connection_and_markdown_round_trip(self):
        self.assertEqual(self.adapter.test_connection()["status"], "SUCCESS")
        self.adapter.create("Project/Plan.md", "---\ntags: [friday]\n---\n# Plan\n\n## Status\nold\n\n## Notes\n")
        self.adapter.append("Project/Plan.md", "- preserved append")
        self.adapter.update_section("Project/Plan.md", "Status", "updated")
        content = self.adapter.read("Project/Plan.md")["content"]
        self.assertIn("tags: [friday]", content)
        self.assertIn("preserved append", content)
        self.assertIn("## Status\nupdated", content)
        self.assertEqual(self.adapter.search("preserved")["count"], 1)

    def test_path_escape_is_rejected(self):
        with self.assertRaises(ValueError):
            self.adapter.create("../outside.md", "no")

    def test_daily_summary_and_uri(self):
        daily = self.adapter.daily_note("approved decision")
        self.assertIn("Daily/", daily["path"])
        summary = self.adapter.save_approved_summary("Build result", "verified")
        self.assertIn("Task History/", summary["path"])
        uri = self.adapter.open_note(summary["path"], launch=False)
        self.assertTrue(uri["uri"].startswith("obsidian://open?"))

    def test_registry_and_permission_surface(self):
        registry = IntegrationRegistry([self.adapter])
        self.assertEqual(registry.get("obsidian").integration_id, "obsidian")
        permissions = ToolPermissionRegistry()
        self.assertEqual(permissions.risk("read_vault_note"), "read_only")
        self.assertTrue(permissions.requires_confirmation("delete_desktop_item"))


if __name__ == "__main__":
    unittest.main()
