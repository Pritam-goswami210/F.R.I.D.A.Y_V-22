"""F.R.I.D.A.Y. Project Workspace — storage, transactions, confirmations."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import core.project_store as store_module
from core.project_store import ProjectError, ProjectStore


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.cad_root = self.base / "cad"
        (self.cad_root / "models").mkdir(parents=True)
        (self.cad_root / "revisions").mkdir(parents=True)
        self.store = ProjectStore(workspace_dir=self.base, cad_root=self.cad_root)

    def _project(self, name="Alpha"):
        return self.store.create_project(name, "Build a small motor.")

    # ---------------- CRUD / lifecycle ----------------

    def test_create_list_get_update_and_invalid_ids(self):
        snap = self._project()
        pid = snap["id"]
        self.assertEqual(snap["name"], "Alpha")
        self.assertEqual(snap["brief"], "Build a small motor.")
        self.assertEqual(len(self.store.list_projects()), 1)
        index = json.loads((self.store.root / "index.json").read_text(encoding="utf-8"))
        self.assertNotIn("active_id", index)
        self.assertNotIn("active_project_id", index)

        updated = self.store.update_project(pid, name="Beta", status="archived")
        self.assertEqual(updated["name"], "Beta")
        self.assertEqual(updated["status"], "archived")
        with self.assertRaises(ProjectError):
            self.store.update_project(pid, status="bogus")
        with self.assertRaises(ProjectError):
            self.store.get_project("../escape")
        with self.assertRaises(ProjectError):
            self.store.get_project("does-not-exist")

    def test_corrupted_project_file_is_reported_not_replaced(self):
        snap = self._project()
        pid = snap["id"]
        meta_path = self.store.root / pid / "project.json"
        meta_path.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ProjectError):
            self.store.get_project(pid)
        self.assertIn("{broken json", meta_path.read_text(encoding="utf-8"))

    def test_document_optimistic_revision_and_snapshots(self):
        snap = self._project()
        pid = snap["id"]
        rev = snap["revision"]
        written = self.store.write_file(pid, "plan.md", "# Plan\n\nStep one.", expected_revision=rev)
        self.assertEqual(written["revision"], rev + 1)
        with self.assertRaises(ProjectError):
            self.store.write_file(pid, "plan.md", "stale", expected_revision=rev)
        self.assertEqual(self.store.read_file(pid, "plan.md"), "# Plan\n\nStep one.")
        snaps = list((self.store.root / pid / "revisions").glob("plan.md.*.md"))
        self.assertTrue(snaps)
        with self.assertRaises(ProjectError):
            self.store.read_file(pid, "secrets.txt")

    def test_entities_crud(self):
        pid = self._project()["id"]
        task = self.store.add_entity(pid, "tasks.json", {"title": "Draft"})
        self.assertTrue(task["id"])
        updated = self.store.update_entity(pid, "tasks.json", task["id"], {"status": "done"})
        self.assertEqual(updated["status"], "done")
        self.store.delete_entity(pid, "tasks.json", task["id"])
        self.assertEqual(self.store.get_entities(pid, "tasks.json"), [])
        with self.assertRaises(ProjectError):
            self.store.delete_entity(pid, "tasks.json", task["id"])

    def test_soft_delete_restore_and_purge_respects_cad_ownership(self):
        pid = self._project()["id"]
        # simulated project-owned CAD model
        cad_id = "cadmodel1"
        (self.cad_root / "models" / f"{cad_id}.json").write_text(
            json.dumps({"cad_id": cad_id, "project_id": pid, "revision": 1}), encoding="utf-8"
        )
        (self.cad_root / "revisions" / cad_id).mkdir(parents=True)
        (self.cad_root / "revisions" / cad_id / "rev_001.json").write_text("{}", encoding="utf-8")
        self.store.update_cad_refs(pid, [{"cad_id": cad_id, "revision": 1}])

        deleted = self.store.delete_project(pid)
        self.assertEqual(deleted["project_id"], pid)
        self.assertEqual(len(self.store.list_trash()), 1)
        self.assertFalse((self.store.root / pid).exists())

        restored = self.store.restore_project(deleted["trash_name"])
        self.assertEqual(restored["id"], pid)

        removed = self.store.purge_project(pid)
        self.assertEqual(removed, [cad_id])
        self.assertFalse((self.cad_root / "models" / f"{cad_id}.json").exists())
        self.assertFalse((self.cad_root / "revisions" / cad_id).exists())
        self.assertFalse((self.store.root / pid).exists())

    def test_purge_does_not_remove_cad_referenced_by_another_project(self):
        pid = self._project("One")["id"]
        other = self._project("Two")["id"]
        cad_id = "sharedcad"
        (self.cad_root / "models" / f"{cad_id}.json").write_text(
            json.dumps({"cad_id": cad_id, "project_id": pid, "revision": 1}), encoding="utf-8"
        )
        self.store.update_cad_refs(pid, [{"cad_id": cad_id, "revision": 1}])
        self.store.update_cad_refs(other, [{"cad_id": cad_id, "revision": 1}])
        removed = self.store.purge_project(pid)
        self.assertEqual(removed, [])
        self.assertTrue((self.cad_root / "models" / f"{cad_id}.json").exists())

    def test_project_files_roundtrip_and_path_safety(self):
        pid = self._project()["id"]
        entry = self.store.store_project_file(pid, "../../note.txt", b"hello", "text/plain")
        self.assertEqual(entry["name"], "note.txt")
        path, meta = self.store.get_project_file(pid, entry["id"])
        self.assertEqual(path.read_bytes(), b"hello")
        # Corrupt metadata path must not escape the files directory.
        items = self.store.get_entities(pid, "files.json")
        items[0]["path"] = "../../outside.txt"
        self.store.set_entities(pid, "files.json", items)
        with self.assertRaises(ProjectError):
            self.store.get_project_file(pid, entry["id"])

    def test_session_and_standalone_are_separate(self):
        pid = self._project()["id"]
        self.store.write_standalone({"objects": [{"object_id": "sim1", "kind": "body"}]})
        self.store.write_session("project", pid, {"from": {"mode": "standalone"}, "to": {"mode": "project", "project_id": pid}})
        session = self.store.read_session()
        self.assertEqual(session["mode"], "project")
        self.assertEqual(session["active_project_id"], pid)
        self.assertIsInstance(session["pending_transition"], dict)
        self.assertEqual(self.store.read_standalone()["scene"]["objects"][0]["object_id"], "sim1")
        self.assertEqual(self.store.active_project_id(), pid)
        self.store.write_session("standalone", None, None)
        self.assertIsNone(self.store.active_project_id())

    # ---------------- transaction journal ----------------

    def test_multi_file_transaction_commits(self):
        pid = self._project()["id"]
        self.store.run_transaction(pid, {
            "brief.md": "updated brief",
            "plan.md": json.dumps({"schema_version": 1}),
        })
        self.assertEqual(self.store.read_file(pid, "brief.md"), "updated brief")
        self.assertFalse(any((self.store.root / pid / ".txn").iterdir()))

    def test_failure_during_replacement_rolls_back_all_files(self):
        pid = self._project()["id"]
        before_brief = self.store.read_file(pid, "brief.md")
        before_plan = self.store.read_file(pid, "plan.md")
        real_replace = store_module.os.replace
        calls = {"n": 0}

        def failing_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated crash mid-replace")
            return real_replace(src, dst)

        with patch.object(store_module.os, "replace", failing_replace):
            with self.assertRaises(ProjectError):
                self.store.run_transaction(pid, {"brief.md": "NEW BRIEF", "plan.md": "NEW PLAN"})
        self.assertEqual(self.store.read_file(pid, "brief.md"), before_brief)
        self.assertEqual(self.store.read_file(pid, "plan.md"), before_plan)
        # No pending junk left behind.
        txn_root = self.store.root / pid / ".txn"
        self.assertFalse(txn_root.exists() and any(txn_root.iterdir()))

    def _partial_txn(self, pid, target_rel, old_text, new_text, *, corrupt_manifest=False, drop_backup=False):
        project_dir = self.store.root / pid
        txn_dir = project_dir / ".txn" / "manualtxn"
        (txn_dir / "temp").mkdir(parents=True)
        (txn_dir / "backup").mkdir(parents=True)
        target = project_dir / target_rel
        backup = txn_dir / "backup" / f"00__{target.name}"
        backup.write_bytes(old_text.encode("utf-8"))
        if drop_backup:
            backup.unlink()
        (txn_dir / "temp" / f"00__{target.name}").write_bytes(new_text.encode("utf-8"))
        entries = [{
            "target": target_rel,
            "scope": "project",
            "temp": f"temp/00__{target.name}",
            "new_sha256": store_module._sha256(new_text.encode("utf-8")),
            "existed_before": True,
            "backup": f"backup/00__{target.name}",
            "backup_sha256": store_module._sha256(old_text.encode("utf-8")),
        }]
        # Second file of the same transaction is not replaced yet, so recovery
        # cannot mistake the partial state for a full commit.
        other = project_dir / "plan.md"
        other_old = other.read_bytes().decode("utf-8")
        (txn_dir / "backup" / f"01__{other.name}").write_bytes(other_old.encode("utf-8"))
        (txn_dir / "temp" / f"01__{other.name}").write_bytes(b"NEW PLAN")
        entries.append({
            "target": "plan.md",
            "scope": "project",
            "temp": f"temp/01__{other.name}",
            "new_sha256": store_module._sha256(b"NEW PLAN"),
            "existed_before": True,
            "backup": f"backup/01__{other.name}",
            "backup_sha256": store_module._sha256(other_old.encode("utf-8")),
        })
        manifest = {
            "schema": 1,
            "txn_id": "manualtxn",
            "created_at": "2026-01-01T00:00:00Z",
            "entries": entries,
        }
        if corrupt_manifest:
            (txn_dir / "manifest.json").write_text("{not json", encoding="utf-8")
        else:
            (txn_dir / "manifest.json").write_bytes(json.dumps(manifest).encode("utf-8"))
        # Simulate crash after the first target was replaced.
        target.write_bytes(new_text.encode("utf-8"))
        return txn_dir

    def test_recovery_rolls_back_partial_transaction_idempotently(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        txn = self._partial_txn(pid, "brief.md", old, "HALF WRITTEN")
        self.assertEqual(self.store.read_file(pid, "brief.md"), "HALF WRITTEN")
        issues = self.store.recover_all()
        self.assertEqual(issues, [])
        self.assertEqual(self.store.read_file(pid, "brief.md"), old)
        self.assertFalse(txn.exists())
        self.assertEqual(self.store.recover_all(), [])
        self.assertEqual(self.store.read_file(pid, "brief.md"), old)

    def test_recovery_removes_uncommitted_temp_only_dir(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        txn = self.store.root / pid / ".txn" / "temp-only"
        (txn / "temp").mkdir(parents=True)
        (txn / "temp" / "00__brief.md").write_text("partial", encoding="utf-8")
        self.assertEqual(self.store.recover_all(), [])
        self.assertFalse(txn.exists())
        self.assertEqual(self.store.read_file(pid, "brief.md"), old)

    def test_second_crash_during_rollback_is_retryable(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        txn = self._partial_txn(pid, "brief.md", old, "HALF WRITTEN")
        real_write = store_module._atomic_write_bytes
        flag = {"failed": False}

        def fail_once(path, data, **kwargs):
            if not flag["failed"]:
                flag["failed"] = True
                raise OSError("simulated second crash during rollback")
            return real_write(path, data, **kwargs)

        with patch.object(store_module, "_atomic_write_bytes", fail_once):
            issues = self.store.recover_all()
        self.assertTrue(any(item.get("issue") == "rollback write failed" for item in issues))
        self.assertTrue(txn.exists())
        self.assertEqual(self.store.read_file(pid, "brief.md"), "HALF WRITTEN")
        # Next startup recovery retries and finishes cleanly; running again is a no-op.
        self.assertEqual(self.store.recover_all(), [])
        self.assertEqual(self.store.read_file(pid, "brief.md"), old)
        self.assertFalse(txn.exists())
        self.assertEqual(self.store.recover_all(), [])
        self.assertEqual(self.store.read_file(pid, "brief.md"), old)

    def test_corrupt_manifest_is_quarantined_and_reported(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        txn = self._partial_txn(pid, "brief.md", old, "CHANGED", corrupt_manifest=True)
        issues = self.store.recover_all()
        self.assertTrue(any(item.get("issue") == "corrupt manifest" for item in issues))
        self.assertFalse(txn.exists())
        self.assertTrue(any((self.store.root / pid / ".txn").glob("corrupt-*")))
        self.assertEqual(self.store.read_file(pid, "brief.md"), "CHANGED")
        # Recovery is still idempotent after quarantine.
        self.assertEqual(self.store.recover_all(), [])

    def test_missing_backup_is_quarantined_and_reported(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        txn = self._partial_txn(pid, "brief.md", old, "CHANGED", drop_backup=True)
        issues = self.store.recover_all()
        self.assertTrue(any(item.get("issue") == "missing backup file" for item in issues))
        self.assertFalse(txn.exists())
        self.assertTrue(any((self.store.root / pid / ".txn").glob("failed-*")))

    def test_stuck_transaction_blocks_new_writes_until_recovered(self):
        pid = self._project()["id"]
        old = self.store.read_file(pid, "brief.md")
        self._partial_txn(pid, "brief.md", old, "HALF")
        # A new transaction must first recover the pending journal.
        self.store.run_transaction(pid, {"brief.md": "CLEAN WRITE"})
        self.assertEqual(self.store.read_file(pid, "brief.md"), "CLEAN WRITE")
        self.assertEqual(self.store.recover_all(), [])

    # ---------------- confirmations ----------------

    def test_confirmation_single_use_action_and_fingerprint_binding(self):
        pid = self._project()["id"]
        fp = self.store.project_fingerprint(pid)
        rec = self.store.prepare_confirmation("delete_project", pid, "Alpha", fp)
        cid = rec["confirmation_id"]
        with self.assertRaises(ProjectError):
            self.store.peek_confirmation(cid, "purge_project")
        with self.assertRaises(ProjectError):
            self.store.consume_confirmation(cid, action="delete_project", target_id=pid, fingerprint="wrong")
        self.store.consume_confirmation(cid, action="delete_project", target_id=pid, fingerprint=fp)
        with self.assertRaises(ProjectError):
            self.store.consume_confirmation(cid, action="delete_project", target_id=pid, fingerprint=fp)
        with self.assertRaises(ProjectError):
            self.store.peek_confirmation(cid, "delete_project")

    def test_confirmation_expires_and_can_be_invalidated(self):
        pid = self._project()["id"]
        fp = self.store.project_fingerprint(pid)
        rec = self.store.prepare_confirmation("delete_project", pid, "Alpha", fp)
        with patch("core.project_store.time.time", return_value=time.time() + 999999):
            with self.assertRaises(ProjectError):
                self.store.peek_confirmation(rec["confirmation_id"], "delete_project")
        rec2 = self.store.prepare_confirmation("delete_project", pid, "Alpha", fp)
        self.store.invalidate_confirmations(pid)
        with self.assertRaises(ProjectError):
            self.store.consume_confirmation(rec2["confirmation_id"], action="delete_project", target_id=pid, fingerprint=fp)


if __name__ == "__main__":
    unittest.main()
